"""Limit third-party logs to safe metadata during HTTP requests and discovery jobs."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

_sdk_context = ContextVar("kora_mcp_log_context", default=None)


def _outside_gateway(record):
    # SDK and HTTP libraries can include request bodies, query strings, headers
    # and transport exceptions even when a host app only enables INFO logging.
    return _sdk_context.get() is None


def install_log_filters():
    """Preserve the host application's logger configuration outside gateway requests."""
    logging.getLogger().addFilter(redact_sdk_log)
    # Parent logger filters do not run on propagated records. Attach at the
    # emitting loggers used by our transports. addFilter is idempotent.
    for name in (
        "httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2",
        "httpcore.proxy", "httpcore.socks", "mcp", "client", "mcp.client.streamable_http",
        "mcp.server.lowlevel.server", "mcp.server.streamable_http", "mcp.server.streamable_http_manager",
        "mcp.server.transport_security", "mcp.shared.tool_name_validation",
    ):
        logging.getLogger(name).addFilter(_outside_gateway)


def redact_sdk_log(record):
    """SDK 1.x also logs directly through the root logger. Keep other apps' logs intact."""
    context = _sdk_context.get()
    if context and record.pathname.replace("\\", "/").endswith("/mcp/shared/session.py"):
        record.msg = "request_id=%s method=%s failure=sdk_session elapsed_ms=%d"
        record.args = (context.request_id, context.method, (monotonic() - context.started) * 1000)
        record.exc_info = record.exc_text = record.stack_info = None
    return True


@contextmanager
def sdk_log_scope(state):
    token = _sdk_context.set(state)
    try:
        yield
    finally:
        _sdk_context.reset(token)
