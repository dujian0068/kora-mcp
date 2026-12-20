"""Client and operator credentials are independent of the gateway protocol."""

import os
from secrets import compare_digest

from kora_mcp.core.errors import GatewayError


class GatewayAuth:
    def __init__(self, host: str, token: str | None = None, *, loopback_port: int | None = None):
        client = os.getenv("MCP_TOKEN", "") if token is None else token
        admin = os.getenv("MCP_ADMIN_TOKEN", "")
        if host not in {"localhost", "127.0.0.1", "::1"} and not client:
            raise ValueError("Set MCP_TOKEN before listening on a non-loopback interface")
        for key, value in (("MCP_TOKEN", client), ("MCP_ADMIN_TOKEN", admin)):
            if value and (not value.isascii() or not value.isprintable() or " " in value):
                raise ValueError(f"{key} must contain only visible ASCII characters")
        if admin and admin == client:
            raise ValueError("MCP_TOKEN and MCP_ADMIN_TOKEN must differ")
        self._client = b"Bearer " + client.encode() if client else None
        self._admin = b"Bearer " + admin.encode() if admin else None
        self._loopback_port = loopback_port

    def authenticate(self, request, *, management: bool) -> bool:
        """Return True only for an operator on a management path. Reject ambiguous credentials."""
        values = request.headers.getlist("authorization")
        client = self._client
        # Only the dedicated local socket has a different client policy.
        # Neither Host nor forwarded headers identify a listener.
        if (self._loopback_port is not None
                and request.scope.get("server") == ("127.0.0.1", self._loopback_port)
                and request.scope.get("scheme") == "http"
                and request.client and request.client.host == "127.0.0.1"):
            client = None
        if not values and client is None:
            return False
        if len(values) == 1:
            header = values[0].encode("latin1")
            if management and self._admin and compare_digest(header, self._admin):
                return True
            if client and compare_digest(header, client):
                return False
        raise GatewayError(401, "UNAUTHORIZED", "请提供有效的访问令牌。")
