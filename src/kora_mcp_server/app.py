"""Stateless MCP gateway and optional deployment console."""

import asyncio
import hashlib
import logging
import os
import secrets
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from kora_mcp.adapters.mcp import security
from kora_mcp.core.config import MAX_CONFIG_BYTES, default_timeout, read_config, validate_source_bindings
from kora_mcp.core.errors import GatewayError
from kora_mcp.local import load_modules
from kora_mcp_server.api import admin, failures, identity, integrations, upstreams
from kora_mcp_server.api.auth import GatewayAuth
from kora_mcp_server.api.protocol import create_server
from kora_mcp_server.api.transport import RESOLVE, Ingress, ProtectedAPI, error_response
from kora_mcp_store.registration import Registration
from kora_mcp_store.store import Store

from . import workers as discovery_workers
from .sdk_logging import install_log_filters

STATIC = Path(__file__).resolve().parent / "api" / "static"
LOCAL = ("localhost", "127.0.0.1", "[::1]")


async def health(request: Request):
    return JSONResponse({"status": "ok"})


async def ready(request: Request):
    state = request.app.state
    can_read = state.running and not state.draining and await state.store.ready()
    # A shutdown signal may have arrived while the database read was pending.
    if can_read and state.running and not state.draining:
        return JSONResponse({"status": "ready"})
    return JSONResponse({"status": "not_ready"}, 503)


async def gateway_error(request: Request, exc: GatewayError):
    return error_response(request, exc)


def _byte_limit(key: str) -> int:
    try:
        limit = int(os.getenv(key, "1048576"))
        if limit > 0:
            return limit
    except ValueError:
        pass
    raise ValueError(f"{key} must be a positive integer")


def _drain_ms() -> int:
    try:
        value = int(os.getenv("MCP_DRAIN_MS", "1000"))
        if 0 <= value <= 60000:
            return value
    except ValueError:
        pass
    raise ValueError("MCP_DRAIN_MS must be between 0 and 60000")


class GatewayServer(uvicorn.Server):
    """Keep probes reachable while the load balancer removes this instance."""

    def handle_exit(self, sig, frame):
        self.config.app.state.draining = True
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets=None):
        # Uvicorn's normal lifespan shutdown happens after it closes listeners.
        # Mark the app first, then preserve Uvicorn's handling of in-flight calls.
        state = self.config.app.state
        state.draining = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + state.drain_ms / 1000
        while not self.force_exit and (remaining := deadline - loop.time()) > 0:
            await asyncio.sleep(min(0.1, remaining))
        await super().shutdown(sockets=sockets)


