"""Check the TLS socket boundary independently of the host and proxy headers."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx

from kora_mcp.local import registry
from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.lan import private_server
from tests.integration.api.test_upstream_tls import credentials
from tests.support.gateway import ADMIN, CLIENT, RPC, mock_registry, offline_environment, running, selected_ids

HOST = "10.8.0.4"
PEER = "10.8.0.5"
LOCAL = "http://127.0.0.1:8765"
LAN = f"https://{HOST}:8765"
ADMIN_HOST = "console.example.test"
PROFILES = "/admin/v1/mcp-profiles"
CALLBACK = "https://" + ADMIN_HOST + "/gateway/admin/index.html"


class PrivateListenerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        _, cert = credentials(root)
        self.enterContext(offline_environment(
            MCP_TOKEN="agent", MCP_ADMIN_TOKEN="deployer", MCP_LAN_IP=HOST, MCP_LAN_PEER=PEER,
            MCP_LAN_ADMIN_HOST=ADMIN_HOST, MCP_LAN_CERT_FILE=cert, MCP_LAN_KEY_FILE=str(root / "key.pem"),
            MCP_UPSTREAM_OAUTH_REDIRECT_URI=CALLBACK,
        ))
        self.enterContext(patch("uvicorn.Config.configure_logging"))
        server = private_server("127.0.0.1", 8765)
        self.assertFalse(server.config.proxy_headers)
        self.app = server.config.app
        mock_registry(self.app.state.store, {"calculator": registry.discover()["tools"]["calculator"]})

    async def client(self, url=LAN, peer=PEER):
        transport = httpx.ASGITransport(app=self.app, client=(peer, 32451))
        return await self.enterAsyncContext(httpx.AsyncClient(transport=transport, base_url=url))

    @running
    async def test_auth_on_both_interfaces_and_no_ip_or_protocol_spoofing(self):
        data = selected_ids(["calculator"])
        for client in (await self.client(), await self.client(LOCAL, "127.0.0.1")):
            self.assertEqual((await client.post(RESOLVE, json=data)).status_code, 401)
            reply = await client.post(RESOLVE, json=data, headers=CLIENT)
            self.assertTrue(reply.json()["all_valid"])
        for url, peer in [(LAN, "10.8.0.6"), (LOCAL, PEER), (LAN.replace("https", "http"), PEER)]:
            client = await self.client(url, peer)
            spoof = {**CLIENT, "X-Forwarded-For": PEER, "X-Forwarded-Proto": "https"}
            self.assertEqual((await client.post(RESOLVE, json=data, headers=spoof)).status_code, 404)
            spoof.update(ADMIN, Host=ADMIN_HOST)
            self.assertEqual((await client.get(PROFILES, headers=spoof)).status_code, 404)

    @running
    async def test_client_catalog_rpc_and_operator_separation(self):
        client = await self.client()
        for path in ("/admin/", PROFILES, "/healthz", "/readyz"):
            self.assertEqual((await client.get(path, headers=ADMIN)).status_code, 404)
        for headers in ({}, ADMIN):
            self.assertEqual((await client.get("/admin/v1/tools", headers=headers)).status_code, 401)
        with patch("kora_mcp_server.api.public_catalog.summaries", new_callable=AsyncMock,
                   return_value=([], None, None)):
            self.assertEqual((await client.get("/admin/v1/tools", headers=CLIENT)).json()["items"], [])
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "calculator", "arguments": {"expression": "1+2"}}}
        result = await client.post("/mcp", headers=RPC, json=call)
        self.assertFalse(result.json()["result"]["isError"])

    @running
    async def test_proxy_origin_and_oauth_callback(self):
        client = await self.client()
        headers = {"Host": ADMIN_HOST, "Origin": "https://" + ADMIN_HOST,
                   "X-MCP-Admin-Base": CALLBACK.removesuffix("index.html")}
        self.assertEqual((await client.get(PROFILES, headers=headers)).status_code, 401)
        self.assertEqual((await client.get(PROFILES, headers={**headers, **CLIENT})).status_code, 404)
        reply = await client.get(PROFILES, headers={**headers, **ADMIN})
        self.assertEqual(reply.json()["redirect_uri"], CALLBACK)
        self.assertEqual((await client.post("/mcp", headers={**headers, **RPC})).status_code, 404)

    def test_no_wildcard_public_ip_or_missing_credentials(self):
        for change in ({"MCP_LAN_IP": "0.0.0.0"}, {"MCP_LAN_PEER": "8.8.8.8"},
                       {"MCP_LAN_PEER": HOST}, {"MCP_TOKEN": ""}, {"MCP_ADMIN_TOKEN": ""}):
            with self.subTest(change=change), patch.dict("os.environ", change), self.assertRaises(ValueError):
                private_server("127.0.0.1", 8765)
