"""Gateway authentication and registry outages must not expose a fallback route."""

import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from kora_mcp_server.app import create_app
from tests.support.gateway import offline_environment
from tests.support.upstreams import check_contract


class GatewayAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_connection_profiles_are_operator_only_and_callback_is_bound_to_origin(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="operator"))
        app = create_app("127.0.0.1")
        path = "/admin/v1/mcp-profiles"
        headers = {"Authorization": "Bearer operator"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8765") as client:
            self.assertEqual((await client.get(path)).status_code, 404)
            self.assertEqual((await client.get(path, headers={"Authorization": "Bearer wrong"})).status_code, 401)
            result = await client.get(path, headers=headers)
            self.assertEqual(result.status_code, 200)
            check_contract("GET", path, 200, None, result.json())
            self.assertEqual(result.json()["redirect_uri"], "http://127.0.0.1:8765/oauth/callback")
            profiles = result.json()["profiles"]
            self.assertEqual(profiles["futu"]["scopes"], ["quote:read"])
            self.assertEqual(set(profiles), {"futu"})
            self.assertEqual(profiles["futu"]["endpoint"], "https://mcp.futunn.com/mcp")
            self.assertNotIn("operator", result.text)
            self.assertNotIn("?token=", result.text)
            self.assertEqual((await client.get(path + "?endpoint=x", headers=headers)).status_code, 400)
            disabled = await client.get("http://localhost:8765" + path, headers=headers)
            check_contract("GET", path, 200, None, disabled.json())
            self.assertIsNone(disabled.json()["redirect_uri"])
            https = "https://localhost:8765"
            with patch.dict("os.environ", MCP_UPSTREAM_OAUTH_REDIRECT_URI=https + "/oauth/callback"):
                self.assertEqual((await client.get(https + path, headers=headers)).json()["redirect_uri"],
                                 https + "/oauth/callback")
                self.assertIsNone((await client.get("https://127.0.0.1:8765" + path,
                                                   headers=headers)).json()["redirect_uri"])

    async def test_https_browser_behind_a_prefix_selects_only_configured_callback(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="operator", MCP_ALLOWED_HOSTS="console.example.test"))
        base = "https://console.example.test/kora-mcp/"
        path = "/admin/v1/mcp-profiles"
        operator = {"Authorization": "Bearer operator"}
        headers = {**operator, "X-MCP-Admin-Base": base + "admin/"}
        app = create_app("127.0.0.1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8765") as client:
            self.assertIsNone((await client.get(path, headers=headers)).json()["redirect_uri"])
            for suffix in ("oauth/callback", "admin/index.html"):
                uri = base + suffix
                with self.subTest(uri=uri), patch.dict("os.environ", MCP_UPSTREAM_OAUTH_REDIRECT_URI=uri):
                    for url in (path, "https://console.example.test" + path):
                        result = await client.get(url, headers=headers)
                        check_contract("GET", path, 200, None, result.json())
                        self.assertEqual(result.json()["redirect_uri"], uri)
                    # Direct SSH access still uses the loopback port of that browser.
                    local = await client.get("http://127.0.0.1:18765" + path, headers=operator)
                    self.assertEqual(local.json()["redirect_uri"], "http://127.0.0.1:18765/oauth/callback")
                    for invalid in ("https://other.example.test/kora-mcp/admin/", base + "other/admin/",
                                    base + "admin", base + "../admin/", base + "admin/?x", base + "admin/#x"):
                        wrong = await client.get(path, headers={**headers, "X-MCP-Admin-Base": invalid})
                        self.assertIsNone(wrong.json()["redirect_uri"])
                    for url in ("https://localhost", "http://localhost"):
                        wrong = await client.get(url + path, headers=headers)
                        self.assertIsNone(wrong.json()["redirect_uri"])
                    duplicate = await client.get(path, headers=[*headers.items(), ("X-MCP-Admin-Base", base + "admin/")])
                    self.assertIsNone(duplicate.json()["redirect_uri"])
                    self.assertEqual((await client.get(path, headers={"X-MCP-Admin-Base": base + "admin/"})).status_code,
                                     404)
            for bad in (base + "admin/wrong.html", base + "admin/index.html?x", base + "oauth/callback#frag",
                        "http://console.example.test/kora-mcp/admin/index.html"):
                with patch.dict("os.environ", MCP_UPSTREAM_OAUTH_REDIRECT_URI=bad):
                    self.assertIsNone((await client.get(path, headers=headers)).json()["redirect_uri"])

    async def test_web_callback_does_not_reflect_or_log_oauth_proof(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="operator"))
        app = create_app("127.0.0.1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8765") as client:
            for path in ("/oauth/callback", "/admin/index.html"):
                for answer in ("code=private-test-code", "error=access_denied"):
                    with self.assertLogs("kora_mcp", "INFO") as logs:
                        result = await client.get(path + "?state=example-state&" + answer)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.headers["cache-control"], "no-store")
                    self.assertEqual(result.headers["referrer-policy"], "no-referrer")
                    self.assertIn("frame-ancestors 'none'", result.headers["content-security-policy"])
                    self.assertIn('src="../admin/oauth-callback.js"', result.text)
                    self.assertIn('href="../admin/admin.css"', result.text)
                    self.assertNotIn('id="token"', result.text)
                    for value in ("private-test-code", "example-state", "operator"):
                        self.assertNotIn(value, result.text + str(logs.output))
            for path in ("/admin/", "/admin/index.html", "/admin/index.html?tab=servers"):
                self.assertIn('id="token"', (await client.get(path)).text)
            self.assertEqual((await client.post("/oauth/callback")).status_code, 405)
            self.assertEqual((await client.post("/admin/index.html?state=a&code=b")).status_code, 405)

    def test_credentials_are_independent_of_tool_identity(self):
        with offline_environment():
            create_app("127.0.0.1")
            with self.assertRaises(ValueError):
                create_app("0.0.0.0")
        with offline_environment(MCP_TOKEN="business", MCP_ADMIN_TOKEN="operator"):
            create_app("0.0.0.0")
        with offline_environment(MCP_ADMIN_TOKEN="operator"):
            create_app("127.0.0.1")
            with self.assertRaises(ValueError):
                create_app("0.0.0.0")
        with offline_environment(MCP_TOKEN="same", MCP_ADMIN_TOKEN="same"):
            with self.assertRaises(ValueError):
                create_app("127.0.0.1")

    def test_each_credential_rejects_invalid_values_without_echoing_the_secret(self):
        for variable in ("MCP_TOKEN", "MCP_ADMIN_TOKEN"):
            for value in ("not visible", "sensitive\n", "sensitive\t", "sensitive\x7f", "凭据"):
                with self.subTest(setting=variable, value=value), offline_environment(**{variable: value}):
                    with self.assertRaisesRegex(ValueError, variable) as error:
                        create_app("127.0.0.1")
                    self.assertNotIn(value, str(error.exception))

    async def test_authentication_never_changes_routes_or_grants_operator_permissions(self):
        key = str(uuid4())
        for token in ("", "client"):
            for admin in ("", "operator"):
                with self.subTest(client=bool(token), admin=bool(admin)), offline_environment(
                    MCP_TOKEN=token, MCP_ADMIN_TOKEN=admin
                ):
                    app = create_app("127.0.0.1")
                    business = {"Authorization": "Bearer client"} if token else {}
                    operator = {"Authorization": "Bearer operator"}
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                 base_url="http://localhost") as client:
                        for path in ("/admin/v1/mcp-servers", "/admin/v1/groups"):
                            self.assertEqual((await client.get(path, headers=business)).status_code, 404)
                        profiles = await client.get("/admin/v1/mcp-profiles", headers=operator)
                        self.assertEqual(profiles.status_code, 200 if admin else 401)
                        old = await client.post("/agent/v1/tools/batch-check", headers=business)
                        self.assertEqual(old.status_code, 404)
                        for path in ("/mcp", "/agent/v1/tools/resolve", "/admin/v1/tools"):
                            method = "GET" if "admin" in path else "POST"
                            for bad in ({"Authorization": "Bearer wrong"},
                                        [("Authorization", "Bearer client"), ("Authorization", "Bearer operator")]):
                                denied = await client.request(method, path, headers=bad)
                                self.assertEqual(denied.status_code, 401)
                            if token:
                                self.assertEqual((await client.request(method, path)).status_code, 401)
                        with patch.object(app.state.store, "resolve_ids", return_value={}):
                            response = await client.post("/agent/v1/tools/resolve", headers=business,
                                                         json={"ids": [key]})
                            self.assertEqual(response.json()["items"], [
                                {"id": key, "valid": False, "code": "TOOL_UNAVAILABLE"}])

    async def test_missing_registry_is_a_service_error(self):
        self.enterContext(offline_environment())
        app = create_app("127.0.0.1")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client:
            key = str(uuid4())
            path = "/agent/v1/tools/resolve"
            self.assertEqual((await client.get("/readyz")).status_code, 503)
            response = await client.post(path, json={"ids": [key]})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "STORE_UNAVAILABLE")
            self.assertEqual(response.headers["cache-control"], "no-store")
            for wrong in [{"names": ["test"]}, {"ids": [key], "name": "test"}, None]:
                rejected = await client.post(path, json=wrong)
                self.assertEqual(rejected.status_code, 400)
            denied = await client.post(path, json={"ids": [key]}, headers={"Origin": "https://example.org"})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual((await client.get("/admin/v1/tools")).status_code, 503)
            self.assertEqual((await client.get("/admin/v1/tools?q=" + "x" * 121)).status_code, 400)
            self.assertEqual((await client.get("/admin/v1/tools?q=x&q=y")).status_code, 400)

    async def test_uncertain_read_only_flag_never_authorizes_dispatch(self):
        self.enterContext(offline_environment())
        app = create_app("127.0.0.1")
        key = str(uuid4())
        route = {"id": key, "name": "lookup", "timeout_ms": 5000}
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client:
            params = {"name": "lookup"}
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
            with (
                patch.object(app.state.store, "resolve_ids") as resolve_ids,
                patch.object(app.state.store, "resolve") as by_name,
                patch("kora_mcp.adapters.available_routes") as available,
                patch("kora_mcp.adapters.execute", return_value="{}") as execute,
            ):
                for extra in ({}, {"side_effects": None}, {"side_effects": 0}, {"side_effects": "false"}):
                    with self.subTest(extra=extra):
                        resolve_ids.return_value = available.return_value = {key: route | extra}
                        by_name.return_value = {"lookup": route | extra}
                        response = await client.post("/agent/v1/tools/resolve", json={"ids": [key]})
                        self.assertEqual(response.status_code, 503)
                        self.assertEqual(response.json()["code"], "CHECK_UNAVAILABLE")
                        result = await client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                                                   json=rpc)
                        self.assertEqual(result.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
                execute.assert_not_called()
