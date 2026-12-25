"""Short authenticated MCP sessions. Never keep tokens in registry routes."""

import asyncio
import ssl
from contextlib import asynccontextmanager

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from kora_mcp.adapters import diagnostics, outbound
from kora_mcp.adapters.mcp import legacy as mcp
from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.wire import MCPClient
from kora_mcp.adapters.output import _check_fields, process_output, validate_output
from kora_mcp.core import numbers
from kora_mcp.core.config import MAX_TOOL_BYTES, _check_json, validate_config
from kora_mcp.core.errors import GatewayError, ToolError

MAX_PAGES = 200
MAX_ITEMS = 10000
MAX_BYTES = 32 * 1024 * 1024


def fault(code):
    return ToolError(code, "上游 MCP 请求未完成。")


def error_code(error):
    if isinstance(error, BaseExceptionGroup):
        return error_code(error.exceptions[0])
    if isinstance(error, (GatewayError, ToolError)):
        return error.code
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "TIMEOUT"
    if isinstance(error, (httpx.NetworkError, ssl.SSLError)):
        cause = error
        while cause:
            if isinstance(cause, ssl.SSLError):
                return "TLS_FAILED"
            cause = cause.__cause__
        return "UNREACHABLE"
    return "PROTOCOL_ERROR"


class _ExchangeClient(MCPClient):
    def __init__(self, exchange, **kwargs):
        super().__init__(**kwargs)
        self.exchange = exchange

    async def send(self, request, **kwargs):
        try:
            return await super().send(request, **kwargs)
        except Exception as exc:
            if request.extensions.get("kora_method"):
                diagnostics.failed(exc)
            if request.extensions.get("kora_method") != "notifications/initialized":
                raise
            # The SDK closes its writer on notification failure without passing
            # the exception to the session. Keep only the sanitized cause.
            self.exchange.failure = self.exchange.failure or error_code(exc)
            raise fault(self.exchange.failure) from None


class _QueryTokenTransport(httpx.AsyncBaseTransport):
    """Attach the provider's API key only to the final, policy-checked wire request."""

    def __init__(self, inner, credential):
        self.inner = inner
        self.credential = credential

    async def handle_async_request(self, request):
        wire = httpx.Request(
            request.method, request.url.copy_add_param("token", self.credential),
            headers=request.headers, stream=request.stream, extensions=request.extensions,
        )
        return await self.inner.handle_async_request(wire)

    async def aclose(self):
        await self.inner.aclose()


