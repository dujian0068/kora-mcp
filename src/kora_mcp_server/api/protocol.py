"""Agent selection and MCP request handlers share the same point lookups."""

import asyncio
import logging
from time import monotonic

from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import McpError
from starlette.requests import Request

from kora_mcp import adapters
from kora_mcp.adapters import diagnostics
from kora_mcp.core import numbers
from kora_mcp.core.config import valid_name
from kora_mcp.core.errors import GatewayError, ToolError

from .identity import call_route, is_read_only, listener_routes

logger = logging.getLogger("kora_mcp")


def validate_names(names: object) -> list[str]:
    if isinstance(names, list) and len(names) > 50:
        raise GatewayError(413, "TOO_MANY_NAMES", "一次最多选择 50 个工具。")
    if (not isinstance(names, list) or not names or not all(map(valid_name, names))
            or len(names) != len(set(names))):
        raise GatewayError(400, "INVALID_NAMES", "请提供非空且不重复的合法工具名。")
    return names


def read_selection(request: Request) -> None:
    groups = request.query_params.getlist("group")
    if groups and (len(groups) != 1 or not valid_name(groups[0])):
        raise GatewayError(400, "INVALID_GROUP", "group 只能指定一个有效分组。")
    request.state.group = groups[0] if groups else None
    request.state.names = None
    values = request.headers.getlist("x-mcp-tool-names")
    if values:
        request.state.names = validate_names([v.strip() for v in ",".join(values).split(",")])


async def _discover(request: Request, names: list[str]) -> dict:
    if not names:
        return {}
    rows = await request.app.state.store.resolve(names, request.state.group)
    rows = {name: row for name, row in listener_routes(request, rows).items() if is_read_only(row)}
    return await adapters.available_routes(rows) if rows else {}


def _definition(name, row) -> types.Tool:
    return types.Tool(
        name=name, description=row["description"], inputSchema=row["input_schema"],
        outputSchema=row.get("output_schema"),
        annotations=types.ToolAnnotations(readOnlyHint=not row["side_effects"]),
    )


def _protocol_error(request, code, message, rpc_code=-32602):
    request.state.outcome = getattr(request.state, "outcome", None) or "rejected"
    request.state.failure = code
    return McpError(types.ErrorData(
        code=rpc_code, message=message, data={"code": code, "request_id": request.state.request_id},
    ))


def _result(text: str, *, error=False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=error)


async def _execute(request, name, arguments):
    route = await call_route(request, name)
    if route is None:
        raise _protocol_error(request, "TOOL_UNAVAILABLE", "工具不可用")
    try:
        return await execute_route(request, route, arguments)
    except adapters.InvalidRoute:
        raise _protocol_error(request, "TOOL_UNAVAILABLE", "工具不可用") from None


async def execute_route(request, route, arguments):
    """Run the resolved route with the same adapters and deadline in MCP and the console."""
    timeout = route["timeout_ms"] / 1000
    # Keep the absolute deadline across the SDK's final JSON-RPC serialization.
    request.state.tool_deadline = monotonic() + timeout
    with diagnostics.observe(request.state, route["timeout_ms"]):
        async with asyncio.timeout(timeout):
            text = await adapters.execute(route, arguments)
            diagnostics.stage("serialize")
            result = await adapters.process_output(_result, text)
            if text.lstrip().startswith("{"):
                request.state.exact_result = text
    # A plugin may block the event loop or suppress its cancellation.
    if monotonic() >= request.state.tool_deadline:
        raise TimeoutError
    return result


def tool_failure(request, exc):
    if isinstance(exc, TimeoutError):
        exc = ToolError("TIMEOUT", "执行超时，请确认上游状态。")
    request.state.outcome = "timeout" if exc.code == "TIMEOUT" else "error"
    request.state.failure = exc.code
    text = numbers.dumps({"code": exc.code, "message": exc.message, "request_id": request.state.request_id})
    return _result(text, error=True)


def create_server() -> Server:
    server = Server("kora-mcp")

    async def list_tools(message: types.ListToolsRequest) -> types.ServerResult:
        request = server.request_context.request
        if message.params and message.params.cursor is not None:
            raise _protocol_error(request, "INVALID_CURSOR", "按名称发现无需游标。")
        names = request.state.names or []
        try:
            routes = await _discover(request, names)
        except GatewayError as exc:
            rpc_code = -32001 if exc.code == "CATALOG_TOO_LARGE" else -32002
            raise _protocol_error(request, exc.code, exc.message, rpc_code) from None
        result = types.ListToolsResult(tools=[_definition(n, routes[n]) for n in names if n in routes])
        # The SDK's JSON mode quotes Decimal. Retain only this selected page.
        if numbers.has_decimal(routes):
            request.state.exact_tools = result.model_dump(mode="python", by_alias=True, exclude_none=True)["tools"]
        request.state.outcome = "success"
        return types.ServerResult(result)

    async def call_tool(message: types.CallToolRequest) -> types.ServerResult:
        request = server.request_context.request
        name = message.params.name
        try:
            # The SDK validates the envelope but its JSON decoder can round
            # business numbers. The bounded original body was checked first.
            arguments = request.state.body["params"].get("arguments", {})
            result = await _execute(request, name, arguments)
            request.state.outcome = "success"
            return types.ServerResult(result)
        except McpError:
            raise
        except GatewayError as exc:
            rpc_code = -32001 if exc.code == "CATALOG_TOO_LARGE" else -32002
            raise _protocol_error(request, exc.code, exc.message, rpc_code) from None
        except (TimeoutError, ToolError) as exc:
            return types.ServerResult(tool_failure(request, exc))
        except Exception as exc:
            request.state.outcome = "internal_error"
            logger.error("request_id=%s exception=%s", request.state.request_id, type(exc).__name__)
            raise _protocol_error(request, "INTERNAL_ERROR", "调用失败", -32603) from None

    # The SDK convenience decorators cache tool definitions across clients.
    # Direct typed handlers keep the selected list and its lifetime request-local.
    server.request_handlers[types.ListToolsRequest] = list_tools
    server.request_handlers[types.CallToolRequest] = call_tool
    return server
