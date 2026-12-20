"""Public tool identities. Routing data never comes from business arguments."""

import re

from starlette.requests import Request

from kora_mcp import adapters
from kora_mcp.core.errors import GatewayError

from .management import bad_request, page_response, query_params

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def path_id(request: Request) -> str:
    value = request.path_params["key"]
    if not valid_id(value):
        raise bad_request("请提供工具列表中的 UUID。")
    return value


def _public(tool_id: str, route: dict | None) -> dict:
    if route is None:
        return {"id": tool_id, "valid": False, "code": "TOOL_UNAVAILABLE"}
    if type(route.get("side_effects")) is not bool:
        raise GatewayError(503, "CHECK_UNAVAILABLE", "暂时无法确认工具读写属性。")
    item = {
        "id": tool_id, "valid": True, "name": route["name"], "group": route["group_name"],
        "description": route["description"], "sideEffects": route["side_effects"],
        "inputSchema": route["input_schema"],
    }
    if route.get("output_schema") is not None:
        item["outputSchema"] = route["output_schema"]
    return item


def listener_routes(request: Request, rows: dict) -> dict:
    """Filter the actual handler, including aliases, before discovery, preflight or execution."""
    hidden = request.scope.get("kora_mcp.hidden_handlers")
    if not hidden:
        return rows
    return {k: row for k, row in rows.items()
            if row.get("kind") != "local" or row["target"]["handler"] not in hidden}


async def resolve(request: Request):
    query_params(request, [])
    body = request.state.body
    if not isinstance(body, dict) or body.keys() != {"ids"}:
        raise bad_request("正文仅允许 ids 字段。")
    ids = body["ids"]
    if isinstance(ids, list) and len(ids) > 50:
        raise GatewayError(413, "TOO_MANY_IDS", "一次最多查询 50 个工具。")
    if (not isinstance(ids, list) or not ids or not all(valid_id(key) for key in ids)
            or len(ids) != len(set(ids))):
        raise bad_request("请提交 1 至 50 个不同的工具 UUID。")
    rows = await request.app.state.store.resolve_ids(ids)
    routes = await adapters.available_routes(listener_routes(request, rows), require_complete=True)
    items = [_public(key, routes.get(key)) for key in ids]
    return page_response(request, {"all_valid": all(item["valid"] for item in items), "items": items},
                         too_large="所选工具的描述过大，请拆分清单。")


def is_read_only(route: dict) -> bool:
    """The gateway exposes only explicitly read-only routes through MCP discovery and execution."""
    return route.get("side_effects") is False


async def call_route(request: Request, name: str) -> dict | None:
    """Resolve the current public name independently of metadata and business arguments."""
    selected = request.state.names
    if selected is not None and name not in selected:
        return None
    routes = await request.app.state.store.resolve([name], request.state.group, execution=True)
    route = listener_routes(request, routes).get(name)
    if route is None or route.get("name") != name:
        return None
    # Check the published flag on the exact row that will be dispatched.
    return route if is_read_only(route) else None
