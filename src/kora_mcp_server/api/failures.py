"""Private, bounded diagnostic snapshots. Never retain request, exception or response objects."""

from datetime import datetime, timezone

from kora_mcp.adapters.diagnostics import Diagnostic
from kora_mcp.core import numbers

from .management import page_response, query_params

HISTORY_LIMIT = 200
_STAGES = {
    "validate": "请求校验", "resolve": "工具查找", "prepare": "执行准备", "credential": "读取或刷新凭据",
    "initialize": "MCP 握手", "initialized": "MCP 初始化通知", "call": "上游工具调用",
    "output": "结果校验", "serialize": "响应处理", "local": "本地执行", "http": "HTTP 请求", "database": "数据库查询",
}
_REASONS = {
    "AUTH_FAILED": "上游认证失败，请检查凭据是否有效。",
    "OAUTH_UNSUPPORTED": "授权服务返回的配置或令牌格式不受支持。",
    "FORBIDDEN": "上游拒绝访问，请核对账号授权和数据权限。",
    "RATE_LIMITED": "上游提示请求过于频繁，请检查并发和频率限制。",
    "QUOTA": "上游提示额度不足，请检查套餐或用量。",
    "NOT_FOUND": "上游未找到请求的资源或会话。",
    "NOT_SUPPORTED": "上游不支持该操作。",
    "BAD_REQUEST": "上游拒绝了请求格式或参数。",
    "INVALID_ARGUMENT": "调用参数无效，请核对必填项、类型和允许的取值。",
    "INVALID_PARAMS": "MCP 调用参数格式不正确。",
    "INVALID_SYMBOL": "上游提示证券代码无效，请核对市场和代码格式。",
    "INVALID_DATE": "上游提示日期格式或区间无效。",
    "UPSTREAM_TIMEOUT": "上游报告处理超时。",
    "UPSTREAM_4XX": "上游拒绝了请求，请核对 HTTP 状态码。",
    "UPSTREAM_5XX": "上游服务返回了服务器错误。",
    "UPSTREAM_TOOL_ERROR": "上游通过 MCP isError 报告执行失败。",
    "UPSTREAM_ERROR": "调用上游失败，未获得进一步的错误信息。",
    "RPC_ERROR": "上游返回了 JSON-RPC 错误。",
    "RPC_INTERNAL": "上游报告 JSON-RPC 内部错误。",
    "METHOD_NOT_FOUND": "上游不支持该 MCP 方法。",
    "INVALID_REQUEST": "JSON-RPC 请求不符合协议。",
    "PARSE_ERROR": "JSON-RPC 消息解析失败。",
    "TOOL_UNAVAILABLE": "工具不可用，请核对工具、分组及来源状态。",
    "TIMEOUT": "已达到工具执行时限。",
    "CONNECT_TIMEOUT": "连接上游超时。",
    "READ_TIMEOUT": "等待上游响应超时。",
    "WRITE_TIMEOUT": "发送上游请求超时。",
    "DNS_FAILED": "上游域名解析失败，请检查 DNS 和域名配置。",
    "DNS_TIMEOUT": "等待上游域名解析超时。",
    "UNREACHABLE": "无法连接上游或连接已中断。",
    "TLS_FAILED": "TLS 握手或证书校验失败。",
    "TARGET_DENIED": "目标地址或重定向被网关拒绝。",
    "PROTOCOL_ERROR": "上游未完成 MCP 协议交互。",
    "ENCODING_UNSUPPORTED": "上游响应使用了不支持的内容编码。",
    "OUTPUT_INVALID": "结果格式或声明校验失败，或响应包含受限内容。",
    "OUTPUT_TOO_LARGE": "响应超过网关大小限制。",
    "OUTPUT_BUSY": "网关结果处理线程繁忙，请先核实工具执行状态。",
    "OUTPUT_SCHEMA_MISMATCH": "返回数据与已发布的输出声明不匹配，请核对字段和类型。",
    "INVALID_OUTPUT_JSON": "工具未返回有效的 JSON 字符串。",
    "PROVIDER_IN_OUTPUT": "返回结果含受保护的来源标识，已被网关拦截。",
    "KEY_UNAVAILABLE": "网关无法读取上游凭据的加密密钥。",
    "SECRET_ECHO": "上游响应包含受保护的凭据，已拦截。",
    "STORE_UNAVAILABLE": "网关暂时无法访问注册库。",
    "EXECUTION_ERROR": "本地工具执行失败。",
    "INTERNAL_ERROR": "网关处理时发生内部错误。",
}


def diagnostic(state, failure):
    trace = getattr(state, "diagnostic", None)
    if trace is None:
        stage = "resolve" if failure == "TOOL_UNAVAILABLE" else "validate"
        trace = Diagnostic(stage=stage)
    cause = trace.cause or failure
    message = _REASONS.get(cause, "请根据错误码和请求 ID 核对网关日志。")
    if trace.stage == "credential" and cause == "AUTH_FAILED":
        message = "上游拒绝续期或授权已过期，请重新授权。"
    if trace.dispatched and failure == "TIMEOUT":
        message += "上游可能已执行，请先确认结果。"
    return {
        "stage": trace.stage, "stage_label": _STAGES.get(trace.stage, "工具执行"),
        "cause": cause, "message": message, "summary": trace.summary,
        "upstream_http": trace.upstream_http, "rpc_code": trace.rpc_code, "upstream_code": trace.upstream_code,
        "timeout_ms": trace.timeout_ms, "dispatched": trace.dispatched,
    }


def record(request, outcome, failure, status, elapsed_ms):
    """Append metadata to the existing single request log line, without free text."""
    state = request.state
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    suffix = " time=" + timestamp
    if state.method not in ("tools/call", "tools/test") or outcome == "success":
        return suffix
    detail = diagnostic(state, failure)
    request.app.state.tool_failures.appendleft({
        "time": timestamp, "request_id": state.request_id, "tool": state.tool, "method": state.method,
        "outcome": outcome, "failure": failure, "status": status, "elapsed_ms": elapsed_ms, **detail,
    })
    for key in ("stage", "cause", "upstream_http", "rpc_code", "upstream_code", "timeout_ms", "dispatched"):
        if detail[key] is not None:
            suffix += f" {key}={detail[key]}"
    return suffix


async def listing(request):
    query_params(request, [])
    history = request.app.state.tool_failures
    payload = {"items": [], "limit": history.maxlen}
    # Always prefer the newest complete entries under a reduced response budget.
    remaining = request.app.state.max_response - len(numbers.dumps(payload).encode())
    for entry in history:
        remaining -= len(numbers.dumps(entry).encode()) + int(bool(payload["items"]))
        if remaining < 0 and payload["items"]:
            break
        payload["items"].append(entry)
    return page_response(request, payload, too_large="单条失败记录超过网关响应限制。")
