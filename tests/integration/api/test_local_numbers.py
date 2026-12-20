"""F08 / T01. Invoke trusted test handlers with raw wire numbers."""

import json
import unittest
from decimal import Decimal
from typing import Annotated, Literal
from unittest.mock import patch

import httpx
from pydantic import BaseModel, Field, RootModel

from kora_mcp import local
from kora_mcp.local import registry
from kora_mcp_server.app import create_app
from tests.support.gateway import RPC, mock_registry, offline_environment, running


class LocalContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment())
        self.enterContext(patch.dict(registry._handlers))
        self.executed = []

        def register(name):
            return local.tool(handler="review." + name, name=name, group="review",
                              description="测试数值契约", side_effects=False)

        @register("price_map")
        def price_map(prices: dict[int, Decimal]) -> str:
            self.executed.append(prices[1])
            return local.json_result({"amount": prices[1]})

        @register("price_list")
        def price_list(prices: RootModel[list[Decimal]]) -> str:
            self.executed.append(prices.root[0])
            return local.json_result({"amount": prices.root[0]})

        @register("price_currency")
        def price_currency(
            price: Annotated[Decimal, Field(multiple_of=Decimal("0.01"))], currency: Literal["USD", "EUR"]
        ) -> str:
            self.executed.append(price)
            return local.json_result({"amount": price, "currency": currency})

        class Lines(BaseModel):
            amounts: RootModel[dict[int, list[Decimal]]] = Field(alias="amountMap")

        @register("exact_prices")
        def exact_prices(lines: Lines, price: Annotated[Decimal, Field(multiple_of=Decimal("0.01"))],
                         currency: Literal["USD", "EUR"]) -> str:
            values = lines.amounts.root[1]
            self.executed.append((price, *values))
            return local.json_result({"amount": price, "values": values, "currency": currency})

        self.app = create_app("127.0.0.1", "agent")
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765"))
        self.definitions = local.discover()["tools"]

    async def call(self, name, arguments_json):
        mock_registry(self.app.state.store, {name: self.definitions[name]})
        text = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":'
                + json.dumps(name) + ',"arguments":' + arguments_json + '}}')
        response = await self.client.post("/mcp", content=text.encode(),
                headers={**RPC, "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 200, response.text)
        result = json.loads(response.content)["result"]
        body = json.loads(result["content"][0]["text"])
        if not result["isError"]:
            self.assertEqual(result["structuredContent"], body)
        return result["isError"], body

    @running
    async def test_exact_map_value_is_accepted(self):
        failed, value = await self.call("price_map", '{"prices":{"1":0.25}}')
        self.assertEqual((failed, value, self.executed), (False, {"amount": "0.25"}, [Decimal("0.25")]))

    @running
    async def test_non_string_key_conversion_must_not_lose_precision(self):
        for token in ("1234567890.123456789", "9007199254740993", "1e23"):
            failed, value = await self.call("price_map", '{"prices":{"1":' + token + '}}')
            self.assertEqual((failed, value), (False, {"amount": str(Decimal(token))}))
            self.assertIs(type(self.executed[-1]), Decimal)
            self.assertEqual(self.executed[-1], Decimal(token))

    @running
    async def test_root_model_must_not_turn_tiny_value_into_zero(self):
        failed, value = await self.call("price_list", '{"prices":[1e-400]}')
        tiny = Decimal("1e-400")
        self.assertEqual((failed, value, self.executed), (False, {"amount": "1E-400"}, [tiny]))
        self.assertIs(type(self.executed[0]), Decimal)

    @running
    async def test_conflicting_and_noncanonical_object_keys_never_reach_handler(self):
        for prices in ('{"1":0.25,"01":0.5}', '{"01":0.25}'):
            failed, value = await self.call("price_map", '{"prices":' + prices + '}')
            self.assertEqual((failed, value.get("code"), self.executed), (True, "INVALID_ARGUMENT", []))

    @running
    async def test_native_decimal_parameters_keep_all_digits_through_alias_root_and_integer_keys(self):
        raw = ('{"lines":{"amountMap":{"1":[1e-400,1234567890.123456789,1234567890.1234567,0.0000]}},'
               '"price":123456789012345678901234567890.29,"currency":"USD"}')
        failed, body = await self.call("exact_prices", raw)
        expected = json.loads(raw, parse_float=Decimal)
        values, price = expected["lines"]["amountMap"]["1"], expected["price"]
        self.assertFalse(failed, body)
        self.assertEqual(body, {"amount": str(price), "values": [str(v) for v in values], "currency": "USD"})
        self.assertEqual(self.executed, [(price, *values)])
        self.assertTrue(all(type(number) is Decimal for number in self.executed[0]))
        self.assertEqual(self.executed[0][-1].as_tuple().exponent, -4)

    @running
    async def test_neighboring_nonmultiple_is_rejected_before_native_decimal_handler(self):
        raw = ('{"lines":{"amountMap":{"1":[0]}},'
               '"price":0.290000000000000000000000000000001,"currency":"USD"}')
        failed, value = await self.call("exact_prices", raw)
        self.assertEqual((failed, value.get("code"), self.executed), (True, "INVALID_ARGUMENT", []))

    @running
    async def test_literal_on_another_field_preserves_exact_multiple(self):
        failed, value = await self.call("price_currency", '{"price":0.29,"currency":"USD"}')
        self.assertFalse(failed, value)
        self.assertEqual(value, {"amount": "0.29", "currency": "USD"})

    @running
    async def test_timezone_rejects_submicrosecond_input(self):
        failed, value = await self.call("convert_timezone", json.dumps({
            "datetime": "2026-12-13T00:00:00.0000009Z",
            "from_timezone": "UTC", "to_timezone": "Asia/Shanghai",
        }))
        self.assertTrue(failed)
        self.assertEqual(value["code"], "INVALID_ARGUMENT")

    @running
    async def test_timezone_accepts_exact_microseconds(self):
        failed, value = await self.call("convert_timezone", json.dumps({
            "datetime": "2026-12-13T00:00:00.123456Z",
            "from_timezone": "UTC", "to_timezone": "Asia/Shanghai",
        }))
        self.assertEqual((failed, value["datetime"]), (False, "2026-12-13T08:00:00.123456+08:00"))
