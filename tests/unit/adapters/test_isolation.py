"""Bounded deployment checks and output processing."""

import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from kora_mcp import adapters, local
from kora_mcp.adapters import dispatch, output
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError


class DeploymentCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Simulate two independently configured handlers and keep calculator on the fast path.
        checked_handlers = {"documents.parse", "time.get_current_time"}
        self.enterContext(patch.object(local, "needs_check", checked_handlers.__contains__))

    async def test_stalled_document_checks_do_not_hide_unrelated_tools_across_batches(self):
        tools = local.discover()["tools"]
        documents = {"parse_document": tools["parse_document"]}
        other = {name: tools[name] for name in ("get_current_time", "calculator")}
        entered, release = threading.Event(), threading.Event()
        calls = []

        def check(handler):
            if handler == "documents.parse":
                calls.append(handler)
                if len(calls) == 2:
                    entered.set()
                release.wait(3)
            return True

        with (
            patch.object(local, "configured", check),
            patch.object(dispatch, "_PREFLIGHT_SECONDS", 0.15),
        ):
            batches = [asyncio.create_task(adapters.available_routes(documents)) for _ in range(8)]
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                self.assertEqual(await adapters.available_routes(other), other)
                self.assertEqual(await asyncio.gather(*batches), [{}] * 8)
                # The callers timed out, but both filesystem operations are still running.
                self.assertEqual(await adapters.available_routes(other), other)
                with self.assertRaises(TimeoutError):
                    async with asyncio.timeout(0.05):
                        await dispatch._configured("documents.parse", preflight=False)
                self.assertEqual(len(calls), 2)
            finally:
                release.set()
                await asyncio.gather(*batches, return_exceptions=True)
            self.assertEqual(await adapters.available_routes(documents), documents)
            self.assertEqual(len(calls), 3)

    async def test_handler_capacity_cancellation_and_fresh_configuration(self):
        self.enterContext(patch.object(dispatch, "_HANDLER_WORKERS", 1))
        self.enterContext(patch.object(dispatch, "_HANDLER_CAPACITY", 2))
        entered, release = threading.Event(), threading.Event()
        checks = []

        def check(handler):
            if handler != "documents.parse":
                return True
            checks.append(handler)
            if len(checks) == 1:
                entered.set()
                release.wait(3)
                return False
            return True

        def check_document():
            return dispatch._configured("documents.parse", preflight=False)

        with patch.object(local, "configured", check):
            first = asyncio.create_task(check_document())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                waiting = asyncio.create_task(check_document())
                await asyncio.sleep(0)
                self.assertFalse(waiting.done())
                with self.assertRaises(ToolError) as busy:
                    await asyncio.wait_for(check_document(), 1)
                self.assertEqual(busy.exception.code, "TOOL_UNAVAILABLE")
                self.assertFalse(await dispatch._configured("documents.parse", preflight=True))
                self.assertTrue(await dispatch._configured("time.get_current_time", preflight=True))
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                fresh = asyncio.create_task(check_document())
                await asyncio.sleep(0)
                self.assertFalse(fresh.done())
            finally:
                release.set()
            self.assertFalse(await first)
            self.assertTrue(await fresh)
            self.assertEqual(len(checks), 2)
            self.assertNotIn("documents.parse", dispatch._tickets)

    async def test_expired_checks_bound_the_queue_and_skip_stale_work(self):
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        slots = threading.BoundedSemaphore(2)
        self.enterContext(patch.object(dispatch, "_checks", pool))
        self.enterContext(patch.object(dispatch, "_check_slots", slots))
        self.enterContext(patch.object(dispatch, "_PREFLIGHT_SECONDS", 0.05))
        entered, release = threading.Event(), threading.Event()
        calls = []

        def slow(handler):
            calls.append(handler)
            entered.set()
            release.wait(3)
            return True

        with patch.object(local, "configured", slow):
            running = asyncio.create_task(dispatch._configured("documents.parse", preflight=False))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running
                self.assertFalse(await dispatch._configured("time.get_current_time", preflight=True))
                self.assertFalse(slots.acquire(blocking=False))
                with self.assertRaises(ToolError) as busy:
                    await dispatch._configured("time.get_current_time", preflight=False)
                self.assertEqual(busy.exception.code, "TOOL_UNAVAILABLE")
                self.assertTrue(await dispatch._configured("math.calculate", preflight=True))
            finally:
                release.set()
            await asyncio.wrap_future(pool.submit(lambda: None))
            self.assertEqual(calls, ["documents.parse"])
            self.assertTrue(await dispatch._configured("time.get_current_time", preflight=True))
            self.assertEqual(calls, ["documents.parse", "time.get_current_time"])


class OutputIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_output_validation_releases_capacity_only_when_really_done(self):
        slots = self.enterContext(patch.object(output, "_output_slots", threading.BoundedSemaphore(1)))
        started, release = threading.Event(), threading.Event()
        workers = []

        def check(instance):
            workers.append(threading.get_ident())
            started.set()
            release.wait(2)
            return True

        route = local.discover()["tools"]["calculator"] | {"output_schema": {"type": "object"}}
        with patch.object(output.schema, "validator") as build:
            build.return_value.is_valid.side_effect = check
            job = asyncio.create_task(adapters.execute(route, {"expression": "1"}))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                self.assertNotEqual(workers, [threading.get_ident()])
                self.assertFalse(job.done())
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(job, timeout=0.01)
                with self.assertRaises(ToolError) as busy:
                    await adapters.process_output(str, "next")
                self.assertEqual(busy.exception.code, "TOOL_UNAVAILABLE")
                text = await local.invoke("math.calculate", {"expression": "3"})
                self.assertEqual(numbers.loads(text)["value"], "3.000000")
            finally:
                release.set()
            self.assertTrue(await asyncio.to_thread(slots.acquire, True, 1))
            slots.release()
        self.assertEqual(await adapters.process_output(str, 1), "1")

    async def test_output_construction_failure_is_sanitized(self):
        def encode():
            raise ValueError("private test marker")

        with self.assertRaises(ToolError) as caught:
            await adapters.process_output(encode)
        self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
        self.assertNotIn("private test marker", str(caught.exception))
