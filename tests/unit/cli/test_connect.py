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
    def test_header_bundle_cli_accepts_hidden_input_or_one_json_object(self):
        payload = {"secret": "private-token", "extra_headers": {"X-Edge-Token": "private-edge", "X-User": "user-02"}}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(connect._with_headers("bearer", True), payload)
        with patch("builtins.input", side_effect=["X-Edge-Token", "X-User", ""]), \
                patch("getpass.getpass", side_effect=["private-token", "private-edge", "user-02"]) as read:
            self.assertEqual(connect._with_headers("bearer", False), payload)
        self.assertEqual(read.call_count, 3)
        for raw in ('{"secret":"private-token"}', "private-token", '{"secret":"a","extra_headers":{"X":"a","X":"b"}}',
                    json.dumps({**payload, "extra_headers": {"Host": "private-host"}}),
                    json.dumps({**payload, "extra_headers": {"x-k": "private", "X-K": "duplicate"}})):
            with patch("sys.stdin", io.StringIO(raw)), self.assertRaises(GatewayError) as error:
                connect._with_headers("bearer", True)
            self.assertNotIn("private", str(error.exception))

    def test_custom_secret_accepts_only_the_credential(self):
        with patch("sys.stdin", io.StringIO("credential+/=\n")):
            self.assertEqual(connect._secret(True), "credential+/=")
        for value in ("https://data.example.test/mcp?token=credential", "credential with spaces",
                      json.dumps({"mcpServers": {"feed": {"url": "credential"}}}, separators=(",", ":")),
                      "a" * 4097):
            with self.subTest(value=value), patch("sys.stdin", io.StringIO(value)), self.assertRaises(GatewayError) as error:
                connect._secret(True)
            self.assertNotIn("credential", str(error.exception))

    def test_removed_preset_is_not_a_cli_target(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main(["connect", "tushare"])
        self.assertEqual(error.exception.code, 2)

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
            self.assertEqual(main(["connect", "futu"]), 1)
        self.assertIn("UNAUTHORIZED", output.getvalue())
        for url in ("http://api.example.test/admin/v1", "http://127.0.0.1:8765/?a=b", "https://bad@x.test"):
            with offline_environment(MCP_ADMIN_URL=url, MCP_ADMIN_TOKEN="credential"), self.assertRaises(GatewayError):
                connect._admin()

    def test_subcommands_reach_privileged_client_without_database_password(self):
        for args in (["connect", "futu"], ["connect", "custom", "--auth", "oauth2"],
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