def create_app(host: str, token: str | None = None, *, loopback_port: int | None = None,
               extra_hosts: tuple[str, ...] = ()) -> Starlette:
    auth = GatewayAuth(host, token, loopback_port=loopback_port)
    allowed = list(LOCAL) + [h + ":*" for h in LOCAL] + list(extra_hosts)
    allowed.extend(h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip())
    default_timeout()  # Validate before accepting registrations.
    max_response = _byte_limit("MCP_MAX_RESPONSE_BYTES")
    _byte_limit("MCP_MAX_OUTBOUND_BYTES")
    drain_ms = _drain_ms()
    workers = int(os.getenv("MCP_UPSTREAM_WORKERS", "4"))
    if not 0 <= workers <= 32:
        raise ValueError("MCP_UPSTREAM_WORKERS must be between 0 and 32")
    validate_source_bindings()
    load_modules()
    install_log_filters()
    store = Store(os.getenv("MCP_DATABASE_URL", "").strip(), workers_enabled=workers > 0)
    bootstrap = os.getenv("MCP_CONFIG_FILE")
    manager = StreamableHTTPSessionManager(
        app=create_server(), json_response=True, stateless=True,
        security_settings=TransportSecuritySettings(allowed_hosts=allowed),
        max_request_body_size=MAX_CONFIG_BYTES,
    )

    @asynccontextmanager
    async def lifespan(app):
        await store.open()
        try:
            if bootstrap:
                with Registration("bootstrap") as audit:
                    data = await asyncio.to_thread(read_config, Path(bootstrap))
                    audit.inputs(data)
                    audit.complete(await store.import_config(data, skip_existing=True))
            async with manager.run(), discovery_workers.running(store, workers):
                app.state.running = True
                try:
                    yield
                finally:
                    app.state.running = False
        finally:
            await store.close()

    index = (STATIC / "index.html").read_text(encoding="utf-8")

    async def console(request):
        # Restricted reverse proxies may publish only /admin/. Keep the
        # authorization response out of the normal console and its assets.
        if (request.scope["path"].endswith("/admin/index.html")
                and any(k in request.query_params for k in ("state", "code", "error"))):
            return await oauth_callback(request)
        return HTMLResponse(index, headers={"Cache-Control": "no-store"})

    async def oauth_callback(request):
        # Only the initiating tab may exchange a proof. Never reflect the query.
        return FileResponse(STATIC / "oauth-callback.html", headers={
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            ),
        })

    app = Starlette(
        routes=[
            Route("/healthz", health),
            Route("/readyz", ready),
            Route("/mcp", StreamableHTTPASGIApp(manager),
                  middleware=[Middleware(ProtectedAPI, role="mcp", auth=auth)]),
            Route(RESOLVE, identity.resolve, methods=["POST"],
                  middleware=[Middleware(ProtectedAPI, role="resolve", auth=auth)]),
            Route("/oauth/callback", oauth_callback, methods=["GET"]),
            Mount("/admin/v1", routes=[
                *upstreams.routes,
                Route("/tool-failures", failures.listing, methods=["GET"]),
                Route("/local-handlers", admin.local_handlers, methods=["GET"]),
                Route("/import", admin.import_file, methods=["POST"]),
                Route("/openapi/preview", integrations.preview, methods=["POST"]),
                Route("/sources/{key}/catalog", integrations.catalog, methods=["GET"]),
                Route("/sources/{key}/discover", admin.discover, methods=["POST"]),
                Route("/tools", admin.create_tool, methods=["POST"]),
                Route("/tools/{key}/test", admin.test_tool, methods=["POST"]),
                Route("/tools/{key}/move-preview", admin.preview_move, methods=["POST"]),
                Route("/tools/{key}", admin.record, methods=["GET", "PUT", "PATCH", "DELETE"]),
                Route("/{resource}", admin.listing),
                Route("/{resource}/{key}", admin.record, methods=["GET", "PUT"]),
            ], middleware=[Middleware(ProtectedAPI, role="admin", auth=auth)]),
            Route("/admin/", console),
            Route("/admin/index.html", console),
            Mount("/admin", app=StaticFiles(directory=STATIC, html=True)),
        ],
        lifespan=lifespan,
        exception_handlers={GatewayError: gateway_error},
    )
    app.state.store = store
    app.state.tool_failures = deque(maxlen=failures.HISTORY_LIMIT if os.getenv("MCP_ADMIN_TOKEN") else 0)
    app.state.running = False
    app.state.draining = False
    app.state.drain_ms = drain_ms
    # Even anonymous deployments need opaque cursors and tamper-evident previews.
    app.state.cursor_key = secrets.token_bytes(32)
    if os.getenv("MCP_UPSTREAM_KEY_ID"):
        try:
            key = security.key_for(os.environ["MCP_UPSTREAM_KEY_ID"])
            app.state.cursor_key = hashlib.blake2b(b"admin/cursors/v1", key=key, digest_size=32).digest()
        except GatewayError:
            # Emergency disable and unrelated routes remain available during key outages.
            logging.getLogger("kora_mcp").warning("operation=load_upstream_key failure=KEY_UNAVAILABLE")
    app.state.max_response = max_response
    app.add_middleware(Ingress, hosts=allowed)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    # Avoid logging HTTP requests, credentials, MCP sessions or untrusted payloads.
    for name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    host = os.getenv("MCP_HOST", "127.0.0.1")
    port = int(os.getenv("MCP_PORT", "8765"))
    if any(key.startswith("MCP_LAN_") for key in os.environ):
        from .lan import private_server

        server = private_server(host, port)
    else:
        app = create_app(host)
        server = GatewayServer(uvicorn.Config(app, host=host, port=port, access_log=False, workers=1))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(3)
