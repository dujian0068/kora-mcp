"""Deployment-only management operations. No registry snapshot is kept here."""

import asyncio
import hashlib
import hmac
import json
from collections import Counter
from time import monotonic
from typing import Annotated

from pydantic import Field, ValidationError
from starlette.requests import Request
from starlette.responses import Response

from kora_mcp import adapters
from kora_mcp.core import numbers
from kora_mcp.core.config import (
    Key,
    StrictModel,
    default_timeout,
    load_yaml,
    schema_literal_counts,
    validate_config,
)
from kora_mcp.core.errors import GatewayError, ToolError
from kora_mcp_store.registration import Registration

from .failures import diagnostic
from .identity import is_read_only, path_id
from .management import (
    ROW_TAG,
    ExactJSONResponse,
    Page,
    bad_request,
    boolean_filter,
    check_preview_source,
    page_response,
    query_params,
    resource_key,
)
from .protocol import execute_route, tool_failure
from .transport import read_body

_KEYS = {"tools": "name", "groups": "group_name", "sources": "source_key"}


def _resource(request):
    resource = request.path_params["resource"]
    if resource not in _KEYS:
        raise GatewayError(404, "NOT_FOUND", "未找到资源。")
    return resource


def _precondition(request):
    match = request.headers.getlist("if-match")
    create = request.headers.getlist("if-none-match")
    if not match and not create:
        raise GatewayError(428, "PRECONDITION_REQUIRED", "请提供创建或更新条件。")
    if create == ["*"] and not match:
        return "*"
    if not create and len(match) == 1 and (m := ROW_TAG.fullmatch(match[0])):
        return m[1]
    raise bad_request("请使用 If-None-Match: * 或原样提交读取时的 ETag。")


def _one_header(request, name):
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise bad_request("条件请求头不能重复。")
    return values[0] if values else None


def _impact_token(request, key, tag, stamps):
    message = json.dumps(["source-impact", key, tag, sorted(stamps.items())], separators=(",", ":")).encode()
    return hmac.digest(request.app.state.cursor_key, message, "sha256").hex()


async def _write_conditions(request, resource, key, expected):
    body = getattr(request.state, "body", None)
    source = _one_header(request, "If-Source-Match")
    impact = _one_header(request, "X-Impact-Token")
    move = _one_header(request, "X-Move-Token")
    conditions = {}
    if move is not None:
        if request.method != "PUT" or resource != "tools" or expected == "*":
            raise bad_request("只能在跨组保存已有工具时提交移动确认。")
        conditions.update(move_token=move, signing_key=request.app.state.cursor_key)
    if source is not None:
        match = ROW_TAG.fullmatch(source)
        if not match or resource != "tools":
            raise bad_request("请原样提交来源 ETag。")
        conditions["source_etag"] = match[1]
    elif resource == "tools" and isinstance(body, dict) and body.get("kind") in ("http", "mcp", "database"):
        raise GatewayError(428, "SOURCE_REQUIRED", "非本地工具需要来源 ETag，请先核对来源。")
    if impact is not None:
        if resource == "groups" and expected != "*":
            conditions.update(group_impact_token=impact, signing_key=request.app.state.cursor_key)
            return conditions
        if resource != "sources" or expected == "*":
            raise bad_request("只有更新已有来源或分组时才能确认影响范围。")
        stamps = await request.app.state.store.source_impact(key)
        if not impact.isascii() or not hmac.compare_digest(impact, _impact_token(request, key, expected, stamps)):
            raise GatewayError(412, "PRECONDITION_FAILED", "来源影响范围已变化，请重新核对。")
        conditions["confirmed_tools"] = stamps
    return conditions


def _tool_condition(request):
    if request.headers.getlist("if-none-match"):
        raise bad_request("已登记工具只支持使用 If-Match 更新。")
    return _precondition(request)


