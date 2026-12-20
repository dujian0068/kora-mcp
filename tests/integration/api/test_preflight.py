"""Plugin readiness checks must fail independently of their callers."""

import asyncio
import json
import threading
import unittest
from unittest.mock import patch

import httpx

from kora_mcp import local
from kora_mcp.adapters import dispatch
from kora_mcp.core import numbers
from kora_mcp.local import registry
from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.app import create_app
from tests.support.gateway import (
    CLIENT,
    RPC,
    SELECT,
    fixture_id,
    mock_registry,
    offline_environment,
    running,
    selected_ids,
)


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment())
        self.app = create_app("127.0.0.1", "agent")
        self.enterContext(patch.dict(registry._handlers))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1",
        ))

    def install(self, check):
        @local.tool(handler="test.check", name="check_tool", group="test", description="测试",
                    side_effects=False, configured=check)
        def tool() -> str:
            return numbers.dumps({"ok": True})

        tools = local.discover()["tools"]

        mock_registry(self.app.state.store, tools)

    @running
    async def test_plugin_cancellation_only_hides_its_own_routes(self):
        def cancelled():
            raise asyncio.CancelledError

        self.install(cancelled)
        names = ["check_tool", "calculator"]
        batch = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(names))
        self.assertEqual(batch.status_code, 200)
        unavailable, valid = batch.json()["items"]
        self.assertEqual(unavailable, {"id": fixture_id("check_tool"), "valid": False, "code": "TOOL_UNAVAILABLE"})
        self.assertTrue(valid["valid"])
        headers = {**RPC, SELECT: ",".join(names)}
        listed = await self.client.post("/mcp", headers=headers,
                                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([t["name"] for t in listed.json()["result"]["tools"]], ["calculator"])
        called = await self.client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "check_tool"},
        })
        self.assertEqual(called.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    @running
    async def test_check_capacity_is_a_tool_error_and_recovers(self):
        entered, release = threading.Event(), threading.Event()

        def slow():
            entered.set()
            return release.wait(3)

        self.install(slow)
        args = {"headers": {**RPC, SELECT: "check_tool"}, "json": {
            "jsonrpc": "2.0", "id": 42, "method": "tools/call", "params": {"name": "check_tool"},
        }}
        with patch.object(dispatch, "_HANDLER_CAPACITY", 1), patch.object(dispatch, "_PREFLIGHT_SECONDS", 3):
            first = asyncio.create_task(self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(["check_tool"])))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                busy = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(["check_tool", "calculator"]))
                self.assertEqual(busy.status_code, 503)
                with self.assertLogs("kora_mcp") as logs:
                    call = await self.client.post("/mcp", **args)
                self.assertEqual(call.status_code, 200)
                result = call.json()["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"])["code"], "TOOL_UNAVAILABLE")
                self.assertIn("outcome=error failure=TOOL_UNAVAILABLE", "\n".join(logs.output))
            finally:
                release.set()
                finished = await first
            self.assertTrue(finished.json()["all_valid"])
            recovered = await self.client.post("/mcp", **args)
            self.assertFalse(recovered.json()["result"]["isError"])

    @running
    async def test_cancelling_the_caller_still_cancels_its_preflight(self):
        started, release = threading.Event(), threading.Event()

        def slow():
            started.set()
            return release.wait(3)

        self.install(slow)
        request = asyncio.create_task(self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(["check_tool"])))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
        finally:
            release.set()
