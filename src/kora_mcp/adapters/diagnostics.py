"""Request-local observations. Only fixed labels and numbers may enter the request log."""

import re
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import httpx
from mcp.shared.exceptions import McpError

from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError, ToolError

_current = ContextVar("tool_diagnostic", default=None)
_METHODS = {"initialize": "initialize", "notifications/initialized": "initialized", "tools/call": "call"}
_HTTP = {400: "BAD_REQUEST", 401: "AUTH_FAILED", 402: "QUOTA", 403: "FORBIDDEN", 404: "NOT_FOUND",
         408: "UPSTREAM_TIMEOUT", 422: "INVALID_ARGUMENT", 429: "RATE_LIMITED", 504: "UPSTREAM_TIMEOUT"}
_RPC = {-32700: "PARSE_ERROR", -32600: "INVALID_REQUEST", -32601: "METHOD_NOT_FOUND",
        -32602: "INVALID_ARGUMENT", -32603: "RPC_INTERNAL"}
# Never promote an arbitrary exception string, server-defined field or status text to a log label.
_KNOWN = frozenset("TIMEOUT AUTH_FAILED FORBIDDEN UNREACHABLE TLS_FAILED TARGET_DENIED PROTOCOL_ERROR "
                   "OUTPUT_INVALID OUTPUT_TOO_LARGE KEY_UNAVAILABLE SECRET_ECHO TOOL_UNAVAILABLE "
                   "INVALID_ARGUMENT EXECUTION_ERROR STORE_UNAVAILABLE REGISTRY_UNAVAILABLE "
                   "INVALID_OUTPUT_JSON OUTPUT_SCHEMA_MISMATCH OUTPUT_BUSY PROVIDER_IN_OUTPUT OAUTH_UNSUPPORTED".split())
_CLUES = (
    ("RATE_LIMITED", r"rate[_ -]?limit|too many requests|frequen(?:cy|t)|限流|频率|频繁|请求次数"),
    ("QUOTA", r"quota|insufficient credit|out of credits|usage limit|额度|配额|积分不足|余额不足"),
    ("AUTH_FAILED", r"unauthori[sz]ed|invalid (?:api key|token)|token expired|令牌失效|凭据无效"),
    ("FORBIDDEN", r"forbidden|permission|not entitled|access denied|无权|权限|未授权"),
    ("INVALID_SYMBOL", r"invalid (?:stock|symbol|ticker)|unknown symbol|(?:股票|证券)代码(?:错误|无效|不存在)"),
    ("INVALID_DATE", r"date range|invalid date|日期范围|日期格式|时间范围"),
    ("INVALID_ARGUMENT", r"invalid[_ -]?(?:param|argument|input)|required field|missing (?:field|param)|"
                         r"validation error|字段必填|参数|必填项"),
    ("NOT_SUPPORTED", r"not supported|unsupported|不支持"),
    ("UPSTREAM_TIMEOUT", r"timed? ?out|超时"),
    ("NOT_FOUND", r"not found|不存在|未找到"),
)
# The operator can see a short, single-line error sentence. Reject payloads, identifiers,
# URLs, headers, account numbers and credentials rather than trying to scrub full bodies.
_SENSITIVE = re.compile(
    r"secret|token|bearer|authorization|cookie|password|passwd|credential|api.?key|private|sensitive|"
    r"account|user.?id|client.?id|access.?key|密钥|密码|口令|凭证|账户|账号|令牌|授权码|验证码|"
    r"\d{4}|[a-z0-9]{24,}|[\w-]\.[\w-]|::|[a-f0-9]+:[a-f0-9]+:|[a-z0-9_-]{2,}[-_][a-z0-9_-]+[-_][a-z0-9_-]+",
    re.I,
)
_SENTENCE = re.compile(r"[\w \u4e00-\u9fff，。！？、（）,.:：()!?-]{1,160}")
_ERROR_WORD = re.compile(r"error|fail|invalid|denied|unavailable|missing|must be|cannot|exceed|失败|错误|异常|无效|不可用|不允许|超过", re.I)


def _echoed(text, args, *, exact=False):
    """Reject echoed argument values. Do not copy the argument tree into a diagnostic."""
    remaining = 256

    def visit(value):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            return True
        if isinstance(value, dict):
            return any(visit(v) for v in value.values())
        if isinstance(value, list):
            return any(visit(v) for v in value)
        part = str(value).strip().casefold() if value is not None else ""
        return bool(part) and (part == text if exact else part in text)

    return visit(args)


def _sentence(text, arguments):
    if (_SENTENCE.fullmatch(text) and not _SENSITIVE.search(text)
            and not _echoed(text.casefold(), arguments)):
        return text
    return None


