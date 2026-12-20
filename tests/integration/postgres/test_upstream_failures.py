"""Failures at distinct stages of the authenticated MCP exchange."""

import asyncio
import socket
import ssl
from threading import BoundedSemaphore
from unittest.mock import patch

import httpx

from kora_mcp.adapters import output
from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.security import UpstreamTransport, addresses
from kora_mcp.core import numbers
from kora_mcp_server import workers
from kora_mcp_store.upstreams import jobs
from kora_mcp_store.upstreams.storage import one, transaction
from tests.support.gateway import running
from tests.support.upstreams import JOBS, SECRET, UpstreamCase, path, remote


class UpstreamFailures(UpstreamCase):
    @running
    async def test_newer_denial_invalidates_running_observations_but_not_queued_discovery(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        published = (await self.items(server))[0]
        for kind, code in (("discover", 401), ("probe", 403)):
            with self.subTest(kind=kind):
                # Pause after the last response and before the worker commits it.
                await self.enqueue(server, kind)
                job = await jobs.claim(self.store)
                self.pages[None] = {"tools": [remote("replacement")]}
                await workers._run(self.store, job)
                self.responses["initialize"] = httpx.Response(code)
                self.assertTrue((await self.call(tool))["result"]["isError"])
                self.requests.clear()
                self.assertFalse(await jobs.finish(self.store, job, None, 10))
                cancelled = await self.api("GET", JOBS + "/" + str(job["id"]))
                self.assertEqual(cancelled["status"], "cancelled")
                async with transaction(self.store) as db:
                    self.assertIsNone(await one(db, "SELECT 1 FROM mcp_scan_stage WHERE job_id=%s", (job["id"],)))
                state = await self.api("GET", path(server))
                self.assertTrue(state["auth_blocked"])
                self.assertEqual(state["health"], "auth_failed" if code == 401 else "forbidden")
                self.assertEqual((await self.items(server))[0]["item_etag"], published["item_etag"])
                self.assertFalse((await self.resolve(tool))[0]["valid"])
                self.assertFalse(self.requests)
                self.responses.clear()
                self.pages[None] = {"tools": [remote()]}
                await self.scan(server, kind="probe")
                self.assertFalse((await self.resolve(tool))[0]["valid"])
                await self.scan(server)
                self.assertTrue((await self.resolve(tool))[0]["valid"])

        queued = await self.enqueue(server, "discover")
        self.responses["initialize"] = httpx.Response(401)
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.responses.clear()
        self.assertEqual((await self.finish())["id"], queued["id"])
        self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_busy_output_after_dispatch_returns_tool_error_without_retry(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        self.requests.clear()
        slot = BoundedSemaphore(1)

        async def exhaust_output_pool(method):
            if method == "tools/call":
                self.assertTrue(slot.acquire(False))

        self.before = exhaust_output_pool
        with patch.object(output, "_output_slots", slot):
            response = await self.call(tool)
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 1)
        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        problem = numbers.loads(response["result"]["content"][0]["text"])
        self.assertEqual(problem["code"], "TOOL_UNAVAILABLE")
        row, = (await self.api("GET", "/admin/v1/tool-failures"))["items"]
        self.assertEqual((row["stage"], row["cause"]), ("output", "OUTPUT_BUSY"))
        self.assertIn("核对", problem["message"])
        self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_failed_initialized_notification_stops_calls_and_discovery(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        for status in (404, 500):
            with self.subTest(status=status):
                self.requests.clear()
                self.responses["notifications/initialized"] = httpx.Response(status, text=SECRET)
                self.assertTrue((await self.call(tool))["result"]["isError"])
                row = (await self.api("GET", "/admin/v1/tool-failures"))["items"][0]
                self.assertEqual((row["stage"], row["upstream_http"]), ("initialized", status))
                self.assertFalse(row["dispatched"])
                job = await self.scan(server, "failed")
                self.assertEqual(job["error_code"], "PROTOCOL_ERROR")
                self.assertEqual([rpc["method"] for _, rpc in self.requests],
                                 ["initialize", "notifications/initialized"] * 2)
                state = await self.api("GET", path(server))
                self.assertFalse(state["auth_blocked"])
                self.assertTrue(state["catalog_ready"])
                self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_initialized_notification_preserves_network_errors_and_stops_dispatch(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        for failure, code in ((httpx.ConnectError, "UNREACHABLE"), (httpx.ReadTimeout, "TIMEOUT"),
                              (ssl.SSLError, "TLS_FAILED")):
            with self.subTest(code=code):
                async def offline(method):
                    if method == "notifications/initialized":
                        raise failure(SECRET)

                self.before = offline
                self.requests.clear()
                job = await self.scan(server, "failed", "probe")
                self.assertEqual(job["error_code"], code)
                state = await self.api("GET", path(server))
                self.assertEqual((state["health"], state["last_error_code"]), ("unreachable", code))
                self.assertTrue(state["catalog_ready"])
                self.assertFalse(state["auth_blocked"])
                result = (await self.call(tool))["result"]
                self.assertTrue(result["isError"])
                row = (await self.api("GET", "/admin/v1/tool-failures"))["items"][0]
                self.assertEqual((row["stage"], row["cause"]),
                                 ("initialized", "READ_TIMEOUT" if code == "TIMEOUT" else code))
                self.assertIsNone(row["upstream_http"])
                self.assertEqual(numbers.loads(result["content"][0]["text"])["code"],
                                 "TIMEOUT" if code == "TIMEOUT" else "UPSTREAM_ERROR")
                self.assertEqual([rpc["method"] for _, rpc in self.requests],
                                 ["initialize", "notifications/initialized"] * 2)

    @running
    async def test_call_denial_gives_safe_permission_hint_only_for_the_rejected_tool(self):
        self.pages[None] = {"tools": [remote("a"), remote("b")]}
        server = await self.create()
        await self.activate(server)
        a, b = await self.items(server)
        first = await self.active_tool(server, "a", item=a)
        second = await self.active_tool(server, "b", item=b)
        for status in (401, 403, 500):
            with self.subTest(status=status):
                self.requests.clear()
                self.responses["tools/call"] = httpx.Response(status, text=SECRET + server["endpoint"])
                result = (await self.call(first))["result"]
                self.assertTrue(result["isError"])
                error = numbers.loads(result["content"][0]["text"])
                self.assertEqual(error["code"], "UPSTREAM_ERROR")
                self.assertEqual("权限" in error["message"], status in (401, 403))
                self.assertNotIn(server["endpoint"], str(result))
                self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 1)
                self.assertFalse((await self.api("GET", path(server)))["auth_blocked"])
                self.responses.clear()
                self.assertFalse((await self.call(second))["result"]["isError"])

    @running
    async def test_dns_failures_keep_the_last_catalog_and_do_not_report_policy_rejection(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        self.requests.clear()
        # Exercise the real policy and transport with a local resolver stub.
        with (patch.object(security, "addresses", addresses),
              patch.object(security, "UpstreamTransport", UpstreamTransport)):
            for failure, code in ((socket.gaierror(socket.EAI_AGAIN, SECRET), "UNREACHABLE"),
                                  (TimeoutError(SECRET), "TIMEOUT")):
                with (self.subTest(code=code),
                      patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=failure)):
                    job = await self.scan(server, "failed")
                    self.assertEqual(job["error_code"], code)
                    state = await self.api("GET", path(server))
                    self.assertEqual(state["health"], "unreachable")
                    self.assertTrue((await self.resolve(tool))[0]["valid"])
        self.assertFalse(self.requests)
