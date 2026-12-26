"""Optional private HTTPS listener sharing the loopback server's application and lifespan."""

import asyncio
import errno
import ipaddress
import logging
import os
import ssl
import time
from functools import partial

import uvicorn
from starlette.responses import Response

from .api.transport import RESOLVE
from .app import GatewayServer, create_app

logger = logging.getLogger("kora_mcp")
LOCAL = "127.0.0.1"


class DualListenerGateway(GatewayServer):
    """Both sockets share the ASGI lifespan, connections, task registry and shutdown."""

    def __init__(self, config, lan, tls):
        super().__init__(config)
        self.lan = lan
        self.tls = tls
        self.lan_listener = None
        self.retry_at = 0

    async def on_tick(self, counter):
        if await super().on_tick(counter):
            return True
        if self.lan_listener is not None or time.monotonic() < self.retry_at:
            return False
        # Uvicorn's sockets argument applies one TLS context to every socket.
        # Attach the TLS socket to this same server with its own SSL context.
        loop = asyncio.get_running_loop()
        protocol = partial(self.config.http_protocol_class, config=self.config,
                           server_state=self.server_state, app_state=self.lifespan.state, _loop=loop)
        try:
            listener = await loop.create_server(protocol, *self.lan, ssl=self.tls, backlog=self.config.backlog)
        except OSError as exc:
            if exc.errno != errno.EADDRNOTAVAIL:
                logger.error("LAN listener failed: %s", exc)
                return True
            # The private address may not be ready at startup.
            # Keep localhost usable and never fall back to a wildcard address.
            if not self.retry_at:
                logger.warning("Waiting for the configured LAN address")
            self.retry_at = time.monotonic() + 10
            return False
        self.servers.append(listener)
        self.lan_listener = listener
        logger.info("LAN listener ready at https://%s:%d", *self.lan)
        return False


def _private_ip(value):
    ip = ipaddress.IPv4Address(value)
    if not any(ip in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Private listener requires RFC 1918 addresses")
    return str(ip)


class PrivateBoundary:
    """Authorize the socket peer, independently of proxy and Host headers."""

    def __init__(self, app, *, lan, peer, admin_host):
        self.app, self.lan, self.peer, self.admin_host = app, lan, peer, admin_host

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        address, peer = scope.get("server"), scope.get("client")
        if address == (LOCAL, self.lan[1]) and scope["scheme"] == "http" and peer and peer[0] == LOCAL:
            return await self.app(scope, receive, send)
        if address == self.lan and scope["scheme"] == "https" and peer and peer[0] == self.peer:
            hosts = [v for k, v in scope["headers"] if k == b"host"]
            path = scope["path"]
            if self.admin_host and hosts == [self.admin_host] and path.startswith("/admin/"):
                return await self.app(scope, receive, send)
            if hosts == [f"{self.lan[0]}:{self.lan[1]}".encode()] and (
                path in ("/mcp", RESOLVE, "/admin/v1/tools")
                or path.startswith("/admin/v1/tools/")
            ):
                scope["kora_mcp.client_only"] = True
                return await self.app(scope, receive, send)
        return await Response(status_code=404)(scope, receive, send)


def private_server(host, port):
    """Add a TLS-only, single-peer interface. Preserve authentication on both sockets."""
    if host != LOCAL or not os.getenv("MCP_TOKEN") or not os.getenv("MCP_ADMIN_TOKEN"):
        raise ValueError("Private listener requires loopback, client and operator credentials")
    lan = (_private_ip(os.environ["MCP_LAN_IP"]), port)
    peer = _private_ip(os.environ["MCP_LAN_PEER"])
    admin_host = os.getenv("MCP_LAN_ADMIN_HOST", "")
    if peer == lan[0] or not 1 <= port <= 65535 or admin_host == f"{lan[0]}:{port}":
        raise ValueError("Invalid private listener address or peer")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(os.environ["MCP_LAN_CERT_FILE"], os.environ["MCP_LAN_KEY_FILE"])
    hosts = [f"{lan[0]}:{port}"]
    if admin_host:
        hosts.append(admin_host)
    app = create_app(host, extra_hosts=tuple(hosts))
    app.add_middleware(PrivateBoundary, lan=lan, peer=peer, admin_host=admin_host.encode() if admin_host else None)
    config = uvicorn.Config(app, host=host, port=port, access_log=False, server_header=False,
                            proxy_headers=False, ws="none", workers=1, lifespan="on")
    return DualListenerGateway(config, lan, tls)
