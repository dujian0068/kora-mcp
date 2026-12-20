"""MCP lifecycle, health endpoints and shutdown behavior."""

import asyncio
import os
import signal
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.app import GatewayServer, create_app
from tests.support.gateway import offline_environment, selected_ids


@asynccontextmanager
async def client_for(host="127.0.0.1", token="", **settings):
    with offline_environment(**settings):
        app = create_app(host, token)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        ) as client:
            yield client


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_clients_ignore_and_restore_deployment_settings(self):
        deployment = {
            "MCP_DATABASE_URL": "postgresql:///outside_test",
            "MCP_TEST_DATABASE_URL": "postgresql:///separate_test",
            "MCP_CONFIG_FILE": "examples/local.yaml",
            "MCP_TOOL_MODULES": "outside_test.plugin",
            "MCP_SOURCE_BINDINGS": "invalid",
            "MCP_MAX_RESPONSE_BYTES": "0",
        }
        with patch.dict(os.environ, deployment), patch("kora_mcp_store.store.AsyncConnectionPool") as pool, \
                patch("kora_mcp_server.app.read_config") as read, patch("kora_mcp_server.app.Store.import_config") as bootstrap:
            for host, token in (("127.0.0.1", ""), ("0.0.0.0", "test-token")):
                with self.subTest(host=host):
                    async with client_for(host, token) as client:
                        self.assertEqual((await client.get("/healthz")).status_code, 200)
                        self.assertEqual((await client.get("/readyz")).status_code, 503)
                        self.assertTrue(deployment.keys().isdisjoint(os.environ))
                    self.assertEqual({k: os.environ[k] for k in deployment}, deployment)
            pool.assert_not_called()
            read.assert_not_called()
            bootstrap.assert_not_awaited()

    def test_drain_duration_is_bounded(self):
        for duration in ("-1", "60001", "nan", ""):
            with self.subTest(duration=duration), offline_environment(MCP_DRAIN_MS=duration):
                with self.assertRaisesRegex(ValueError, "MCP_DRAIN_MS"):
                    create_app("127.0.0.1", "")
        with offline_environment(MCP_DRAIN_MS="0"):
            self.assertEqual(create_app("127.0.0.1", "").state.drain_ms, 0)

    async def test_signal_stops_new_work_while_probes_and_inflight_requests_finish(self):
        self.enterContext(offline_environment(MCP_DRAIN_MS="50", MCP_ADMIN_TOKEN="admin"))
        app = create_app("127.0.0.1", "")
        server = GatewayServer(uvicorn.Config(app, log_config=None))
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_lookup(*args):
            entered.set()
            await release.wait()
            return {}

        app.state.store.ready = AsyncMock(return_value=True)
        app.state.store.resolve_ids = AsyncMock(side_effect=delayed_lookup)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            self.assertEqual((await client.get("/readyz")).status_code, 200)
            active = asyncio.create_task(client.post(RESOLVE, json=selected_ids(["example"])))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                with patch.object(uvicorn.Server, "shutdown", new_callable=AsyncMock) as close:
                    server.handle_exit(signal.SIGTERM, None)
                    self.assertTrue(server.should_exit)
                    shutting_down = asyncio.create_task(server.shutdown())
                    await asyncio.sleep(0)
                    close.assert_not_awaited()
                    self.assertEqual((await client.get("/healthz")).status_code, 200)
                    self.assertEqual((await client.get("/readyz")).status_code, 503)
                    app.state.store.ready.assert_awaited_once()
                    for path, headers in (("/mcp", {}), (RESOLVE, {}),
                                          ("/admin/v1/import", {"Authorization": "Bearer admin"})):
                        response = await client.post(path, headers=headers, json={})
                        self.assertEqual(response.status_code, 503)
                        self.assertEqual(response.json()["code"], "SERVER_DRAINING")
                    app.state.store.resolve_ids.assert_awaited_once()
                    release.set()
                    self.assertEqual((await active).status_code, 200)
                    await asyncio.wait_for(shutting_down, timeout=2)
                    close.assert_awaited_once()
            finally:
                release.set()
                await active

    async def test_ready_rechecks_drain_state_after_db_lookup(self):
        self.enterContext(offline_environment())
        app = create_app("127.0.0.1", "")

        async def stop_during_check():
            app.state.draining = True
            return True

        app.state.store.ready = stop_during_check
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            self.assertEqual((await client.get("/readyz")).status_code, 503)

    async def test_discovery_and_call(self):
        async with client_for() as client:
            self.assertEqual((await client.get("/healthz")).json(), {"status": "ok"})
            async with streamable_http_client("/mcp", http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listing = await session.list_tools()
                    self.assertEqual(listing.tools, [])
                    await session.send_ping()

    def test_invalid_deployment_limits_fail_at_startup(self):
        for key in ("MCP_MAX_RESPONSE_BYTES", "MCP_MAX_OUTBOUND_BYTES"):
            for invalid in ("0", "-1", "NaN", ""):
                with self.subTest(key=key, invalid=invalid), offline_environment(**{key: invalid}):
                    with self.assertRaisesRegex(ValueError, key):
                        create_app("127.0.0.1", "")

    def test_nonlocal_bind_requires_token(self):
        with offline_environment(), self.assertRaisesRegex(ValueError, "MCP_TOKEN"):
            create_app("0.0.0.0", "")

    async def test_authenticated_deployment(self):
        async with client_for("0.0.0.0", "test-token", MCP_ALLOWED_HOSTS="service:8765") as client:
            async def list_status(**headers):
                response = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={"Accept": "application/json, text/event-stream", **headers},
                )
                return response.status_code

            self.assertEqual((await client.get("/healthz")).status_code, 200)
            self.assertEqual(await list_status(), 401)
            self.assertEqual(await list_status(Authorization="Bearer wrong"), 401)
            client.headers["Authorization"] = "Bearer test-token"
            self.assertEqual(await list_status(Host="service:8765"), 200)
            self.assertEqual(await list_status(Host="unlisted:8765"), 421)
            self.assertEqual(await list_status(Origin="https://example.org"), 403)