async def test_tool(request: Request):
    """Run only the saved read-only tool. The browser cannot supply a target or a credential."""
    request.state.method = "tools/test"
    query_params(request, [])
    tool_id = path_id(request)
    expected = _tool_condition(request)
    await read_body(request)
    body = request.state.body
    if not isinstance(body, dict) or body.keys() != {"arguments"} or not isinstance(body["arguments"], dict):
        raise bad_request("请使用 arguments 对象提交测试参数。")
    conditions = await _write_conditions(request, "tools", tool_id, expected)
    route = await request.app.state.store.reviewed_route(tool_id, expected, conditions.get("source_etag"))
    if not route or not is_read_only(route):
        raise GatewayError(409, "TOOL_UNAVAILABLE", "仅可测试已启用的只读工具，请检查工具、分组和来源状态。")
    request.state.tool = route["name"]

    def reply(result):
        return ExactJSONResponse({
            "request_id": request.state.request_id,
            "elapsed_ms": int((monotonic() - request.state.started) * 1000),
            **({"diagnostic": diagnostic(request.state, request.state.failure)} if result.isError else {}),
            "result": result.model_dump(mode="python", by_alias=True, exclude_none=True),
        })

    try:
        response = reply(await execute_route(request, route, body["arguments"]))
        if monotonic() >= request.state.tool_deadline:
            raise TimeoutError
        if len(response.body) > request.app.state.max_response:
            request.state.diagnostic.mark("OUTPUT_TOO_LARGE")
            raise ToolError("OUTPUT_INVALID", "工具响应过大。")
        return response
    except adapters.InvalidRoute:
        raise GatewayError(409, "TOOL_UNAVAILABLE", "工具当前不可用，请检查已保存的配置。") from None
    except (TimeoutError, ToolError) as exc:
        return reply(tool_failure(request, exc))
    except GatewayError:
        raise
    except Exception:
        raise GatewayError(500, "INTERNAL_ERROR", "测试调用失败，请使用请求 ID 核对网关日志。") from None


async def create_tool(request: Request):
    with Registration("post.tools", request.state.request_id, submitted=1) as audit:
        query_params(request, [])
        if request.headers.getlist("if-match") or request.headers.getlist("if-none-match"):
            raise bad_request("新增工具无需传入工具条件。")
        await read_body(request, configuration=True)
        body = request.state.body
        if not isinstance(body, dict) or body.keys() != {"name", "config"} or not isinstance(body["config"], dict):
            raise bad_request("新增工具只接受 name 和 config。")
        key = resource_key(body["name"])
        request.state.body = body["config"]
        conditions = await _write_conditions(request, "tools", key, "*")
        config, tag, details = await request.app.state.store.create_tool(key, body["config"], **conditions)
        audit.complete({"created": 1, "updated": 0, "skipped": 0})
    return _saved_tool(key, config, tag, details, 201)


def _saved_tool(name, config, tag, details, status=200):
    if config.get("output_schema") is None:
        config = {k: v for k, v in config.items() if k != "output_schema"}
    return ExactJSONResponse({"name": name, "config": config, **details}, status, headers={"ETag": f'"{tag}"'})


async def preview_move(request: Request):
    with Registration("put.tools", request.state.request_id, dry_run=True, submitted=1) as audit:
        key = path_id(request)
        query_params(request, [])
        await read_body(request, configuration=True)
        expected = _tool_condition(request)
        conditions = await _write_conditions(request, "tools", key, expected)
        conditions["tool_id"] = key
        key = await request.app.state.store.tool_name_for_update(key, expected)
        result = await request.app.state.store.preview_move(
            key, request.state.body, expected, signing_key=request.app.state.cursor_key, **conditions,
        )
        response = page_response(request, result, too_large="移动确认信息超过响应上限。")
        audit.complete({"created": 0, "updated": 1, "skipped": 0})
        return response


