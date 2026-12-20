"""Short-lived MCP sessions, explicit calls and paged remote discovery."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from kora_mcp.core import numbers
from kora_mcp.core.config import json_equal
from kora_mcp.core.errors import ToolError

from .. import diagnostics, outbound
from ..output import check_preview, process_output
from .security import sensitive_values


@asynccontextmanager
async def _session(endpoint: str, token: str | None, *, guard=None):
    rejected = None

    async def check(request):
        nonlocal rejected
        try:
            await guard(request)
        except ToolError as exc:
            # A failed notification can close the SDK stream before the waiting
            # coroutine gets the policy error. Keep its original classification.
            rejected = exc
            raise

    async with outbound.client(token, mcp=True) as client:
        if guard is not None:
            client.event_hooks["request"].append(check)
        client.event_hooks["request"].append(diagnostics.request_started)
        try:
            async with streamable_http_client(endpoint, http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session, client
        except Exception:
            if rejected is not None:
                raise rejected from None
            raise


def _response_text(response: types.CallToolResult) -> str:
    if response.isError:
        raise ToolError("UPSTREAM_ERROR", "上游工具执行失败")
    structured = response.structuredContent
    if len(response.content) == 1 and isinstance(response.content[0], types.TextContent):
        # Keep a JSON text block verbatim, including on gateway-to-gateway calls.
        text = response.content[0].text
        try:
            value = numbers.loads(text)
        except json.JSONDecodeError:
            pass  # A third-party server can also send a plain-text description.
        else:
            if structured is None or json_equal(value, structured):
                return text
    if structured is not None:
        return numbers.dumps(structured)
    if not all(isinstance(item, types.TextContent) for item in response.content):
        raise ToolError("OUTPUT_INVALID", "仅支持结构化结果或文本")
    return numbers.dumps({"text": "\n".join(item.text for item in response.content)})


async def invoke(endpoint: str, token: str | None, name: str, arguments: dict, *, guard=None) -> str:
    params = types.CallToolRequestParams(name=name, arguments=arguments)
    async with _session(endpoint, token, guard=guard) as (session, client):
        client.arguments = arguments
        # ClientSession.call_tool() can implicitly list tools to fill its schema cache.
        request = types.ClientRequest(types.CallToolRequest(params=params))
        await diagnostics.request_tool(session, request, types.CallToolResult, arguments, sensitive_values(token))
        response = await process_output(client.reply.result, types.CallToolResult)
    return await process_output(_response_text, response)


def _preview_items(response, token):
    items = [
        item.model_dump(mode="python", include={"name", "description", "inputSchema", "outputSchema"},
                        exclude_none=True)
        for item in response.tools
    ]
    check_preview(items, token)
    return items


async def _fetch_page(connection, token, cursor):
    session, client = connection
    try:
        request = types.ListToolsRequest(params=types.PaginatedRequestParams(cursor=cursor))
        await session.send_request(types.ClientRequest(request), types.ListToolsResult)
        response = await process_output(client.reply.result, types.ListToolsResult)
        if cursor is not None and cursor == response.nextCursor:
            raise ToolError("INVALID_CURSOR", "上游返回了重复的分页游标，请核对来源后重新预览。")
        return await process_output(_preview_items, response, token), response.nextCursor
    except Exception as exc:
        raise outbound.failure(exc) from None


@asynccontextmanager
async def discovery_session(source: dict, *, guard=None):
    """A bounded session for a single admin preview. No live session crosses requests."""
    try:
        endpoint, token = outbound.resolve_connection("mcp", source)
    except (KeyError, TypeError, ValueError, httpx.InvalidURL):
        raise ToolError("TOOL_UNAVAILABLE", "来源配置不可用") from None
    caller_error = None
    try:
        async with asyncio.timeout(30), _session(endpoint, token, guard=guard) as session:
            async def fetch(cursor: str | None = None) -> tuple[list[dict], str | None]:
                return await _fetch_page(session, token, cursor)

            try:
                yield fetch
            except Exception as exc:
                # SDK task groups wrap exceptions raised inside their scope. Let
                # them close first and preserve the caller's validation errors.
                caller_error = exc
    except Exception as exc:
        if caller_error is None:
            raise outbound.failure(exc) from None
    if caller_error is not None:
        raise caller_error


async def discover_remote(source: dict, cursor: str | None = None) -> tuple[list[dict], str | None]:
    """Read a single upstream page without registering it."""
    async with discovery_session(source) as fetch:
        return await fetch(cursor)
