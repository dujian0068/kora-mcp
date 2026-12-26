"""HTTP ingress and per-route deployment credentials. No client-specific policies."""

import json
import logging
from time import monotonic
from uuid import uuid4

from mcp import types
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from pydantic import ValidationError
from simplejson import RawJSON
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import get_route_path

from kora_mcp.core import numbers
from kora_mcp.core.config import MAX_CONFIG_BYTES, config_decimal, valid_name
from kora_mcp.core.errors import GatewayError

from ..sdk_logging import sdk_log_scope
from . import failures
from .auth import GatewayAuth
from .protocol import read_selection

logger = logging.getLogger("kora_mcp")
RESOLVE = "/agent/v1/tools/resolve"
_METHODS = {"initialize", "ping", "tools/list", "tools/call"}


def error_response(request, exc):
    _mark_rejected(request, exc.code)
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
    body = {"code": exc.code, "message": exc.message, "request_id": request.state.request_id}
    if hasattr(exc, "item_index"):
        body["item_index"] = exc.item_index
    return JSONResponse(body, status_code=exc.status, headers=headers)


def _check_origin(request, path, hosts):
    if path in ("/healthz", "/readyz"):
        return
    host = request.headers.get("host", "")
    if host not in hosts:
        base, _, port = host.rpartition(":")
        if not port.isdigit() or base + ":*" not in hosts:
            raise GatewayError(421, "INVALID_HOST", "未允许此 Host。")
    origin = request.headers.get("origin")
    if origin and (path == "/mcp" or origin != request.scope["scheme"] + "://" + host):
        raise GatewayError(403, "INVALID_ORIGIN", "请求来源不允许。")


async def read_body(request, *, yaml=False, configuration=False):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_CONFIG_BYTES:
            raise GatewayError(413, "BODY_TOO_LARGE", "请求体超过 1 MiB。")
        raw.extend(chunk)
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime != ("application/yaml" if yaml else "application/json"):
        raise GatewayError(400, "INVALID_CONTENT_TYPE", "请检查 Content-Type。")
    try:
        text = raw.decode()
        value = text if yaml else numbers.loads(
            text, parse_decimal=config_decimal if configuration else numbers.decimal_number,
        )
        if not yaml:
            numbers.dumps(value).encode()
        request.state.body = value
    except (ValueError, RecursionError):
        raise GatewayError(400, "INVALID_BODY", "请求体编码或 JSON 格式错误。") from None
    return bytes(raw)


def _mark_rejected(request, code):
    request.state.outcome = "rejected"
    request.state.failure = code


def _rpc_error(request, number, code, message, *, status=200):
    _mark_rejected(request, code)
    body = getattr(request.state, "body", None)
    rid = body.get("id") if isinstance(body, dict) else None
    return JSONResponse({
        "jsonrpc": "2.0", "id": rid if type(rid) in (str, int) else None,
        "error": {"code": number, "message": message,
                  "data": {"code": code, "request_id": request.state.request_id}},
    }, status_code=status)


def _validate_rpc(request):
    """Prevalidate only the MCP envelope. Never log or echo SDK validation errors."""
    rpc = request.state.body
    if not isinstance(rpc, dict) or rpc.get("jsonrpc") != "2.0" or not isinstance(rpc.get("method"), str):
        return _rpc_error(request, -32600, "INVALID_REQUEST", "无效的 JSON-RPC 请求。", status=400)
    method = rpc["method"]
    version = request.headers.get("mcp-protocol-version")
    if method != "initialize" and version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _rpc_error(request, -32600, "INVALID_PROTOCOL_VERSION", "不支持的 MCP 协议版本。", status=400)
    if "id" not in rpc:
        request.state.method = "notification"
        try:
            types.JSONRPCNotification.model_validate(rpc)
            types.ClientNotification.model_validate(rpc)
        except ValidationError:
            # Notifications never receive a JSON-RPC response, even if ignored.
            _mark_rejected(request, "INVALID_NOTIFICATION")
            return Response(status_code=202)
        return None
    if type(rpc["id"]) not in (str, int):
        return _rpc_error(request, -32600, "INVALID_REQUEST", "请求 ID 无效。", status=400)
    if method not in _METHODS:
        return _rpc_error(request, -32601, "METHOD_NOT_FOUND", "未知的 MCP 方法。")
    request.state.method = method
    if method == "tools/call" and isinstance(rpc.get("params"), dict):
        # Preserve only the public tool name when SDK envelope validation fails.
        name = rpc["params"].get("name")
        request.state.tool = name if valid_name(name) else "invalid"
    try:
        types.JSONRPCRequest.model_validate(rpc)
        types.ClientRequest.model_validate(rpc)
        if method == "tools/call":
            params = rpc["params"]
            if not valid_name(params["name"]):
                raise ValueError
            if not isinstance(params.get("arguments", {}), dict):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        return _rpc_error(request, -32602, "INVALID_PARAMS", "请检查 MCP 方法的参数结构。")
    return None


def _tool_failure(request, code, message):
    request.state.outcome = "timeout" if code == "TIMEOUT" else "error"
    request.state.failure = code
    error = {"code": code, "message": message, "request_id": request.state.request_id}
    return JSONResponse({
        "jsonrpc": "2.0", "id": request.state.body["id"],
        "result": {"isError": True, "content": [{"type": "text", "text": json.dumps(error, ensure_ascii=False)}]},
    })