async def delete_tool(request: Request):
    """Withdraw only the exact registration shown in the operator's list."""
    with Registration("delete.tools", request.state.request_id, submitted=1) as audit:
        tool_id = path_id(request)
        query_params(request, [])
        expected = _tool_condition(request)
        conditions = await _write_conditions(request, "tools", tool_id, expected)
        async for chunk in request.stream():
            if chunk:
                raise bad_request("删除工具不接受请求正文。")
        await request.app.state.store.delete_tool(tool_id, expected, **conditions)
        audit.complete({"created": 0, "updated": 0, "skipped": 0, "deleted": 1})
        return Response(status_code=204)


async def record(request: Request):
    if request.method == "DELETE":
        return await delete_tool(request)
    switch = request.method == "PATCH"
    resource = _resource(request) if "resource" in request.path_params else "tools"
    store = request.app.state.store
    status = 200
    by_id = resource == "tools"
    details = {}
    if request.method in ("PUT", "PATCH"):
        operation = f"{request.method.lower()}.{resource}"
        with Registration(operation, request.state.request_id, submitted=1) as audit:
            key = path_id(request) if by_id else resource_key(request.path_params["key"])
            query_params(request, [])
            await read_body(request, configuration=True)
            expected = _tool_condition(request) if by_id else _precondition(request)
            body = request.state.body
            if switch:
                if (expected == "*" or not isinstance(body, dict) or set(body) != {"enabled"}
                        or type(body["enabled"]) is not bool):
                    raise bad_request("启停需要 If-Match，正文只能包含布尔型 enabled。")
            conditions = await _write_conditions(request, resource, key, expected)
            if by_id:
                details["id"] = conditions["tool_id"] = key
                key = await store.tool_name_for_update(key, expected)
            if switch:
                config, tag = await store.set_tool_enabled(key, body["enabled"], expected, **conditions)
            else:
                config, tag = await store.put(resource, key, body, expected, **conditions)
                if expected == "*":
                    status = 201
            audit.complete({"created": int(status == 201), "updated": int(status == 200), "skipped": 0})
            if switch and config is None:
                return Response(status_code=204, headers={"ETag": f'"{tag}"'})
    else:
        key = path_id(request) if by_id else resource_key(request.path_params["key"])
        if resource == "groups":
            impact = query_params(request, ["impact"]).get("impact", "false")
            if impact not in ("true", "false"):
                raise bad_request("impact 应为 true 或 false。")
            if impact == "true":
                config, tag, details = await store.group_detail(key, signing_key=request.app.state.cursor_key)
                response = page_response(request, {"group_name": key, "config": config, **details},
                    too_large="分组影响清单过大，请先分批停用部分工具。")
                response.headers["ETag"] = f'"{tag}"'
                return response
        if by_id:
            query_params(request, [])
            config, tag, details = await store.tool_detail(key, by_id=True)
            key = details.pop("name")
        else:
            config, tag = await store.get(resource, key)
    if resource == "tools":
        return _saved_tool(key, config, tag, details, status)
    data = {_KEYS[resource]: key, "config": config, **details}
    if resource == "sources" and config.get("server_id"):
        return ExactJSONResponse({"source_key": key, **config, "source_etag": f'"{tag}"'},
                                 headers={"ETag": f'"{tag}"'})
    if request.method == "GET" and resource == "sources" and request.query_params.get("impact") == "true":
        stamps = await store.source_impact(key)
        data.update(affected_tools=list(stamps), impact_token=_impact_token(request, key, tag, stamps))
        response = page_response(request, data, too_large="来源影响清单过大，请先分批停用部分工具。")
        response.headers["ETag"] = f'"{tag}"'
        return response
    return ExactJSONResponse(data, status, headers={"ETag": f'"{tag}"'})


async def local_handlers(request: Request):
    from kora_mcp.local.registry import handler_page

    query_params(request, ["limit", "cursor"])
    page = Page(request, ["installed-handlers"])
    items, after = await asyncio.to_thread(handler_page, page.position, page.limit)
    return page_response(request, {"items": items, "next_cursor": page.cursor(after)})


