"""Decimal is the only fractional type supported by trusted handlers."""

import unittest
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal, TypedDict
from unittest.mock import patch
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, RootModel

from kora_mcp import adapters, local
from kora_mcp.core import numbers, schema
from kora_mcp.core.config import json_equal, validate_config
from kora_mcp.core.errors import GatewayError, ToolError
from kora_mcp.local import registry


class DecimalContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(registry._handlers))
        self.register = local.tool(
            handler="amounts.test", name="amounts", group="prices", description="金额", side_effects=False
        )

    def test_rejects_all_float_declarations_before_installing_a_handler(self):
        class Rate(BaseModel):
            amounts: list[float]

        class Invoice(TypedDict):
            price: float

        class InvalidRate(Enum):
            RATE = 0.25

        class Settings(BaseModel):
            amounts: Any = {"key": [(0.25,)]}

        for annotation in (
            float,
            float | None,
            int | float | Decimal,
            dict[float, str],
            RootModel[list[float]],
            tuple[dict[str, list[Rate]], ...],
            Invoice,
            Literal[0.25],
            InvalidRate,
            Settings,
            Annotated[Decimal, Field(default_factory=float)],
            Annotated[Decimal, Field(ge=0.25)],
            Annotated[Decimal, Field(multiple_of=0.01)],
        ):

            def example(amount: annotation):
                raise AssertionError

            with self.subTest(kind=annotation), self.assertRaisesRegex(ValueError, "Decimal"):
                self.register(example)
            self.assertFalse(local.has_handler("amounts.test"))

    def test_return_types_and_untyped_static_defaults_reject_float(self):
        def scalar() -> float:
            return 0.25

        def nested() -> dict[str, tuple[int, float]]:
            return {"a": (1, 0.25)}

        def untyped(value: Any = {"prices": [0.25]}):
            return value

        def bad_decimal(value: Decimal = 0.25):
            return value

        for fn in (scalar, nested):
            with self.subTest(name=fn.__name__), self.assertRaisesRegex(ValueError, "str"):
                self.register(fn)
            self.assertFalse(local.has_handler("amounts.test"))

        for fn in (untyped, bad_decimal):
            with self.subTest(name=fn.__name__), self.assertRaisesRegex(ValueError, "Decimal"):
                self.register(fn)
            self.assertFalse(local.has_handler("amounts.test"))

    def test_default_transform_cannot_change_digits(self):
        def bump(amount):
            return amount + 1

        def sample(amount: Annotated[Decimal, AfterValidator(bump)] = Decimal("0.25")):
            return amount

        with self.assertRaisesRegex(ValueError, "amount"):
            self.register(sample)

    async def test_static_default_is_compared_again_at_invocation(self):
        changed = False
        calls = []

        def validate(value):
            return value + 1 if changed else value

        @self.register
        def sample(amount: Annotated[Decimal, AfterValidator(validate)] = Decimal("0.25")) -> str:
            calls.append(amount)
            return local.json_result({"value": amount})

        changed = True
        with self.assertRaises(ToolError) as caught:
            await local.invoke("amounts.test", {})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertFalse(calls)

    async def test_float_from_validators_dynamic_defaults_or_direct_arguments_never_reaches_handler(self):
        calls, generated = [], []

        def factory():
            generated.append(True)
            return {"amount": [0.25]}

        class Detail(BaseModel):
            amount: Any = Field(default_factory=factory)

        @self.register
        def sample(
            detail: Detail, other: Annotated[Any, AfterValidator(lambda v: 0.25 if v == "invalid" else v)]
        ) -> str:
            calls.append((detail, other))
            return local.json_result({"ok": True})

        for detail, other in [({}, None), ({"amount": 1}, "invalid"), ({"amount": [0.25]}, 1)]:
            with self.subTest(detail=detail, other=other), self.assertRaises(ToolError) as caught:
                await local.invoke("amounts.test", {"detail": detail, "other": other})
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(calls, [])
        self.assertEqual(generated, [True])

    async def test_nested_validated_factory_cannot_hide_floats_or_change_the_original_class(self):
        generated, received = [], []
        amount = 0.25

        def factory(data):
            generated.append(data["name"])
            return amount

        class Options(BaseModel):
            name: str
            price: Decimal = Field(default_factory=factory, validate_default=True)

        @self.register
        def sample(values: list[Options]) -> str:
            received.append(values[0].price)
            return local.json_result({"amount": values[0].price})

        self.assertEqual(generated, [])
        for extra in ({}, {"marker": Decimal("0.25")}):
            with self.assertRaises(ToolError) as caught:
                await local.invoke("amounts.test", {"values": [{"name": "bad", **extra}]})
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(received, [])
        self.assertEqual(generated, ["bad", "bad"])
        self.assertIs(Options.model_fields["price"].default_factory, factory)
        self.assertEqual(Options(name="independent").price, Decimal("0.25"))
        amount = Decimal("9007199254740993.000000000000000001")
        result = numbers.loads(await local.invoke("amounts.test", {"values": [{"name": "ok"}]}))
        self.assertEqual(result, {"amount": str(amount)})
        self.assertEqual(received, [amount])
        self.assertEqual(generated, ["bad", "bad", "independent", "ok"])

    async def test_exact_static_defaults_match_an_explicit_wire_value(self):
        price = Decimal("9007199254740993.000000000000000001")
        calls = []

        @self.register
        def sample(items: dict[str, list[Decimal]] = {"base": [price]}) -> str:
            calls.append(items["base"][0])
            return local.json_result(items)

        for args in ({}, {"items": {"base": [price]}}):
            result = numbers.loads(await local.invoke("amounts.test", args))
            self.assertEqual(result, {"base": [str(price)]})
        self.assertEqual(calls, [price, price])
        self.assertTrue(all(type(v) is Decimal for v in calls))

    async def test_decimal_preserves_optional_enum_and_validates_nested_scalar_union_once(self):
        class Currency(str, Enum):
            USD = "USD"

        seen = []

        def record(ref):
            seen.append(ref)
            return ref

        class Details(BaseModel):
            currency: Currency | None
            ref: Annotated[date | UUID, AfterValidator(record)]

        @self.register
        def sample(amount: Decimal, items: list[Details]) -> str:
            return local.json_result({"amount": amount, "currency": items[0].currency, "ref": str(items[0].ref)})

        for ref in (date(2026, 12, 13), UUID(int=1)):
            for currency in (None, "USD"):
                seen.clear()
                amount = Decimal("1e-400")
                item = {"currency": currency, "ref": str(ref)}
                result = numbers.loads(await local.invoke("amounts.test", {"amount": amount, "items": [item]}))
                self.assertEqual(result, {"amount": str(amount), **item})
                self.assertEqual(seen, [ref])
        with self.assertRaises(ToolError) as caught:
            await local.invoke(
                "amounts.test", {"amount": Decimal("1.2"), "items": [dict(item, currency="bad")]}
            )
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    async def test_unannotated_async_result_cannot_return_binary_values(self):
        @self.register
        async def sample():
            return {"amounts": [(0.25,)]}

        with self.assertRaises(ToolError) as caught:
            await local.invoke("amounts.test", {})
        self.assertEqual(caught.exception.code, "OUTPUT_INVALID")

    def test_config_and_json_paths_never_convert_binary_numbers(self):
        for value in [0.0, 0.25, 0.1, float("inf"), float("nan")]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    numbers.dumps({"a": [(value,)]})
                with self.assertRaises(ValueError):
                    numbers.decimal_number(value)
                with self.assertRaises(ValueError):
                    schema.validator({"type": "number", "maximum": value})
                self.assertFalse(json_equal(value, value))
                self.assertFalse(schema.validator({"type": "number"}).is_valid(value))
                declaration = local.discover()["tools"]["calculator"]
                declaration["input_schema"]["examples"] = [{"n": value}]
                with self.assertRaises(GatewayError) as caught:
                    validate_config("tools", "calculator", declaration)
                self.assertEqual(caught.exception.code, "INVALID_CONFIG")
                self.assertFalse(adapters.available(declaration))
        with self.assertRaises(ValueError):
            numbers.loads("0.25", parse_decimal=float)
        exact = numbers.loads("[1,1.0,1e-400,9007199254740993.000000000000000001]")
        self.assertEqual([type(v) for v in exact], [int, Decimal, Decimal, Decimal])
        self.assertEqual(numbers.loads(numbers.dumps(exact)), exact)
