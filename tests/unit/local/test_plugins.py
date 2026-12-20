"""Local plugin loading, validation and cancellation."""

import asyncio
import datetime
import os
import sys
import tempfile
import threading
import unittest
from decimal import Decimal, localcontext
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Any, Literal
from unittest.mock import patch

from pydantic import AliasChoices, BaseModel, BeforeValidator, Field

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.core.config import validate_config
from kora_mcp.core.errors import GatewayError, ToolError
from kora_mcp.local import execution
from kora_mcp.local import registry as local_registry


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(local_registry._handlers))
        self.enterContext(patch.object(local_registry, "_plugins", {}))

    async def test_native_decimal_metadata_and_defaults_keep_precision(self):
        lower = Decimal("1234567890.123456789000000000001")
        default = Decimal("123456789012345678901234567890.29")
        calls = []

        with localcontext() as context:
            context.prec = 4

            @local.tool(handler="test.decimals", name="prices", group="test", description="价格", side_effects=False)
            def prices(amount: Annotated[Decimal, Field(ge=lower)],
                       price: Annotated[Decimal, Field(multiple_of=Decimal("0.01"))] = default) -> str:
                calls.append((amount, price))
                return local.json_result({"value": price})

            config = local.discover()["tools"]["prices"]
            fields = config["input_schema"]["properties"]
            self.assertEqual(fields["amount"]["anyOf"][0]["minimum"], lower)
            self.assertEqual(fields["price"]["anyOf"][0]["multipleOf"], Decimal("0.01"))
            validate_config("tools", "prices", config)
            text = await local.invoke("test.decimals", {"amount": lower})
            self.assertEqual(numbers.loads(text), {"value": str(default)})
            with self.assertRaises(ToolError):
                await local.invoke("test.decimals", {"amount": Decimal("1234567890.123456789")})
            self.assertEqual(calls, [(lower, default)])
            self.assertEqual(context.prec, 4)

    async def test_wire_types_are_checked_before_alias_or_set_conversion(self):
        calls = []

        class Level(IntEnum):
            ONE = 1

        class Options(BaseModel):
            level: Level = Field(alias="levelId")
            flags: set[Literal[False]]

        @local.tool(handler="test.status", name="status", group="test", description="状态", side_effects=False)
        def status(code: Annotated[Literal[1], Field(alias="statusCode")], options: Options) -> str:
            calls.append((code, options.level, options.flags))
            return local.json_result({"ok": True})

        route = local.discover()["tools"]["status"]
        validate_config("tools", "status", route)
        options = {"levelId": 1, "flags": [False]}
        valid = {"statusCode": 1, "options": options}
        for change in ({"statusCode": True}, {"options": options | {"levelId": True}},
                       {"options": options | {"flags": [0]}}, {"options": options | {"flags": [False, 0]}}):
            with self.subTest(change=change), self.assertRaises(ToolError) as caught:
                await adapters.execute(route, valid | change)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(calls, [])
        self.assertEqual(numbers.loads(await adapters.execute(route, valid)), {"ok": True})
        self.assertEqual(calls, [(1, Level.ONE, {False})])

    async def test_decimal_union_preserves_both_number_types(self):
        calls = []

        @local.tool(handler="test.units", name="units", group="test", description="数量", side_effects=False)
        def units(amounts: list[int | Decimal]) -> str:
            calls.append(amounts)
            return local.json_result({"amounts": amounts})

        values = [3, Decimal("1e-400"), Decimal("1234567890.123456789"), Decimal("1.00")]
        result = numbers.loads(await local.invoke("test.units", {"amounts": values}))
        self.assertEqual(result, {"amounts": [3, "1E-400", "1234567890.123456789", "1.00"]})
        self.assertEqual([type(value) for value in calls[0]], [int, Decimal, Decimal, Decimal])

    async def test_dynamic_fields_keep_decimal_before_validation_and_in_handler(self):
        seen = []

        def inspect_payload(value):
            seen.append(value["items"][0])
            return value

        @local.tool(handler="test.data", name="data", group="test", description="详情", side_effects=False)
        def data(date: datetime.date, coords: tuple[int, int],
                 payload: Annotated[dict[str, Any], BeforeValidator(inspect_payload)]) -> str:
            seen.append(payload["items"][0])
            return local.json_result({"day": date.day, "x": coords[0], "payload": payload})

        for value in (Decimal("0.1"), Decimal("1e-400"), Decimal("1234567890.123456789")):
            seen.clear()
            payload = {"items": [value, str(value)]}
            args = {"date": "2026-12-13", "coords": [4, 5], "payload": payload}
            result = numbers.loads(await local.invoke("test.data", args))
            self.assertEqual(result, {"day": 13, "x": 4, "payload": {"items": [str(value), str(value)]}})
            self.assertEqual(seen, [value, value])
            self.assertTrue(all(type(v) is Decimal for v in seen))

    async def test_declarations_reject_invalid_defaults_and_missing_or_duplicate_fields(self):
        register = local.tool(handler="test.page", name="page", group="test", description="分页", side_effects=False)

        def too_small(limit: Annotated[int, Field(ge=1)] = 0):
            pass

        def wrong_type(limit: Literal[1] = True):
            pass

        def wrong_python_type(limit: int = 1.0):
            pass

        def hidden(_limit: int):
            pass

        def duplicate(start: Annotated[int, Field(alias="limit")], limit: int):
            pass

        for fn in (too_small, wrong_type, wrong_python_type, hidden, duplicate):
            with self.subTest(fn=fn.__name__), self.assertRaisesRegex((ValueError, TypeError), "limit"):
                register(fn)
            self.assertFalse(local.has_handler("test.page"))

        @register
        def page(limit: Annotated[int, Field(ge=1, alias="pageSize")] = 2) -> str:
            return local.json_result({"limit": limit})

        route = local.discover()["tools"]["page"]
        self.assertEqual(route["input_schema"]["properties"]["pageSize"]["default"], 2)
        self.assertEqual(numbers.loads(await adapters.execute(route, {})), {"limit": 2})
        self.assertEqual(numbers.loads(await adapters.execute(route, {"pageSize": 5})), {"limit": 5})

    async def test_mixed_literal_and_boolean_sets_cannot_silently_merge_elements(self):
        calls = []

        @local.tool(handler="test.mixed", name="mixed", group="test", description="集合", side_effects=False)
        def mixed(flags: set[bool | Literal[1]]) -> str:
            calls.append(flags)
            return local.json_result({"ok": True})

        with self.assertRaises(ToolError) as caught:
            await local.invoke("test.mixed", {"flags": [True, 1]})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(calls, [])
        await local.invoke("test.mixed", {"flags": [False, 1]})
        self.assertEqual(calls, [{False, 1}])

    async def test_unions_in_sets_preserve_json_types_at_every_depth(self):
        calls = []

        @local.tool(handler="test.deep", name="deep", group="test", description="嵌套集合", side_effects=False)
        def deep(flags: set[bool | int], pairs: set[tuple[Literal[1] | bool, Literal[True] | int]],
                 matrix: frozenset[frozenset[bool | int]]) -> str:
            calls.append((flags, pairs, matrix))
            return local.json_result({"ok": True})

        valid = {"flags": [1, False], "pairs": [[False, 2], [1, True]], "matrix": [[2, 1], [True, 3]]}
        for change in ({"flags": [True, 1]}, {"flags": [0, False]}, {"pairs": [[True, 1]]}, {"pairs": [[True, 2]]},
                       {"matrix": [[True, 1]]}):
            with self.subTest(change=change), self.assertRaises(ToolError) as caught:
                await local.invoke("test.deep", valid | change)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(calls, [])
        self.assertEqual(numbers.loads(await local.invoke("test.deep", valid)), {"ok": True})
        self.assertEqual(len(calls), 1)

    async def test_nested_model_static_defaults_are_checked_at_registration(self):
        register = local.tool(handler="test.opts", name="opts", group="test", description="默认值", side_effects=False)

        class Bad(BaseModel):
            limit: int = Field(default=0, ge=1)

        class BadLiteral(BaseModel):
            limit: Literal[1] = True

        def invalid(opts: Bad):
            pass

        def invalid_list(opts: list[Bad]):
            pass

        def invalid_literal(opts: dict[str, BadLiteral]):
            pass

        for fn in (invalid, invalid_list, invalid_literal):
            with self.subTest(fn=fn.__name__), self.assertRaisesRegex(ValueError, "limit"):
                register(fn)
            self.assertFalse(local.has_handler("test.opts"))

        class Valid(BaseModel):
            limit: int = Field(default=4, ge=1)
            child: "Valid | None" = None

        @register
        def valid(opts: Valid) -> str:
            return local.json_result({"limit": opts.child.limit})

        self.assertEqual(numbers.loads(await local.invoke("test.opts", {"opts": {"child": {}}})), {"limit": 4})

    async def test_nested_factories_run_once_and_invalid_results_never_reach_the_handler(self):
        generated, calls = [], []

        def factory():
            generated.append(1)
            return len(generated) - 1

        class Options(BaseModel):
            limit: int = Field(default_factory=factory, ge=1)

        @local.tool(handler="test.factory", name="factory", group="test", description="工厂", side_effects=False)
        def handler(opts: list[Options]) -> str:
            calls.append(opts[0].limit)
            return local.json_result({"ok": True})

        self.assertEqual(generated, [])
        with self.assertRaises(ToolError) as caught:
            await local.invoke("test.factory", {"opts": [{}]})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(calls, [])
        self.assertEqual(len(generated), 1)
        await local.invoke("test.factory", {"opts": [{}]})
        self.assertEqual(calls, [1])
        self.assertEqual(len(generated), 2)

    async def test_factory_literal_values_cannot_change_boolean_to_number(self):
        calls = []

        class Options(BaseModel):
            code: Literal[1] = Field(default_factory=lambda: True)

        @local.tool(handler="test.codes", name="codes", group="test", description="常量", side_effects=False)
        def handler(opts: Options, code: Annotated[Literal[1], Field(default_factory=lambda: True)]) -> str:
            calls.append((opts.code, code))
            return local.json_result({"ok": True})

        for raw in ({"opts": {"code": 1}}, {"opts": {}, "code": 1}):
            with self.assertRaises(ToolError) as caught:
                await local.invoke("test.codes", raw)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(calls, [])
        await local.invoke("test.codes", {"opts": {"code": 1}, "code": 1})
        self.assertEqual(calls, [(1, 1)])

    async def test_all_validation_aliases_must_be_unambiguous(self):
        register = local.tool(handler="test.names", name="names", group="test", description="别名", side_effects=False)
        alternate = Field(validation_alias=AliasChoices("buyer", "seller"))

        class Nested(BaseModel):
            buyer: Annotated[str, alternate] = "guest"
            seller: str

        def direct(seller: str, buyer: Annotated[str, alternate] = "guest"):
            pass

        def nested(orders: list[Nested]):
            pass

        for fn in (direct, nested):
            with self.subTest(fn=fn.__name__), self.assertRaisesRegex(ValueError, "buyer"):
                register(fn)
            self.assertFalse(local.has_handler("test.names"))

        @register
        def safe(
            seller: str, buyer: Annotated[str, Field(validation_alias=AliasChoices("buyer", "client"))] = "guest"
        ) -> str:
            return local.json_result({"buyer": buyer, "seller": seller})

        value = await local.invoke("test.names", {"seller": "Joe"})
        self.assertEqual(numbers.loads(value), {"buyer": "guest", "seller": "Joe"})
        self.assertEqual(numbers.loads(await local.invoke("test.names", {"seller": "Joe", "client": "Amy"})),
                         {"buyer": "Amy", "seller": "Joe"})

    async def test_boolean_and_numeric_literals_cannot_be_coerced_into_each_other(self):
        invocations = []

        @local.tool(handler="test.literals", name="literals", group="test", description="类型", side_effects=False)
        def literals(number: Literal[1], flags: list[Literal[False]]) -> str:
            invocations.append((number, flags))
            return local.json_result({"ok": True})

        args = {"number": 1, "flags": [False]}
        for change in ({"number": True}, {"flags": [0]}):
            with self.assertRaises(ToolError) as caught:
                await local.invoke("test.literals", args | change)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(invocations, [])
        await local.invoke("test.literals", args)
        self.assertEqual(invocations, [(1, [False])])

    async def test_strict_json_dates_and_tuples_reach_the_typed_plugin(self):
        @local.tool(handler="test.day", name="day", group="test", description="日期", side_effects=False)
        def day(date: datetime.date, coords: tuple[int, int]) -> str:
            return local.json_result({"day": date.day, "sum": sum(coords)})

        tool = local.discover()["tools"]["day"]
        self.assertEqual(tool["input_schema"]["properties"]["date"]["format"], "date")
        validate_config("tools", "day", tool)
        args = {"date": "2026-12-13", "coords": [1, 2]}
        self.assertEqual(numbers.loads(await adapters.execute(tool, args)), {"day": 13, "sum": 3})
        for change in ({"date": "2026-02-30"}, {"coords": [1, "2"]}, {"coords": [1, True]}):
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(tool, args | change)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    async def test_loading_is_explicit_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(sys, "path", [directory, *sys.path]):
            name = "demo_installed_tool"
            self.addCleanup(sys.modules.pop, name, None)
            Path(directory, f"{name}.py").write_text(
                "from kora_mcp.local import tool\n"
                "from kora_mcp.core.numbers import dumps\n"
                "@tool(handler='test.add', name='add', group='math', description='加一', side_effects=False)\n"
                "def add(x: int) -> str: return dumps({'value': x+1})\n", encoding="utf-8")
            with patch.dict(os.environ, MCP_TOOL_MODULES=""):
                local.load_modules()
                self.assertNotIn("add", local.discover()["tools"])
            with patch.dict(os.environ, MCP_TOOL_MODULES=name):
                local.load_modules()
                local.load_modules()
            self.assertEqual(numbers.loads(await local.invoke("test.add", {"x": 2})), {"value": 3})
            self.assertFalse(local.discover()["tools"]["add"]["enabled"])

    def test_reject_bad_module_without_registering_partial_handlers(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(sys, "path", [directory, *sys.path]):
            Path(directory, "demo_failing_tool.py").write_text(
                "from kora_mcp.local import tool\n"
                "from kora_mcp.core.numbers import dumps\n"
                "@tool(handler='test.bad', name='bad', group='math', description='失败', side_effects=False)\n"
                "def bad(x: int) -> str: return dumps({'value': x})\n"
                "raise ValueError('internal-marker')\n", encoding="utf-8")
            for name in ("demo_failing_tool", "./tool.py", "tool:func", "missing_test_module"):
                with patch.dict(os.environ, MCP_TOOL_MODULES=name), self.assertRaises(GatewayError) as caught:
                    local.load_modules()
                self.assertNotIn("internal-marker", caught.exception.message)
                self.assertFalse(local.has_handler("test.bad"))

    async def test_cancelled_sync_worker_retains_capacity_until_real_completion(self):
        slots = self.enterContext(patch.object(execution, "_slots", threading.BoundedSemaphore(1)))
        started, release = threading.Event(), threading.Event()

        @local.tool(handler="test.wait", name="wait_test", group="test", description="等待", side_effects=False)
        def blocking() -> str:
            started.set()
            release.wait(3)
            return local.json_result({})

        job = asyncio.create_task(local.invoke("test.wait", {}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(job, timeout=0.01)
            with self.assertRaises(ToolError) as caught:
                await local.invoke("math.calculate", {"expression": "1"})
            self.assertEqual(caught.exception.code, "TOOL_UNAVAILABLE")
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(slots.acquire, True, 1))
        slots.release()
        text = await local.invoke("math.calculate", {"expression": "1"})
        self.assertEqual(numbers.loads(text)["value"], "1.000000")

    async def test_blocking_async_plugin_does_not_stall_gateway(self):
        started, release = threading.Event(), threading.Event()
        workers = []

        @local.tool(handler="test.block", name="block_test", group="test", description="等待", side_effects=False)
        async def blocking() -> str:
            workers.append(threading.get_ident())
            started.set()
            release.wait(1)
            return local.json_result({})

        job = asyncio.create_task(local.invoke("test.block", {}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            self.assertNotEqual(workers[0], threading.get_ident())
            self.assertFalse(job.done())
            text = await local.invoke("math.calculate", {"expression": "2"})
            self.assertEqual(numbers.loads(text)["value"], "2.000000")
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(job, timeout=0.01)
        finally:
            release.set()

    async def test_timeout_during_plugin_validation_does_not_start_handler(self):
        slots = self.enterContext(patch.object(execution, "_slots", threading.BoundedSemaphore(1)))
        started, release, invoked = threading.Event(), threading.Event(), threading.Event()

        def validate(value):
            started.set()
            release.wait(2)
            return value

        @local.tool(handler="test.check", name="check_test", group="test", description="检查", side_effects=True)
        def handler(x: Annotated[int, BeforeValidator(validate)]) -> str:
            invoked.set()
            return local.json_result({"x": x})

        job = asyncio.create_task(local.invoke("test.check", {"x": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(job, timeout=0.01)
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(slots.acquire, True, 1))
        slots.release()
        self.assertFalse(invoked.is_set())

    async def test_plugin_cancelling_itself_does_not_cancel_the_gateway_call(self):
        @local.tool(handler="test.cancel", name="cancel_test", group="test", description="取消", side_effects=False)
        async def stop() -> str:
            raise asyncio.CancelledError

        with self.assertRaises(ToolError) as caught:
            await local.invoke("test.cancel", {})
        self.assertEqual(caught.exception.code, "EXECUTION_ERROR")

    async def test_cooperative_async_cancellation(self):
        started, finished = threading.Event(), threading.Event()

        @local.tool(handler="test.pause", name="pause_test", group="test", description="等待", side_effects=False)
        async def pause() -> str:
            started.set()
            try:
                await asyncio.sleep(3)
            finally:
                finished.set()

        job = asyncio.create_task(local.invoke("test.pause", {}))
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(job, timeout=0.01)
        self.assertTrue(await asyncio.to_thread(finished.wait, 1))
