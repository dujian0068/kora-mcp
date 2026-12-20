"""Local credential handling and the OAuth loopback callback."""

import asyncio
import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch
from urllib.parse import urlencode

import httpx

from kora_mcp.core.errors import GatewayError
from kora_mcp_cli import connect
from kora_mcp_cli.main import main
from kora_mcp_cli.oauth_callback import authorize, callback_params
from tests.support.gateway import offline_environment


class ConnectTests(unittest.TestCase):
    def test_paste_tushare_token_url_or_official_json(self):
        url = "https://api.tushare.pro/mcp/?token=credential%2B%2F%3D"
        raw = json.dumps({"mcpServers": {"tushareMcp": {"url": url}}}, indent=2)
        for value in ("credential+/=", url, raw):
            self.assertEqual(connect.tushare_token(value), "credential+/=")
        with patch("sys.stdin", io.StringIO(raw)):
            self.assertEqual(connect._secret(True, True), "credential+/=")

    def test_pasted_config_never_selects_another_destination_or_exposes_token(self):
        base = "https://api.tushare.pro/mcp/?token=credential"
        for text in (base.replace("tushare.pro", "tushare.pro.example.org"), base.replace("https", "http"), base + "#",
                     base + "&token=again", base + "&extra=1", base + "%2", base.replace("token=", "key="),
                     '{"mcpServers":{"a":{"url":"credential"}}}',
                     '{"mcpServers":{"a":{},"a":{}}}', '{"mcpServers":{"a":{"command":"credential"}}}',
                     '{"mcpServers":{"a":{},"b":{}}}', "credential with spaces"):
            with self.subTest(text=text), self.assertRaises(GatewayError) as error:
                connect.tushare_token(text)
            self.assertNotIn("credential", str(error.exception))

    def test_loopback_validation_and_callback_replay_parameters(self):
        uri = "/oauth/callback?code=abc&state=login"
        self.assertEqual(callback_params(uri, "login"), {"code": "abc", "state": "login"})
        self.assertIsNone(callback_params("/oauth/callback?error=denied&state=login", "login"))
        for target in (uri + "&code=other", uri + "&state=login", uri.replace("login", "other"),
                       uri.replace("callback", "foo"), uri + "#bad", "/oauth/callback?state=login"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                callback_params(target, "login")

    def test_admin_transport_requires_operator_token_and_local_or_tls_url(self):
        with offline_environment(), redirect_stderr(io.StringIO()) as output:
            self.assertEqual(main(["connect", "tushare"]), 1)
        self.assertIn("UNAUTHORIZED", output.getvalue())
        for url in ("http://api.example.test/admin/v1", "http://127.0.0.1:8765/?a=b", "https://bad@x.test"):
            with offline_environment(MCP_ADMIN_URL=url, MCP_ADMIN_TOKEN="credential"), self.assertRaises(GatewayError):
                connect._admin()

    def test_subcommands_reach_privileged_client_without_database_password(self):
        for args in (["connect", "futu"], ["connect", "tushare", "--auth", "oauth2"],
                     ["upstream", "list"], ["connect", "custom", "--auth", "bearer"]):
            with offline_environment(), patch.object(connect, "connect", return_value={}) as run, patch("sys.stdout"):
                self.assertEqual(main(args), 0)
                self.assertEqual(run.await_args.args[0].command, args[0])


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_browser_roundtrip_only_dispatches_the_matching_state(self):
        urls = []
        status = []

        async def start(method, path, data):
            self.assertEqual((method, path), ("POST", "mcp-oauth/start"))
            urls.append(data["redirect_uri"])
            params = urlencode({"state": "test-state", "redirect_uri": data["redirect_uri"]})
            return {"flow_id": "id", "authorization_url": "https://login.example.org/authorize?" + params}

        def visit(url):
            with httpx.Client(trust_env=False, timeout=2) as browser:
                for state in ("wrong", "test-state"):
                    response = browser.get(urls[0], params={"state": state, "code": "private-code"})
                    status.append(response.status_code)
                    self.assertNotIn("private-code", response.text)
                    self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            return True

        with patch("webbrowser.open", side_effect=visit), redirect_stderr(io.StringIO()) as output:
            data = await asyncio.wait_for(authorize(start, "https://server.test/mcp", ["read"],
                                                    "https://login.example.org"), 5)
        self.assertEqual(status, [400, 200])
        self.assertEqual(data, {"code": "private-code", "flow_id": "id", "state": "test-state"})
        self.assertNotIn("private-code", output.getvalue())
        self.assertNotIn("test-state", output.getvalue())

    async def test_foreign_authorization_endpoint_is_not_opened(self):
        async def start(*args):
            return {"authorization_url": "https://login.example.org.evil.test/?state=abc"}
        with patch("webbrowser.open") as browser, self.assertRaises(GatewayError):
            await authorize(start, "https://server.test/mcp", ["read"], "https://login.example.org")
        browser.assert_not_called()
