"""Read-only integration previews. Publishing uses the normal conditional tool write."""

import asyncio
import hashlib
from collections import Counter
from typing import Literal

from pydantic import Field
from starlette.requests import Request

from kora_mcp import openapi
from kora_mcp.adapters import database
from kora_mcp.core import numbers
from kora_mcp.core.config import Key, StrictModel, _check_json, json_equal
from kora_mcp.core.errors import GatewayError, ToolError

from .management import Page, bad_request, check_preview_source, page_response, query_params, resource_key
from .transport import read_body


class Selection(StrictModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(pattern=r"^/", max_length=2048)
    name: Key
    group_name: Key


class Preview(StrictModel):
    source_key: Key
    document: dict | str
    group_name: Key | None = None
    operations: list[Selection] | None = Field(default=None, min_length=1, max_length=200)


def _prepare(body):
    try:
        options = Preview.model_validate(body)
        if len({"operations", "group_name"} & options.model_fields_set) != 1:
            raise ValueError
        if options.operations is None and options.group_name is None:
            raise ValueError
    except ValueError:
        raise bad_request("请指定 HTTP 来源、内联文档，并选择默认分组或逐项指定操作。") from None
    document = options.document
    if isinstance(document, str):
        document = openapi.load_document(document)
    try:
        _check_json(document)
    except (ValueError, RecursionError):
        raise GatewayError(422, "INVALID_OPENAPI", "请检查文档字符和嵌套深度。") from None

    operations = openapi.operations(document)
    if options.operations:
        selection = [(op.method, op.path, op.group_name, op.name) for op in options.operations]
        if len({(method, path) for method, path, _, _ in selection}) != len(selection):
            raise bad_request("同一操作不能重复选择。")
    else:
        selection = [(method, path, options.group_name, openapi.suggested_name(document, method, path))
                     for method, path in operations]
    # Path order determines the page offset. Do not sort the document's keys.
    context = numbers.dumps(body).encode()
    return document, options.source_key, selection, hashlib.sha256(context).hexdigest()


def _pointer(method, path):
    pointer = "/document/paths/" + path.replace("~", "~0").replace("/", "~1")
    return pointer if method == "*" else pointer + "/" + method.lower()


def _check_conflicts(document, source, selection, start, end, items, issues):
    counts = Counter(item["name"] for item in items)
    # Only expand off-page operations matching one valid candidate here. Stop
    # at the second valid occurrence and cap extra work at one maximum page.
    remaining = 200
    unresolved = set()
    for index, (method, path, group, name) in enumerate(selection):
        if start <= index < end or counts[name] != 1:
            continue
        if not remaining:
            unresolved.add(name)
            continue
        remaining -= 1
        try:
            openapi.convert(document, source, method, path, group, name)
        except GatewayError:
            continue
        counts[name] += 1

    checked = []
    for item in items:
        name = item["name"]
        if name in unresolved:
            issues.append({"path": _pointer(item["method"], item["path"]), "code": "INVALID_OPENAPI",
                           "message": "跨页重名核验超过 200 项，请拆分文档或单独选择该操作。"})
            continue
        if counts[name] > 1:
            item["status"] = "conflict"
        checked.append(item)
    return checked


def _convert(document, source, selection, start, end, limit_bytes):
    items, issues = [], []
    for method, path, group, name in selection[start:end]:
        try:
            name, config = openapi.convert(document, source, method, path, group, name)
        except GatewayError as exc:
            issues.append({"path": _pointer(method, path), "code": exc.code, "message": exc.message})
            continue
        if config["output_schema"] is None:
            del config["output_schema"]
        limit_bytes -= len(numbers.dumps(config).encode())
        if limit_bytes < 0:
            raise GatewayError(413, "CATALOG_TOO_LARGE", "候选配置过大，请减小 limit。")
        items.append({"method": method, "path": path, "name": name, "config": config,
                      "status": "new", "changes": []})
    return _check_conflicts(document, source, selection, start, end, items, issues), issues


def _changes(old, new):
    changes = []
    for field in sorted(old.keys() | new.keys()):
        left, right = old.get(field), new.get(field)
        if json_equal(left, right):
            continue
        if field in ("target", "input_schema", "output_schema") and isinstance(left, dict) and isinstance(right, dict):
            changes.extend(f"{field}.{key}" for key in sorted(left.keys() | right.keys())
                           if key not in left or key not in right or not json_equal(left[key], right[key]))
        else:
            changes.append(field)
    return changes


async def preview(request: Request):
    query_params(request, ["limit", "cursor"])
    await read_body(request, configuration=True)
    document, key, selection, digest = await asyncio.to_thread(_prepare, request.state.body)
    store = request.app.state.store
    source, tag = await store.get("sources", key)
    check_preview_source(request, tag)
    if source["kind"] != "http":
        raise bad_request("OpenAPI 操作只能导入到 HTTP 来源。")
    page = Page(request, ["openapi", key, tag, digest])
    start = page.position or 0
    end = start + page.limit
    items, issues = await asyncio.to_thread(_convert, document, key, selection, start, end,
                                           request.app.state.max_response)
    groups = {group for _, _, group, _ in selection[start:end]}
    present, known = await store.preview_records(groups, {item["name"] for item in items})
    if groups - present:
        raise GatewayError(404, "NOT_FOUND", "请先登记目标分组。")
    for item in items:
        name = item["name"]
        if item["status"] != "conflict" and name in known:
            if known[name] is None:
                item["status"] = "conflict"
                continue
            previous, etag = known[name]
            previous = dict(previous)
            tool_id = previous.pop("id", None)
            target = previous["target"]
            if (previous["kind"] != "http" or previous["source_key"] != key
                    or target.get("method") != item["method"] or target.get("path") != item["path"]):
                item["status"] = "conflict"
            else:
                item["id"] = tool_id
                item["config"]["side_effects"] = previous["side_effects"]
                item.update(status="existing", etag=f'"{etag}"', current_group=previous["group_name"],
                            current_enabled=previous["enabled"], changes=_changes(previous, item["config"]))
    return page_response(request, {
        "source_etag": f'"{tag}"', "items": items, "issues": issues,
        "next_cursor": page.cursor(end if end < len(selection) else None),
    })


async def catalog(request: Request):
    query_params(request, [])
    key = resource_key(request.path_params["key"])
    source, tag = await request.app.state.store.get("sources", key)
    check_preview_source(request, tag)
    if source["kind"] != "database":
        raise bad_request("只有数据库来源可以浏览查询目录。")
    try:
        policy = database.resolve(key, source)
        result = await database.catalog(policy)
    except ValueError:
        raise GatewayError(422, "INVALID_CONFIG", "请核对数据库来源和部署绑定。") from None
    except ToolError as exc:
        raise GatewayError(504 if exc.code == "TIMEOUT" else 502, exc.code, exc.message) from None
    return page_response(request, {**result, "source_etag": f'"{tag}"'},
                         too_large="查询目录过大，请减少单个来源的查询或列数，或调整 MCP_MAX_RESPONSE_BYTES。")
