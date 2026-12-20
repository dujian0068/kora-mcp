"""The macOS listeners share the application, never the address-specific access policy."""

import asyncio
import errno
import ssl
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import uvicorn
from deploy.macos import serve

from kora_mcp.local import registry
from kora_mcp_server import workers
from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.app import create_app
from tests.integration.api.test_upstream_tls import credentials
from tests.support.gateway import ADMIN, CLIENT, RPC, SELECT, mock_registry, offline_environment, running, selected_ids

SETTINGS = {"ip": "192.168.5.142", "port": 8765, "network": "192.168.5.0/24"}
LOCAL = "http://127.0.0.1:8765"
LAN = "https://192.168.5.142:8765"
PEER = "192.168.5.38"


class ListenerPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def client(self, base, peer, headers=None):
        return await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=(peer, 12345)),
            base_url=base, headers=headers,
        ))

    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer", MCP_TOOL_MODULES="example.plugin",
                                              MCP_ALLOWED_HOSTS="192.168.5.142:8765"))
        self.enterContext(patch.object(registry, "_plugins", {}))
        plugin = replace(registry.get_handler("math.calculate"), name="private_calculator")
        self.enterContext(patch.object(registry, "_import_declarations", return_value={"private.calc": plugin}))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with patch.object(uvicorn.Config, "configure_logging"):
            server = serve.build_server(*serve.addresses(SETTINGS), tls, "agent")
        self.assertFalse(server.config.proxy_headers)
        self.app = server.config.app
        tools = registry.discover()["tools"]
        mock_registry(self.app.state.store, {"calculator": tools["calculator"], "alias": tools["private_calculator"]})
        self.local = await self.client(LOCAL, "127.0.0.1", {"Accept": RPC["Accept"]})
        self.lan = await self.client(LAN, PEER, RPC)

    @running
    async def test_admin_and_client_credentials_are_separate(self):
        profiles = "/admin/v1/mcp-profiles"
        self.assertEqual((await self.local.get("/admin/")).status_code, 200)
        self.assertEqual((await self.local.get(profiles)).status_code, 404)
        self.assertEqual((await self.local.get(profiles, headers=ADMIN)).status_code, 200)
        for path in ("/admin/", profiles, "/healthz", "/readyz"):
            self.assertEqual((await self.lan.get(path, headers=ADMIN)).status_code, 404)
        body = selected_ids(["calculator"])
        self.assertEqual((await self.local.post(RESOLVE, json=body)).status_code, 200)
        self.assertEqual((await self.local.post(RESOLVE, headers=CLIENT, json=body)).status_code, 401)
        self.assertEqual((await self.lan.post(RESOLVE, headers=ADMIN, json=body)).status_code, 401)
        spoof = {"Host": "127.0.0.1:8765", "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "http"}
        anonymous = await self.client(LAN, PEER, spoof)
        for path in ("/mcp", RESOLVE):
            self.assertEqual((await anonymous.post(path, json=body)).status_code, 401)

    @running
    async def test_wrong_socket_scheme_or_peer_cannot_access_gateway(self):
        for base, peer in ((LOCAL, PEER), (LAN, "192.168.6.3"), (LAN, "127.0.0.1"),
                           (LAN.replace("https:", "http:"), PEER), (LAN.replace("8765", "8766"), PEER)):
            with self.subTest(base=base, peer=peer):
                client = await self.client(base, peer, {**CLIENT, "X-Forwarded-For": PEER})
                self.assertEqual((await client.post(RESOLVE, json=selected_ids(["alias"]))).status_code, 404)

    @running
    async def test_local_plugin_alias_is_private_during_concurrent_discovery_and_execution(self):
        body = selected_ids(["calculator", "alias"])
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        call = {**rpc, "method": "tools/call", "params": {"name": "alias", "arguments": {"expression": "1+2"}}}

        async def requests(client):
            resolved = await client.post(RESOLVE, json=body)
            listed = await client.post("/mcp", headers={SELECT: "calculator,alias"}, json=rpc)
            called = await client.post("/mcp", json=call)
            return ([i["valid"] for i in resolved.json()["items"]],
                    [i["name"] for i in listed.json()["result"]["tools"]], called.json())

        local, remote = await asyncio.gather(requests(self.local), requests(self.lan))
        self.assertEqual(local[:2], ([True, True], ["calculator", "alias"]))
        self.assertFalse(local[2]["result"]["isError"])
        self.assertEqual(remote[:2], ([True, False], ["calculator"]))
        self.assertEqual(remote[2]["error"]["data"]["code"], "TOOL_UNAVAILABLE")


class MacGatewayTests(unittest.IsolatedAsyncioTestCase):
    def test_invalid_bind_or_missing_credentials_fail_closed(self):
        for ip in ("0.0.0.0", "127.0.0.1", "192.168.6.1", "8.8.8.8"):
            with self.assertRaises(ValueError):
                serve.addresses({**SETTINGS, "ip": ip})
        with self.assertRaises(ValueError):
            serve.build_server(*serve.addresses(SETTINGS), ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), "")
        with self.assertRaises(ValueError):
            serve.build_server(*serve.addresses(SETTINGS), None, "agent")

    async def test_lan_retries_only_the_configured_address_when_network_is_late(self):
        lan, _ = serve.addresses(SETTINGS)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        config = uvicorn.Config(None, log_config=None)
        config.load()
        gateway = serve.MacGateway(config, lan, tls)
        gateway.lifespan = SimpleNamespace(state={})
        gateway.servers = []
        listener = object()
        with patch.object(asyncio.get_running_loop(), "create_server", new_callable=AsyncMock) as bind:
            bind.side_effect = [OSError(errno.EADDRNOTAVAIL, "offline"), listener]
            self.assertFalse(await gateway.on_tick(1))
            self.assertFalse(await gateway.on_tick(2))
            self.assertEqual(bind.await_count, 1)
            gateway.retry_at = 0
            self.assertFalse(await gateway.on_tick(3))
            self.assertFalse(await gateway.on_tick(4))
            self.assertEqual(gateway.servers, [listener])
            self.assertEqual(bind.await_count, 2)
            for attempt in bind.await_args_list:
                self.assertEqual(attempt.args[1:], lan)
                self.assertIs(attempt.kwargs["ssl"], tls)

    async def test_http_and_tls_share_one_lifecycle_and_shut_down_together(self):
        self.enterContext(offline_environment(MCP_DRAIN_MS="0"))
        tls, cert = credentials(Path(self.enterContext(TemporaryDirectory())))
        app = create_app("127.0.0.1", "agent")
        config = uvicorn.Config(app, host="127.0.0.1", port=0, ws="none", proxy_headers=False,
                                log_config=None, access_log=False, lifespan="on")
        gateway = serve.MacGateway(config, ("127.0.0.1", 0), tls)
        with patch.object(workers, "running", wraps=workers.running) as scheduler:
            task = asyncio.create_task(gateway.serve())
            try:
                async with asyncio.timeout(5):
                    while gateway.lan_listener is None:
                        if task.done():
                            await task
                            self.fail("Gateway stopped during startup")
                        await asyncio.sleep(0.01)
                http, https = gateway.servers
                plain_port = http.sockets[0].getsockname()[1]
                tls_port = https.sockets[0].getsockname()[1]
                async with httpx.AsyncClient(trust_env=False, verify=ssl.create_default_context(cafile=cert)) as client:
                    plain = await client.get(f"http://127.0.0.1:{plain_port}/healthz")
                    secure = await client.get(f"https://127.0.0.1:{tls_port}/healthz",
                                              extensions={"sni_hostname": "server.example.test"})
                    self.assertEqual((plain.status_code, secure.status_code), (200, 200))
                scheduler.assert_called_once_with(app.state.store, 4)
            finally:
                gateway.should_exit = True
                await task
        self.assertFalse(http.is_serving() or https.is_serving() or app.state.running)