async def listing(request: Request):
    resource = _resource(request)
    tools = resource == "tools"
    filters = ["limit", "cursor", "include_total", "group_name", "source_key"]
    params = query_params(request, [*filters, "q", "enabled"] if tools else filters)
    enabled = boolean_filter(params, "enabled")
    include_total = boolean_filter(params, "include_total")
    q = params.get("q", "")
    if len(q) > 120 or "\x00" in q:
        raise bad_request("查询内容最多 120 个字符且不能包含空字符。")
    group = resource_key(params["group_name"]) if "group_name" in params else None
    source = resource_key(params["source_key"]) if "source_key" in params else None
    page = Page(request, [resource, group, source, q, enabled])
    options = {"include_id": True, "q": q, "enabled": enabled} if tools else {}
    items, after, total = await request.app.state.store.page(
        resource, page.limit, page.position, group, source, include_total=include_total, **options,
    )
    result = {"items": items, "next_cursor": page.cursor(after)}
    if include_total:
        result["total"] = total
    return page_response(request, result)


async def import_file(request: Request):
    dry_run = request.query_params.get("dry_run", "true") == "true"
    with Registration("import", request.state.request_id, dry_run=dry_run) as audit:
        await read_body(request, yaml=True)
        params = query_params(request, ["update", "dry_run"])
        if any(v not in ("true", "false") for v in params.values()):
            raise bad_request("update 和 dry_run 应为 true 或 false。")
        update = params.get("update") == "true"
        token = _one_header(request, "X-Preview-Token")
        if update and not dry_run and not token:
            raise GatewayError(428, "PREVIEW_REQUIRED", "覆盖导入必须先预览，再提交 X-Preview-Token。")
        data = await asyncio.to_thread(load_yaml, request.state.body)
        audit.inputs(data)
        result = await request.app.state.store.import_config(
            data, update=update, dry_run=dry_run,
            preview_key=hmac.digest(request.app.state.cursor_key, b"yaml/import", "sha256"),
            preview_token=token, preview_body=request.state.body.encode(),
        )
        if dry_run:
            counts = await asyncio.to_thread(schema_literal_counts, data)
            if counts:
                result["schema_literals"] = counts
            response = page_response(request, result, too_large="预览确认清单过大，请拆分 YAML 文件。")
        else:
            response = ExactJSONResponse(result)
        audit.complete(result)
        return response


RemoteName = Annotated[str, Field(min_length=1, max_length=128)]


class Discovery(StrictModel):
    group_name: Key
    prefix: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,64}$")
    names: list[RemoteName] | None = Field(default=None, min_length=1, max_length=200)
    public_names: dict[RemoteName, Key] = Field(default_factory=dict, max_length=200)


# Session-specific upstream cursors cannot safely be resumed in another session.
# Replay a bounded prefix and compare its digest. Store no remote registry or
# long-lived session, and never put upstream tokens in the browser's URL.
_MAX_PAGES = 32
_MAX_SCAN_BYTES = 8 * 1024 * 1024
_MAX_NAMES = 8192


def _changed():
    return GatewayError(409, "PREVIEW_CHANGED", "上游清单已变化，请从第一页重新预览。")


def _scan_limit():
    return GatewayError(502, "PREVIEW_LIMIT", "超出单次发现的扫描上限，请缩小上游清单或手动登记。")


async def _window(page, options, source, guard):
    target, offset, checksum = page.position or (0, 0, None)
    if target >= _MAX_PAGES:
        raise _scan_limit()
    wanted = set(options.names or ())
    cursors, counts = set(), Counter()
    digest = hashlib.sha256()
    cursor = None
    total_bytes = total_names = 0
    async with adapters.discovery_session(source, guard=guard) as fetch:
        for number in range(target + 1):
            rows, following = await fetch(cursor)
            if following and following in cursors:
                raise GatewayError(502, "INVALID_CURSOR", "上游分页游标循环，请核对来源。")
            if following:
                cursors.add(following)
            raw = numbers.dumps([rows, bool(following)], sort_keys=True).encode()
            total_bytes += len(raw)
            total_names += len(rows)
            if total_bytes > _MAX_SCAN_BYTES or total_names > _MAX_NAMES:
                raise _scan_limit()
            digest.update(hashlib.sha256(raw).digest())
            for row in rows:
                name = row["name"]
                if not wanted or name in wanted:
                    counts[options.public_names.get(name, options.prefix + name)] += 1
            if number == (target if offset else target - 1) and checksum != digest.hexdigest():
                raise _changed()
            if number < target:
                if not following:
                    raise _changed()
                cursor = following

    end = offset + page.limit
    position = None
    if end < len(rows):
        position = [target, end, digest.hexdigest()]
    elif following:
        position = [target + 1, 0, digest.hexdigest()]
    return rows[offset:end], offset, counts, page.cursor(position)