class Exchange:
    def __init__(self, server, credential, guard):
        self.server = server
        self.protected = security.sensitive_values(credential)
        self.credential = credential["access_token"] if isinstance(credential, dict) else credential
        self.extra_headers = credential.get("extra_headers", {}) if isinstance(credential, dict) else {}
        self.guard = guard
        self.auth_failure = None
        self.failure = None
        self.dispatched = False
        self.bytes_read = 0
        self.tool_count = 0

    async def _request(self, request):
        await outbound._guard_mcp_request(request)
        if self.failure:
            raise fault(self.failure)
        if request.url != httpx.URL(self.server["endpoint"]):
            self.failure = "TARGET_DENIED"
            raise fault(self.failure)
        request.headers.pop("Cookie", None)
        if not await self.guard():
            self.failure = "TOOL_UNAVAILABLE"
            raise fault(self.failure)
        # Only attach extra credentials to the exact, approved MCP destination.
        if self.extra_headers:
            if any(key in request.headers for key in self.extra_headers):
                raise fault("TARGET_DENIED")
            request.headers.update(self.extra_headers)
        await diagnostics.request_started(request)
        if request.extensions.get("kora_method") == "tools/call":
            # Beyond the final guard, the peer may have executed the operation.
            self.dispatched = True

    async def _response(self, response):
        if response.request.method != "DELETE" and response.status_code in (401, 403):
            diagnostics.response_received(response)
            self.failure = "AUTH_FAILED" if response.status_code == 401 else "FORBIDDEN"
            # The SDK queues notifications/initialized before its POST completes.
            # Classify the actual denied request, independent of coroutine timing.
            if response.request.extensions.get("kora_method") in ("initialize", "notifications/initialized", "tools/list"):
                self.auth_failure = self.failure
            raise fault(self.failure)
        if response.is_redirect:
            diagnostics.response_received(response)
            self.failure = "TARGET_DENIED"
            raise fault(self.failure)
        try:
            await outbound._guard_response(response)
        except ToolError as exc:
            # Some notification errors only close the SDK stream. Preserve the
            # actual cause and prevent any subsequent request on this session.
            self.failure = exc.code
            raise

    @asynccontextmanager
    async def open(self):
        diagnostics.stage("initialize")
        headers = {"Accept-Encoding": "identity"}
        transport = security.UpstreamTransport()
        if self.server["auth_type"] in ("bearer", "oauth2"):
            headers["Authorization"] = "Bearer " + self.credential
        elif self.server["auth_type"] == "api_key":
            headers["X-API-Key"] = self.credential
        elif self.server["auth_type"] == "query_token":
            transport = _QueryTokenTransport(transport, self.credential)
        else:
            raise fault("TOOL_UNAVAILABLE")
        timeout = self.server["timeout_ms"] / 1000
        try:
            async with _ExchangeClient(
                self,
                headers=headers, trust_env=False, follow_redirects=False, timeout=timeout,
                transport=transport,
                event_hooks={"response": [self._response], "request": [self._request]},
            ) as client:
                self.client = client
                async with streamable_http_client(self.server["endpoint"], http_client=client) as streams:
                    async with ClientSession(*streams[:2]) as session:
                        self.session = session
                        async with asyncio.timeout(timeout):
                            initialized = await session.initialize()
                            try:
                                for secret in self.protected:
                                    _check_fields(initialized.model_dump(), secret)
                            except ToolError:
                                raise fault("SECRET_ECHO") from None
                            if initialized.capabilities.tools is None:
                                raise fault("PROTOCOL_ERROR")
                        yield self
        except Exception as exc:
            diagnostics.failed(exc)
            raise fault(self.failure or error_code(exc)) from None

    def _result(self):
        reply = self.client.reply
        data = reply.data()
        try:
            for secret in self.protected:
                if secret.encode() in reply.raw:
                    raise fault("SECRET_ECHO")
                _check_fields(data, secret)
        except ToolError:
            raise fault("SECRET_ECHO") from None
        return data

    async def call(self, remote_name, arguments, output_schema):
        self.client.arguments = arguments
        params = types.CallToolRequestParams(name=remote_name, arguments=arguments)
        request = types.ClientRequest(types.CallToolRequest(params=params))
        await diagnostics.request_tool(self.session, request, types.CallToolResult, arguments, self.protected)
        return await process_output(self._call_result, output_schema)

    def _call_result(self, output_schema):
        result = types.CallToolResult.model_validate(self._result())
        text = validate_output(mcp._response_text(result), self.credential, output_schema)
        if len(self.protected) > 1:
            data = numbers.loads(text)
            for secret in self.protected[1:]:
                _check_fields(data, secret)
        return text

    async def pages(self, probe):
        cursor, seen, total = None, set(), 0
        for _ in range(MAX_PAGES):
            request = types.ListToolsRequest(params=types.PaginatedRequestParams(cursor=cursor))
            async with asyncio.timeout(self.server["timeout_ms"] / 1000):
                await self.session.send_request(types.ClientRequest(request), types.ListToolsResult)
            self.bytes_read += len(self.client.reply.raw)
            if self.bytes_read > MAX_BYTES:
                raise fault("SCAN_LIMIT")
            raw = await process_output(self._result)
            cursor = raw.get("nextCursor")
            if cursor is not None and (not isinstance(cursor, str) or not cursor or cursor in seen
                                       or len(cursor) > 8192):
                raise fault("INVALID_CURSOR")
            rows = raw["tools"]
            total += len(rows)
            self.tool_count = total
            if total > MAX_ITEMS:
                raise fault("SCAN_LIMIT")
            if probe:
                return
            try:
                checked = await asyncio.to_thread(normalize, rows)
            except (GatewayError, KeyError, ValueError, TypeError, RecursionError):
                raise fault("INVALID_SCHEMA") from None
            yield checked
            if cursor is None:
                return
            seen.add(cursor)
        raise fault("SCAN_LIMIT")


def normalize(rows):
    """Validate the exact JSON, before the SDK can coerce numeric metadata."""
    page = []
    for tool in rows:
        remote_name = tool["name"]
        annotations = tool.get("annotations") or {}
        hint = annotations.get("readOnlyHint")
        if hint is not None and type(hint) is not bool:
            raise ValueError
        entry = dict(description=tool.get("description") or remote_name, input_schema=tool["inputSchema"],
                     output_schema=tool.get("outputSchema"), read_only_hint=hint)
        if len(numbers.dumps(entry).encode()) + _check_json(entry) > MAX_TOOL_BYTES:
            raise ValueError
        validate_config("tools", "candidate", dict(
            kind="mcp", source_key="preview", group_name="preview", side_effects=True,
            description=entry["description"], input_schema=entry["input_schema"],
            output_schema=entry["output_schema"], target={"remote_name": remote_name},
        ))
        page.append((remote_name, entry))
    return page
