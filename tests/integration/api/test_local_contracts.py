"""Independent wire and registration checks for F04, F05, F08 and F11."""

import json
import unittest
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal
from unittest.mock import patch
from uuid import UUID

import httpx
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field

from kora_mcp import local
from kora_mcp.core import numbers
from kora_mcp.local import registry
from kora_mcp_server.app import create_app
from tests.support.gateway import RPC, mock_registry, offline_environment, running

BIG = 9007199254740993


class Currency(str, Enum):
    EUR = "EUR"
    USD = "USD"


class LocalWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment())
        self.enterContext(patch.dict(registry._handlers))
        self.calls = []
        self.app = create_app("127.0.0.1", "agent")
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765")
        )

    def install(self, fn, *, writes=False):
        local.tool(
            name="quote", handler="fixture.quote", description="test", group="fixture", side_effects=writes
        )(fn)
        self.config = local.discover()["tools"]["quote"] | {"enabled": True}
        mock_registry(self.app.state.store, {"quote": self.config})

    async def post(self, method, params):
        raw = numbers.dumps({"jsonrpc": "2.0", "id": 17, "method": method, "params": params})
        response = await self.client.post(
            "/mcp",
            content=raw.encode(),
            headers={
                **RPC,
                "Content-Type": "application/json",
                "X-MCP-Tool-Names": "quote",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return numbers.loads(response.content)

    async def invoke(self, arguments):
        return await self.post("tools/call", {"name": "quote", "arguments": arguments})

    async def assert_accepted(self, arguments):
        result = (await self.invoke(arguments))["result"]
        payload = numbers.loads(result["content"][0]["text"])
        self.assertFalse(result["isError"], payload)
        self.assertEqual(payload, result["structuredContent"])
        return payload

    def test_non_string_return_declarations_are_rejected_at_registration(self):
        for annotation in (dict, list[str], int, Decimal, str | None, object):
            def example() -> annotation:
                raise AssertionError("registration should not run the tool")

            with self.subTest(annotation=annotation), self.assertRaisesRegex(ValueError, "str"):
                self.install(example)
            self.assertFalse(local.has_handler("fixture.quote"))

    @running
    async def test_read_with_no_return_fields_reports_success_and_failure(self):
        def example() -> str:
            return raw

        self.install(example)
        tool, = (await self.post("tools/list", {}))["result"]["tools"]
        self.assertNotIn("outputSchema", tool)
        raw = "{}"
        self.assertEqual(await self.assert_accepted({}), {})
        invalid = (await self.invoke({"unexpected": True}))["result"]
        self.assertTrue(invalid["isError"])
        self.assertEqual(numbers.loads(invalid["content"][0]["text"])["code"], "INVALID_ARGUMENT")
        raw = ""
        empty = (await self.invoke({}))["result"]
        self.assertTrue(empty["isError"])
        self.assertEqual(numbers.loads(empty["content"][0]["text"])["code"], "OUTPUT_INVALID")

    @running
    async def test_optional_return_field_may_be_absent_but_a_required_one_must_be_present(self):
        def example() -> str:
            return raw

        self.install(example)
        self.config["output_schema"] = {"type": "object", "properties": {"note": {"type": "string"}}}
        raw = "{}"
        self.assertEqual(await self.assert_accepted({}), {})
        self.config["output_schema"]["required"] = ["note"]
        missing = (await self.invoke({}))["result"]
        self.assertTrue(missing["isError"])
        self.assertEqual(numbers.loads(missing["content"][0]["text"])["code"], "OUTPUT_INVALID")
        raw = '{"note":""}'
        self.assertEqual(await self.assert_accepted({}), {"note": ""})

    @running
    async def test_plugin_json_text_is_preserved_verbatim_even_with_output_schema(self):
        raw = ' \n{ "amount": "9007199254740993.00000000000000000100", "tiny": "1e-400", "note": "\\u4e2d" }\t'

        async def example() -> str:
            return raw

        self.install(example)
        self.config["output_schema"] = {
            "type": "object",
            "required": ["amount"],
            "properties": {"amount": {"type": "string", "const": "9007199254740993.00000000000000000100"}},
        }
        result = (await self.invoke({}))["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["content"], [{"type": "text", "text": raw}])
        self.assertEqual(result["structuredContent"], numbers.loads(raw))
        self.assertEqual(result["structuredContent"]["note"], "中")

    @running
    async def test_non_object_json_is_one_text_block_without_structured_content(self):
        def example() -> str:
            return raw

        self.install(example)
        for raw in ('["示例","0.1200",2]', '"hello"', 'false', 'null', '"1.2300e+08"', '108'):
            with self.subTest(raw=raw):
                result = (await self.invoke({}))["result"]
                self.assertFalse(result["isError"])
                self.assertEqual(result["content"], [{"type": "text", "text": raw}])
                self.assertNotIn("structuredContent", result)

    @running
    async def test_invalid_plugin_output_is_rejected_without_conversion_or_raw_data(self):
        def example() -> str:
            return raw

        self.install(example)
        for raw in ({"value": "private"}, [1], True, 1, Decimal("1.25"), 0.25, None, b"{}",
                    "", "private", '{"secret":"private"},"unexpected":true', '{"x":1,"x":2}',
                    '{"n":NaN}', '{"n":Infinity}', r'{"x":"\ud800"}', r'{"\udfff":1}', '"\ud800"'):
            with self.subTest(raw=repr(raw)):
                result = (await self.invoke({}))["result"]
                self.assertTrue(result["isError"])
                self.assertNotIn("structuredContent", result)
                text = result["content"][0]["text"]
                self.assertEqual(numbers.loads(text)["code"], "OUTPUT_INVALID")
                self.assertNotIn("private", text)

    def test_static_default_rejects_float_annotation(self):
        def example(value: float = BIG) -> str:
            self.calls.append(value)

        with self.assertRaisesRegex(ValueError, "Decimal"):
            self.install(example)
        self.assertFalse(local.has_handler("fixture.quote"))

    def test_nested_default_rejects_float_annotation(self):
        def example(prices: dict[str, float] = {"base": BIG}) -> str:
            self.calls.append(prices)

        with self.assertRaisesRegex(ValueError, "Decimal"):
            self.install(example)
        self.assertFalse(local.has_handler("fixture.quote"))

    def test_explicit_float_annotation_rejected_without_default(self):
        def example(value: float) -> str:
            self.calls.append(value)

        with self.assertRaisesRegex(ValueError, "Decimal"):
            self.install(example)
        self.assertFalse(local.has_handler("fixture.quote"))

    @running
    async def test_result_uses_strings_for_decimals_and_native_types_for_counts(self):
        def example(amount: Decimal, order_id: str) -> str:
            self.calls.append((amount, order_id))
            return local.json_result({
                "order_id": order_id,
                "lines": [{"amount": amount, "quantity": 2, "valid": True, "discount": None}],
                "other": (Decimal("42"), Decimal("-0.000"), Decimal("1e-400")),
            })

        self.install(example)
        digits = "123456789.12345678900"
        expected = {
            "order_id": "00012",
            "lines": [{"amount": digits, "quantity": 2, "valid": True, "discount": None}],
            "other": ["42", "-0.000", "1E-400"],
        }
        self.config["output_schema"] = {"type": "object", "properties": {
            "lines": {"type": "array", "items": {
                "type": "object", "properties": {"amount": {"type": "string"}, "quantity": {"type": "integer"}},
            }},
        }}
        for raw in (digits, Decimal(digits)):
            result = (await self.invoke({"amount": raw, "order_id": "00012"}))["result"]
            self.assertFalse(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"]), expected)
            self.assertEqual(result["structuredContent"], expected)
            self.assertIsInstance(self.calls[-1][0], Decimal)
            self.assertEqual(str(self.calls[-1][0]), digits)

    @running
    async def test_manual_json_cannot_bypass_decimal_strings(self):
        def example() -> str:
            return text

        self.install(example)
        for text in ('{"amount":123456789.123456789}', '{"nested":[0.25]}', '1e-400', '[0.0]', '{"a":1e3}'):
            with self.subTest(text=text):
                result = (await self.invoke({}))["result"]
                self.assertTrue(result["isError"])
                self.assertNotIn("structuredContent", result)
                self.assertEqual(json.loads(result["content"][0]["text"])["code"], "OUTPUT_INVALID")

    @running
    async def test_dataclass_fields_cannot_deliver_a_float_to_the_handler(self):
        @dataclass
        class Count:
            units: Annotated[int, AfterValidator(float)]

        def example(rows: list[Count]) -> str:
            self.calls.append(rows[0].units)
            return "{}"

        self.install(example)
        result = (await self.invoke({"rows": [{"units": BIG}]}))["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.calls, [])

    @running
    async def test_dataclass_post_init_cannot_hide_a_binary_float(self):
        @dataclass
        class Count:
            units: int
            derived: int = field(init=False)

            def __post_init__(self):
                self.derived = float(self.units)

        def example(row: Count) -> str:
            self.calls.append(row)
            return "{}"

        self.install(example)
        result = (await self.invoke({"row": {"units": BIG}}))["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.calls, [])

    @running
    async def test_dataclass_alias_decimal_and_collection_integrity(self):
        @dataclass
        class Line:
            amount: Annotated[Decimal, Field(alias="price")]
            quantities: dict[int, int]
            groups: set[int]

        def example(line: Line) -> str:
            self.calls.append(line)
            return local.json_result({"amount": line.amount})

        self.install(example)
        for raw in ("123456789.123456789", Decimal("123456789.123456789")):
            line = {"price": raw, "quantities": {"1": 2}, "groups": [1, 2]}
            for bad in ({"quantities": {"1": 2, "01": 3}}, {"groups": [1, 2, 2]}, {"quantities": {"1": "2"}}):
                result = (await self.invoke({"line": line | bad}))["result"]
                self.assertTrue(result["isError"], bad)
            self.assertEqual(await self.assert_accepted({"line": line}), {"amount": str(raw)})
        self.assertEqual(self.calls, [Line(Decimal("123456789.123456789"), {1: 2}, {1, 2})] * 2)

    @running
    async def test_decimal_text_cannot_be_changed_by_a_nested_validator(self):
        class Quote(BaseModel):
            price: Annotated[Decimal, BeforeValidator(float)]
            rate: Annotated[Decimal, AfterValidator(lambda v: v.quantize(Decimal("0.01")))]

        def example(row: Quote) -> str:
            self.calls.append(row)
            return local.json_result({"amount": row.price})

        self.install(example)
        for price, rate in (("123456789.123456789", "1.00"), (Decimal("123456789.123456789"), "1.00"),
                            ("1e-400", "1.00"), ("0.25", "1.234")):
            result = (await self.invoke({"row": {"price": price, "rate": rate}}))["result"]
            self.assertTrue(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.calls, [])

    @running
    async def test_nested_validated_factory_cannot_change_a_generated_number(self):
        generated = []

        def make_price():
            generated.append(True)
            return Decimal("0.025")

        class Order(BaseModel):
            amount: Annotated[Decimal, AfterValidator(lambda v: v.quantize(Decimal("0.01")))] = Field(
                default_factory=make_price, validate_default=True,
            )
            code: Literal[1] = Field(default_factory=lambda: True, validate_default=True)

        def example(order: Order) -> str:
            self.calls.append(order)
            return local.json_result({"amount": order.amount})

        self.install(example)
        for supplied in ({"code": 1}, {"amount": "0.02"}):
            result = (await self.invoke({"order": supplied}))["result"]
            self.assertTrue(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.calls, [])
        self.assertEqual(await self.assert_accepted({"order": {"amount": "0.02", "code": 1}}), {"amount": "0.02"})
        self.assertEqual(generated, [True])

    @running
    async def test_decimal_default_unchanged(self):
        value = Decimal("9007199254740993.000000000000000001")

        def example(amount: Decimal = value) -> str:
            self.calls.append(amount)
            return local.json_result({"value": amount})

        self.install(example)
        self.assertEqual((await self.assert_accepted({}))["value"], str(value))
        self.assertEqual(self.calls, [value])

    @running
    async def test_decimal_and_enum_do_not_interfere(self):
        def example(amount: Decimal, currency: Currency) -> str:
            return local.json_result({"amount": amount, "currency": currency.value})

        self.install(example)
        for amount in [1, Decimal("1.0"), Decimal("1234567890.123456789")]:
            args = {"amount": amount, "currency": "USD"}
            self.assertEqual(await self.assert_accepted(args), dict(args, amount=str(args["amount"])))

    @running
    async def test_decimal_and_date_union_do_not_interfere(self):
        def example(amount: Decimal, ref: date | UUID) -> str:
            return local.json_result({"amount": amount, "ref": str(ref)})

        self.install(example)
        for ref in ("2026-12-13", "acf22e95-6b9b-4ef4-ad72-262d1ff08711"):
            for amount in (1, Decimal("1.0"), Decimal("1.25"), Decimal("1e-400")):
                args = {"amount": amount, "ref": ref}
                self.assertEqual(await self.assert_accepted(args), dict(args, amount=str(args["amount"])))
        rejected = await self.invoke({"amount": Decimal("1.25"), "ref": "not-a-date"})
        self.assertTrue(rejected["result"]["isError"])

    @running
    async def test_decimal_with_regular_date_preserves_exact_amount(self):
        def example(amount: Decimal, ref: date) -> str:
            return local.json_result({"amount": amount, "ref": str(ref)})

        self.install(example)
        args = {"amount": Decimal("1e-400"), "ref": "2026-12-13"}
        self.assertEqual(await self.assert_accepted(args), dict(args, amount=str(args["amount"])))

    @running
    async def test_deployed_effect_cannot_become_read_only(self):
        def example() -> str:
            self.calls.append("called")
            return local.json_result({"ok": True})

        self.install(example, writes=True)
        self.config["side_effects"] = False  # previously registered before a code change
        tools = (await self.post("tools/list", {}))["result"]["tools"]
        self.assertEqual(tools, [])
        reply = await self.invoke({})
        self.assertEqual(reply["error"]["data"]["code"], "TOOL_UNAVAILABLE")
        self.assertEqual(self.calls, [])

    @running
    async def test_bad_name_is_not_logged_with_malformed_arguments(self):
        mock_registry(self.app.state.store, {})
        with self.assertLogs("kora_mcp", level="INFO") as logs:
            reply = await self.post("tools/call", {"name": "wrong PRIVATE", "arguments": ["HIDDEN"]})
        self.app.state.store.resolve.assert_not_awaited()
        self.assertEqual(reply["error"]["code"], -32602)
        log = "".join(logs.output)
        self.assertIn("tool=invalid ", log)
        self.assertNotIn("PRIVATE", log)
        self.assertNotIn("HIDDEN", log)

    @running
    async def test_malformed_arguments_keep_valid_name_and_request_id_in_log(self):
        mock_registry(self.app.state.store, {})
        with self.assertLogs("kora_mcp", level="INFO") as logs:
            reply = await self.invoke([])
        self.app.state.store.resolve.assert_not_awaited()
        self.assertEqual(reply["error"]["code"], -32602)
        hits = [line for line in logs.output if reply["error"]["data"]["request_id"] in line]
        self.assertEqual(len(hits), 1)
        self.assertIn("failure=INVALID_PARAMS", hits[0])
        self.assertIn("tool=quote ", hits[0])
