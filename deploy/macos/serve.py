"""One macOS gateway with a loopback console and a restricted HTTPS listener."""

import asyncio
import errno
import ipaddress
import json
import logging
import os
import ssl
import sys
import time
from functools import partial
from pathlib import Path

import psycopg
import uvicorn
from starlette.responses import Response

from kora_mcp.local.registry import plugin_handlers
from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.app import GatewayServer, create_app

ROOT = Path(__file__).resolve().parent.parent
LOCAL = "127.0.0.1"
logger = logging.getLogger("kora_mcp")


class ListenerBoundary:
    """Trust the actual socket, never forwarded client or host headers."""

    def __init__(self, app, *, local, lan, network, private_handlers):
        self.app = app
        self.local = local
        self.lan = lan
        self.network = network
        self.private_handlers = private_handlers

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        address, peer = scope.get("server"), scope.get("client")
        if address == self.local and scope.get("scheme") == "http" and peer and peer[0] == LOCAL:
            return await self.app(scope, receive, send)
        if (address != self.lan or scope.get("scheme") != "https" or not peer
                or scope["path"] not in ("/mcp", RESOLVE)
                or ipaddress.ip_address(peer[0]) not in self.network):
            return await Response(status_code=404)(scope, receive, send)
        scope["kora_mcp.hidden_handlers"] = self.private_handlers
        return await self.app(scope, receive, send)


class MacGateway(GatewayServer):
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
            # At login Wi-Fi may not yet have the configured private address.
            # Keep localhost usable and never fall back to a wildcard address.
            if not self.retry_at:
                logger.warning("Waiting for the configured LAN address")
            self.retry_at = time.monotonic() + 10
            return False
        self.servers.append(listener)
        self.lan_listener = listener
        logger.info("LAN listener ready at https://%s:%d", *self.lan)
        return False


def addresses(cfg):
    host = ipaddress.IPv4Address(cfg["ip"])
    network = ipaddress.IPv4Network(cfg["network"])
    port = cfg["port"]
    if (not network.is_private or host not in network or host.is_unspecified or host.is_loopback
            or host.is_link_local or host.is_multicast or host.is_reserved
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("Unexpected LAN interface, client range or port")
    return (str(host), port), network


def build_server(lan, network, tls, token):
    host, port = lan
    if not token:
        raise ValueError("Missing LAN client token")
    if not isinstance(tls, ssl.SSLContext):
        raise ValueError("The LAN listener requires TLS")
    app = create_app(host, token, loopback_port=port)
    app.add_middleware(ListenerBoundary, local=(LOCAL, port), lan=lan, network=network,
                       private_handlers=plugin_handlers())
    config = uvicorn.Config(
        app, host=LOCAL, port=port, access_log=False, server_header=False,
        proxy_headers=False, ws="none", workers=1, lifespan="on",
    )
    return MacGateway(config, lan, tls)


def main():
    if sys.argv[1:]:
        raise SystemExit("Run serve.py without a listener argument")
    os.chdir(ROOT / "app")
    for key in list(os.environ):
        if key.startswith(("MCP_", "PG", "POSTGRES_", "UVICORN_")):
            os.environ.pop(key)
    cfg = json.loads((ROOT / "instance.json").read_text())
    lan, network = addresses(cfg)
    secret, client = ROOT / "private", ROOT / "client"

    def setting(name, default):
        try:
            return (secret / name).read_text()
        except (OSError, UnicodeError):
            return default

    modules = cfg.get("local_modules", [])
    if not isinstance(modules, list) or not all(isinstance(name, str) and name.strip() for name in modules):
        raise ValueError("local_modules must be a list of module names")
    if modules:
        sys.path.insert(1, str(ROOT / "plugins"))
        os.environ["MCP_TOOL_MODULES"] = ",".join(modules)

    token = (client / "mcp.token").read_text().strip()
    admin = (secret / "admin.token").read_text().strip()
    if not admin or not token:
        raise ValueError("Both gateway credentials are required")
    runtime_dsn = f"host={ROOT / 'run'} port=5432 dbname=registry user=kora_mcp_runtime"
    os.environ.update(
        MCP_HOST=LOCAL, MCP_PORT=str(lan[1]), MCP_ALLOWED_HOSTS=f"{lan[0]}:{lan[1]}",
        MCP_ADMIN_TOKEN=admin, MCP_DATABASE_URL=runtime_dsn,
        PGPASSWORD=(secret / "runtime.password").read_text().strip(),
        MCP_CONTENT_CURSOR_KEY=(secret / "cursor.key").read_text().strip(),
        MCP_UPSTREAM_WORKERS="4", MCP_UPSTREAM_KEY_ID="k1",
        MCP_UPSTREAM_KEYS=setting("upstream.keys.json", "{}"),
        MCP_UPSTREAM_TARGETS=setting("upstream.targets.json", "[]"),
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(client / "gateway.pem", secret / "server.key")
    for _ in range(60):
        try:
            with psycopg.connect(runtime_dsn, connect_timeout=2) as conn:
                conn.execute("select name from kora_mcp.tool limit 0")
            break
        except psycopg.Error:
            time.sleep(1)
    else:
        raise SystemExit("The local registry is not ready.")

    logging.basicConfig(level=logging.INFO)
    for name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    server = build_server(lan, network, tls, token)
    server.run()
    if not server.started or server.lan_listener is None:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