def _candidate(name, config):
    # Apply registry precision limits only to the selected definition, never
    # to upstream diagnostics, notifications or other tools on the page.
    validate_config("tools", name, config)
    return config


async def discover(request: Request):
    await read_body(request)
    query_params(request, ["limit", "cursor"])
    source_key = resource_key(request.path_params["key"])
    try:
        options = Discovery.model_validate(request.state.body)
    except ValidationError:
        raise bad_request("请检查分组、名称清单、前缀及公开名映射。") from None
    names = set(options.names or [])
    if names and (len(names) != len(options.names) or options.public_names.keys() - names):
        raise bad_request("名称重复或映射不在清单中。")
    store = request.app.state.store
    source, etag = await store.get("sources", source_key)
    if source.get("server_id"):
        from kora_mcp_store.upstreams.storage import managed_only
        raise managed_only()
    check_preview_source(request, etag)
    if source.get("kind") == "mcp" and not source.get("secret_ref"):
        raise GatewayError(422, "INVALID_CONFIG", "请先为来源配置认证。")
    if source["kind"] != "mcp":
        raise bad_request("只有 MCP 来源可以发现远程工具。")
    await store.get("groups", options.group_name)
    page = Page(request, ["discovery-v2", source_key, etag, options.model_dump()])

    async def check_legacy(_request):
        current, tag = await store.get("sources", source_key)
        if current.get("server_id") or tag != etag:
            raise ToolError("PRECONDITION_FAILED", "来源已变更，请重新核对。")

    try:
        rows, offset, counts, following = await _window(
            page, options, {**source, "source_key": source_key}, check_legacy)
    except ToolError as exc:
        raise GatewayError(412 if exc.code == "PRECONDITION_FAILED" else 502, exc.code, exc.message) from None

    items, issues = [], []
    for index, tool in enumerate(rows, offset):
        remote_name = tool["name"]
        if names and remote_name not in names:
            continue
        name = options.public_names.get(remote_name, options.prefix + remote_name)
        config = {
            "kind": "mcp", "enabled": False, "group_name": options.group_name, "source_key": source_key,
            "description": tool.get("description") or remote_name, "timeout_ms": default_timeout(),
            "side_effects": True, "target": {"remote_name": remote_name}, "input_schema": tool["inputSchema"],
        }
        if tool.get("outputSchema") is not None:
            config["output_schema"] = tool["outputSchema"]
        try:
            config = await asyncio.to_thread(_candidate, name, config)
        except GatewayError as exc:
            issues.append({"path": f"/tools/{index}", "code": exc.code, "message": exc.message})
            continue
        items.append({"name": name, "config": config, "status": "new"})
    keys = list(dict.fromkeys(item["name"] for item in items))
    known = await store.configs_for_tools(keys) if keys else {}
    for row in items:
        existing = known.get(row["name"])
        if counts[row["name"]] > 1:
            row["status"] = "conflict"
        elif existing:
            same = existing["source_key"] == source_key and existing["target"] == row["config"]["target"]
            row["status"] = "existing" if same else "conflict"
            if same:
                row["config"]["side_effects"] = existing["side_effects"]
                row["id"] = existing["id"]
    return page_response(request, {
        "items": items, "issues": issues, "next_cursor": following, "source_etag": f'"{etag}"',
    })