@dataclass(slots=True)
class Diagnostic:
    stage: str = "prepare"
    timeout_ms: int | None = None
    cause: str | None = None
    upstream_http: int | None = None
    rpc_code: int | None = None
    upstream_code: int | None = None
    dispatched: bool = False
    summary: str | None = None

    def begin(self, stage):
        if not self.cause and self.stage != stage:
            self.stage = stage
            if stage in {"initialize", "initialized", "call", "http"}:
                self.upstream_http = None

    def mark(self, cause):
        if not self.cause:
            self.cause = cause

    def exception(self, exc):
        if isinstance(exc, BaseExceptionGroup):
            for child in exc.exceptions:
                self.exception(child)
            return
        # Validation can reject another field after the SDK exposed a safe-looking message.
        if isinstance(exc, (GatewayError, ToolError)) and (
                exc.code == "SECRET_ECHO" or getattr(exc, "diagnostic_code", None) == "SECRET_ECHO"):
            self.summary = self.upstream_code = None
            self.cause = "SECRET_ECHO"
        # OAuth invalid_grant is more specific than HTTP 400.
        if (self.stage == "credential" and self.cause == "BAD_REQUEST" and isinstance(exc, GatewayError)
                and exc.code == "AUTH_FAILED"):
            self.cause = "AUTH_FAILED"
        if self.cause:
            return
        if isinstance(exc, (GatewayError, ToolError)):
            if isinstance(exc, ToolError) and exc.diagnostic_code in _KNOWN:
                self.mark(exc.diagnostic_code)
            elif exc.code in _KNOWN:
                self.mark(exc.code)
        elif isinstance(exc, McpError):
            code = exc.error.code
            if type(code) is int and -(2**31) <= code < 2**31:
                self.rpc_code = code
            self.mark(_RPC.get(code, "RPC_ERROR"))
        elif isinstance(exc, httpx.ConnectTimeout):
            self.mark("CONNECT_TIMEOUT")
        elif isinstance(exc, httpx.ReadTimeout):
            self.mark("READ_TIMEOUT")
        elif isinstance(exc, httpx.WriteTimeout):
            self.mark("WRITE_TIMEOUT")
        elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            self.mark("TIMEOUT")
        elif isinstance(exc, (ssl.SSLError, httpx.NetworkError)):
            for _ in range(8):
                if isinstance(exc, ssl.SSLError):
                    self.mark("TLS_FAILED")
                    return
                if exc.__cause__ is None:
                    break
                exc = exc.__cause__
            self.mark("UNREACHABLE")
        elif isinstance(exc, httpx.ProtocolError):
            self.mark("PROTOCOL_ERROR")

    def upstream(self, reason, message, arguments, secrets):
        """Choose a fixed reason plus optional private, bounded error context."""
        if self.cause:
            return
        code = None
        if isinstance(message, str) and len(message) <= 4096 and message.lstrip().startswith("{"):
            try:
                message = numbers.loads(message)
            except (ValueError, RecursionError):
                message = None
        if isinstance(message, dict):
            code = message.get("code", message.get("error_code", message.get("err_code")))
            message = message.get("message") or message.get("msg") or message.get("error") or message.get("err_msg")
            if isinstance(message, dict):
                code = message.get("code", code)
                message = message.get("message")
        text = message if isinstance(message, str) and len(message) <= 4096 else ""
        if any(s and s.casefold() in text.casefold() for s in secrets):
            self.mark("SECRET_ECHO")
            return
        if isinstance(code, str) and re.fullmatch(r"-?[0-9]{1,6}", code):
            code = int(code)
        if (type(code) is int and abs(code) <= 999999 and str(code) not in secrets
                and not _echoed(str(code), arguments, exact=True)):
            self.upstream_code = code
        clue = next((name for name, pattern in _CLUES if re.search(pattern, text, re.I)), None)
        self.mark(clue or reason)
        text = text.strip()
        if clue or _ERROR_WORD.search(text):
            self.summary = _sentence(text, arguments)


@contextmanager
def observe(state, timeout_ms):
    state.diagnostic = Diagnostic(timeout_ms=timeout_ms)
    token = _current.set(state.diagnostic)
    try:
        yield
    except Exception as exc:
        state.diagnostic.exception(exc)
        raise
    finally:
        _current.reset(token)


def stage(name):
    if trace := _current.get():
        trace.begin(name)


def failed(exc, *, arguments=None):
    if trace := _current.get():
        trace.exception(exc)
        # Preserve a local tool's explicit user-facing validation hint, never a runtime exception.
        if (trace.stage == "local" and arguments is not None and isinstance(exc, ToolError)
                and exc.code == "INVALID_ARGUMENT" and isinstance(exc.message, str)):
            trace.summary = _sentence(exc.message, arguments)


def dns_failure(*, timeout):
    if trace := _current.get():
        trace.mark("DNS_TIMEOUT" if timeout else "DNS_FAILED")


async def request_started(request):
    if (trace := _current.get()) and (name := _METHODS.get(request.extensions.get("kora_method"))):
        trace.begin(name)
        if name == "call":
            trace.dispatched = True


def response_received(response):
    trace = _current.get()
    if not trace:
        return
    method = response.request.extensions.get("kora_method")
    if method not in _METHODS and trace.stage not in {"http", "credential"}:
        return
    if trace.cause:
        return
    trace.upstream_http = status = response.status_code
    if response.is_redirect:
        trace.mark("TARGET_DENIED")
    elif status >= 400:
        trace.mark(_HTTP.get(status, "UPSTREAM_5XX" if status >= 500 else "UPSTREAM_4XX"))
    elif response.headers.get("content-encoding", "identity").lower() != "identity":
        trace.mark("ENCODING_UNSUPPORTED")


async def request_tool(session, request, result_type, arguments, secrets):
    """Observe the SDK's typed error before its session group closes. Never resend a request."""
    trace = _current.get()
    try:
        result = await session.send_request(request, result_type)
    except McpError as exc:
        if trace and not trace.cause:
            code = exc.error.code
            if type(code) is int and -(2**31) <= code < 2**31:
                trace.rpc_code = code
            trace.upstream(_RPC.get(code, "RPC_ERROR"), exc.error.message, arguments, secrets)
        raise
    if trace and getattr(result, "isError", False):
        message = result.structuredContent
        if not message and result.content and result.content[0].type == "text":
            message = result.content[0].text
        trace.upstream("UPSTREAM_TOOL_ERROR", message, arguments, secrets)
    stage("output")
    return result