def _check_response(request, body):
    """Only SDK-owned replies need parsing. Gateway handlers mark their own outcome."""
    if request.state.outcome is None:
        # Initialization, ping or an SDK failure before the gateway handler ran.
        error = json.loads(body).get("error")
        if error:
            if error.get("code") == -32602:
                return _rpc_error(request, -32602, "INVALID_PARAMS", "请检查 MCP 方法的参数结构。")
            return _rpc_error(request, -32603, "INTERNAL_ERROR", "调用失败。")
    elif request.state.outcome != "success":
        return None  # Preserve the original error even with a tiny response budget.
    deadline = getattr(request.state, "tool_deadline", None)
    if deadline is not None and monotonic() >= deadline:
        return _tool_failure(request, "TIMEOUT", "执行超时，请确认上游状态。")
    if len(body) <= request.app.state.max_response:
        return None
    if request.state.method == "tools/call":
        if trace := getattr(request.state, "diagnostic", None):
            trace.mark("OUTPUT_TOO_LARGE")
        return _tool_failure(request, "OUTPUT_INVALID", "工具响应过大。")
    if request.state.method == "tools/list":
        return _rpc_error(request, -32001, "CATALOG_TOO_LARGE", "所选工具的描述过大，请拆分清单。")
    return _rpc_error(request, -32001, "RESPONSE_TOO_LARGE", "响应超过大小上限。")


async def _dispatch_mcp(app, request, raw, send):
    """Replay one bounded POST. Hold the SDK's JSON response until its size is known."""
    sent = False
    start = None
    parts = []

    async def replay():
        nonlocal sent
        if sent:
            return await request.receive()
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    async def checked(message):
        nonlocal start
        if message["type"] == "http.response.start" and message["status"] == 200:
            start = message
        elif start is None:
            await send(message)
        else:
            # The gateway always runs StreamableHTTP in JSON-only mode for POST.
            parts.append(message.get("body", b""))
            if not message.get("more_body", False):
                body = b"".join(parts)
                # Pydantic emits Decimal as a quoted string. Use the same
                # validated JSON as the text block for structuredContent.
                exact = getattr(request.state, "exact_result", None)
                tools = getattr(request.state, "exact_tools", None)
                if (exact is not None or tools is not None) and request.state.outcome == "success":
                    envelope = numbers.loads(body)
                    if "result" in envelope:
                        if tools is not None:
                            envelope["result"]["tools"] = tools
                        else:
                            # Only a validated JSON object or the fixed status result reaches here.
                            envelope["result"]["structuredContent"] = RawJSON(exact)
                        body = numbers.dumps(envelope).encode()
                        MutableHeaders(scope=start)["content-length"] = str(len(body))
                replacement = _check_response(request, body)
                if replacement:
                    await replacement(request.scope, replay, send)
                else:
                    await send(start)
                    await send({"type": "http.response.body", "body": body})
    await app(request.scope, replay, checked)


class ProtectedAPI:
    """Credentials follow the matched route, independent of ASGI mount prefixes."""

    def __init__(self, app, *, role, auth: GatewayAuth):
        self.app, self.role, self.auth = app, role, auth

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        management = self.role == "admin" and not scope.get("kora_mcp.client_only")
        operator = self.auth.authenticate(request, management=management)
        if request.app.state.draining:
            raise GatewayError(503, "SERVER_DRAINING", "实例正在停止接收新请求。")
        if self.role == "admin" and not operator:
            from .public_catalog import catalog

            response = await catalog(request)
            return await response(scope, receive, send)
        if self.role == "resolve":
            request.state.method = "resolve"
        if self.role == "admin":
            # A matched admin handler reads its body inside its registration
            # scope so even decoding failures are counted once, after auth.
            return await self.app(scope, receive, send)
        if self.role == "mcp":
            read_selection(request)
        if request.method not in ("POST", "PUT"):
            return await self.app(scope, receive, send)
        try:
            raw = await read_body(request)
        except GatewayError as exc:
            if self.role != "mcp" or exc.code != "INVALID_BODY":
                raise
            return await _rpc_error(request, -32700, "PARSE_ERROR", "JSON 无效。", status=400)(scope, receive, send)
        if self.role != "mcp" or request.method != "POST":
            return await self.app(scope, receive, send)
        request.state.method = "unknown"
        invalid = _validate_rpc(request)
        if invalid:
            return await invalid(scope, receive, send)
        await _dispatch_mcp(self.app, request, raw, send)


class Ingress:
    def __init__(self, app, *, hosts):
        self.app, self.hosts = app, hosts

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        request.state.request_id = str(uuid4())
        request.state.started = monotonic()
        request.state.method = request.method
        request.state.tool = "-"
        request.state.outcome = request.state.failure = None
        status = 500
        path = get_route_path(scope)

        async def respond(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request.state.request_id
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                if path.startswith("/admin"):
                    headers["Content-Security-Policy"] = (
                        "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                    )
            await send(message)

        try:
            with sdk_log_scope(request.state):
                try:
                    _check_origin(request, path, self.hosts)
                except GatewayError as exc:
                    return await error_response(request, exc)(scope, receive, respond)
                await self.app(scope, receive, respond)
        finally:
            state = request.state
            outcome = state.outcome or ("success" if status < 400 else "error")
            if status >= 400 and outcome == "success":
                outcome = "error"
            failure = state.failure or (f"HTTP_{status}" if status >= 400 else "-")
            elapsed_ms = int((monotonic() - state.started) * 1000)
            detail = failures.record(request, outcome, failure, status, elapsed_ms)
            logger.log(logging.WARNING if outcome == "rejected" else logging.INFO,
                       "request_id=%s method=%s tool=%s outcome=%s failure=%s status=%d elapsed_ms=%d%s",
                       state.request_id, state.method, state.tool, outcome, failure, status, elapsed_ms, detail)
