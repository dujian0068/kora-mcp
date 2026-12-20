"""Inspect paths cheaply. Resolve references only within named component maps."""

import re

from kora_mcp.core.errors import GatewayError

_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_LOCAL = re.compile(r"#/components/([A-Za-z]+)/([A-Za-z0-9_.-]{1,256})")


def invalid(message: str) -> GatewayError:
    return GatewayError(422, "INVALID_OPENAPI", message)


def paths(document: dict) -> dict:
    version = document.get("openapi") if isinstance(document, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r"3\.[01]\.[0-9]{1,6}", version):
        raise invalid("仅支持 OpenAPI 3.0.x 或 3.1.x 文档。")
    if not isinstance(document.get("paths"), dict):
        raise invalid("文档需要 paths 对象。")
    return document["paths"]


def resolve(document: dict, value: object, section: str) -> dict:
    visited = set()
    while isinstance(value, dict):
        if "$ref" not in value:
            return value
        ref = value["$ref"]
        match = _LOCAL.fullmatch(ref) if isinstance(ref, str) else None
        if not match or match[1] != section:
            raise invalid(f"只支持文档内的 #/components/{section}/名称 引用。")
        if len(value) != 1:
            raise invalid("不支持同时含 $ref 和其他字段的结构。")
        if ref in visited or len(visited) >= 16:
            raise invalid("组件引用成环或超过 16 层。")
        visited.add(ref)
        try:
            value = document["components"][section][match[2]]
        except (KeyError, TypeError):
            raise invalid(f"无法解析 components/{section} 中的引用。") from None
    raise invalid(f"请检查 {section} 对应的对象结构。")


def operations(document: dict) -> list[tuple[str, str]]:
    """Report malformed path items in place so a bad path can't hide its siblings."""
    result = []
    for path, item in paths(document).items():
        if not isinstance(path, str):
            raise invalid("路径必须为字符串。")
        if path.startswith("x-"):
            continue
        try:
            item = resolve(document, item, "pathItems")
            methods = [key.upper() for key in _METHODS if key in item]
        except GatewayError:
            methods = []
        result.extend((method, path) for method in methods or ["*"])
        if len(result) > 8192:
            raise invalid("文档超过 8192 个操作，请拆分后再预览。")
    return result


def suggested_name(document: dict, method: str, path: str) -> str:
    """Produce a stable candidate even for operations which cannot be converted."""
    try:
        entry = resolve(document, paths(document).get(path), "pathItems")
        operation = entry.get(method.lower())
        identifier = operation.get("operationId") if isinstance(operation, dict) else None
    except GatewayError:
        identifier = None
    if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier):
        if identifier != "server_status":
            return identifier
    # Multiple paths can share a large component. Naming must stay bounded
    # even when all paths point to the same malformed operationId.
    candidate = re.sub(r"[^A-Za-z0-9_-]+", "_", identifier[:256]).strip("_") if isinstance(identifier, str) else ""
    if not candidate or candidate == "server_status":
        candidate = re.sub(r"[^A-Za-z0-9_-]+", "_", method.lower() + path).strip("_")
    return candidate[:64] or "operation"
