"""Per-call HTTP transport, approved source bindings and safe error translation."""

import asyncio

import httpx

from kora_mcp.core.config import Source, resolve_source
from kora_mcp.core.errors import GatewayError, ToolError

from . import diagnostics
from .mcp import security
from .mcp.wire import MCPClient
from .output import response_limit, too_large

# Reuse trust roots only. Sessions, cookies, authorization and connections are per invocation.
_TLS = httpx.create_ssl_context(trust_env=False)


def resolve_connection(kind: str, source: dict, key: str | None = None) -> tuple[str, str | None]:
    if not isinstance(source, dict) or source.get("kind") != kind:
        raise ValueError("来源类型不匹配")
    fields = source.copy()
    source_key = fields.pop("source_key", key)
    if key is not None and key != source_key:
        raise ValueError("来源名称不匹配")
    connection = resolve_source(source_key, Source.model_validate(fields))
    if connection is None:
        raise ValueError("来源不可用")
    if kind == "mcp":
        if not connection[1]:
            raise ValueError("MCP 来源需要认证")
        try:
            security.check_public_fields(connection[1], connection[0])
            security.check_host(connection[0])
        except GatewayError:
            raise ValueError("MCP 地址不在批准范围内") from None
    return connection


class _BoundedStream(httpx.AsyncByteStream):
    def __init__(self, stream, limit, reply=None):
        self.stream = stream
        self.limit = limit
        self.reply = reply

    async def __aiter__(self):
        remaining = self.limit
        async for chunk in self.stream:
            remaining -= len(chunk)
            if remaining < 0:
                exc = too_large()
                diagnostics.failed(exc)
                raise exc
            if self.reply is not None:
                self.reply.raw.extend(chunk)
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def _guard_response(response: httpx.Response):
    diagnostics.response_received(response)
    # The MCP SDK follows some 307/308 responses even when follow_redirects=False.
    if response.is_redirect:
        raise ToolError("UPSTREAM_ERROR", "不允许上游重定向")
    # The SDK treats a 404 as session termination only for requests. Unsuccessful
    # initialization notifications must also stop its writer before tools/call.
    if response.request.extensions.get("kora_method") == "notifications/initialized" and not response.is_success:
        raise ToolError("PROTOCOL_ERROR", "上游 MCP 初始化未完成。")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ToolError("UPSTREAM_ERROR", "不支持压缩的上游响应")
    limit = response_limit()
    if int(response.headers.get("content-length", 0)) > limit:
        raise too_large()
    reply = response.request.extensions.get("kora_reply")
    if reply is not None:
        reply.sse = response.headers.get("content-type", "").lower().startswith("text/event-stream")
    if response.is_stream_consumed:
        if len(response.content) > limit:
            raise too_large()
        if reply is not None:
            reply.raw.extend(response.content)
    else:
        response.stream = _BoundedStream(response.stream, limit, reply)


async def _guard_mcp_request(request: httpx.Request):
    # The one-shot proxy needs neither server notifications nor SSE resumption.
    if request.method == "GET":
        raise httpx.UnsupportedProtocol("MCP GET stream disabled")
    # The SDK attempts DELETE in a finally block. A stalled cleanup must not
    # extend the caller's deadline once asyncio.timeout has already fired.
    if request.method == "DELETE" and asyncio.current_task().cancelling():
        raise httpx.TimeoutException("MCP session deadline reached")


def client(token: str | None, *, mcp: bool) -> httpx.AsyncClient:
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    client_type = MCPClient if mcp else httpx.AsyncClient
    return client_type(
        headers=headers, trust_env=False, follow_redirects=False, timeout=None,
        transport=security.UpstreamTransport() if mcp else httpx.AsyncHTTPTransport(verify=_TLS, trust_env=False, retries=0),
        event_hooks={"response": [_guard_response], "request": [_guard_mcp_request] if mcp else []},
    )


def failure(error: Exception, *, remote: bool = True) -> ToolError:
    # SDK task groups wrap transport exceptions. Never forward an upstream error or URL.
    if isinstance(error, ExceptionGroup):
        return failure(error.exceptions[0], remote=remote)
    if isinstance(error, ToolError):
        return error
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return ToolError("TIMEOUT", "工具调用超时")
    if remote:
        return ToolError("UPSTREAM_ERROR", "上游工具调用失败")
    return ToolError("EXECUTION_ERROR", "本地工具执行失败")
