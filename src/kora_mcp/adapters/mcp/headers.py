"""Limits for operator-supplied fields on a single managed MCP connection."""

import re

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_VALUE = re.compile(r"[ -~]{1,4096}")
_RESERVED = frozenset({
    "accept", "accept-encoding", "authorization", "connection", "cookie", "expect",
    "forwarded", "host", "http2-settings", "keep-alive", "last-event-id", "origin",
    "range", "referer", "set-cookie", "te", "trailer", "transfer-encoding", "upgrade",
    "user-agent", "via", "cf-connecting-ip", "true-client-ip", "x-real-ip", "x-forwarded",
    "x-http-method", "x-http-method-override", "x-method-override",
})
_RESERVED_PREFIXES = ("content-", "mcp-", "proxy-", "sec-", "x-forwarded-", "x-original-", "x-rewrite-")


def validated_headers(headers, auth_type):
    """Reject duplicates and protocol overrides before making any network request."""
    if not isinstance(headers, dict) or not 1 <= len(headers) <= 16:
        raise ValueError
    names = set()
    size = 0
    for key, value in headers.items():
        if not isinstance(key, str) or not _NAME.fullmatch(key):
            raise ValueError
        # Some HTTP intermediaries normalize dots or underscores to hyphens.
        name = key.lower().replace("_", "-").replace(".", "-")
        if (name in names or name in _RESERVED or name.startswith(_RESERVED_PREFIXES)
                or (name == "x-api-key" and auth_type == "api_key")):
            raise ValueError
        if not isinstance(value, str) or not _VALUE.fullmatch(value) or value != value.strip():
            raise ValueError
        size += len(key) + len(value) + 4
        if size > 8192:
            raise ValueError
        names.add(name)
    return headers
