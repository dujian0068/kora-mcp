"""Adapter input and output schema contracts."""

import os
import unittest
from decimal import Decimal
from typing import Literal
from unittest.mock import AsyncMock, Mock, patch

from mcp import types

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.core.config import MAX_TOOL_BYTES, json_equal, validate_config
from kora_mcp.core.errors import GatewayError, ToolError
from kora_mcp.local import registry as local_registry
from tests.support import legacy


class ContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calc = local.discover()["tools"]["calculator"]

    def test_json_contract_equality_distinguishes_boolean_and_numeric_values(self):
        self.assertTrue(json_equal({"a": [Decimal("1.0")], "b": True}, {"b": True, "a": [1]}))
        self.assertFalse(json_equal([1, 2], [2, 1]))
        for left, right in ((True, 1), (False, 0), (Decimal("0.0"), False), (True, Decimal("1.0"))):
            self.assertFalse(json_equal({"x": [{"enum": [left]}]}, {"x": [{"enum": [right]}]}))
        with patch.dict(local_registry._handlers):
            @local.tool(handler="test.flag", name="flag", group="test", description="标记", side_effects=False)
            def flag(mode: Literal[1], active: bool = False) -> str:
                return local.json_result({"active": active})

            for name, field, value in (("mode", "const", True), ("active", "default", 0)):
                config = local.discover()["tools"]["flag"]
                config["input_schema"]["properties"][name][field] = value
                with self.assertRaises(GatewayError):
                    validate_config("tools", "flag", config)
                self.assertFalse(adapters.available(config))

    async def test_plugin_must_encode_exact_decimals_before_returning(self):
        with patch.dict(local_registry._handlers):
            @local.tool(handler="test.result", name="result", group="test", description="小数", side_effects=False)
            def result() -> str:
                return local.json_result({"amounts": [(Decimal("0.29"), Decimal("0.1"))]})

            route = local.discover()["tools"]["result"]
            value = numbers.loads(await adapters.execute(route, {}))
            self.assertEqual(value["amounts"][0], ["0.29", "0.1"])
            for amount in (0.25, 0.1, 0.0, float("inf"), float("nan"), Decimal("Infinity"), Decimal("NaN")):
                with self.subTest(value=amount), self.assertRaises(ToolError) as caught:
                    local.json_result({"amounts": [(Decimal("0.29"), amount)]})
                self.assertEqual(caught.exception.code, "OUTPUT_INVALID")

    def test_local_preview_rejects_incompatible_schema(self):
        config = self.calc | {"input_schema": {
            "type": "object", "required": ["amount"], "properties": {"amount": {"type": "number"}},
            "additionalProperties": False,
        }}
        with self.assertRaises(GatewayError):
            validate_config("tools", "calculator", config)
        self.assertFalse(adapters.available(config))

    def test_allow_documentation_variants_not_missing_constraints(self):
        schema = self.calc["input_schema"]
        del schema["title"]
        for child in schema["properties"].values():
            del child["title"]
            child["description"] = "管理页面中文帮助"
        validate_config("tools", "calc", self.calc)
        self.assertTrue(adapters.available(self.calc))
        del schema["properties"]["expression"]["maxLength"]
        with self.assertRaises(GatewayError):
            validate_config("tools", "calc", self.calc)

    def test_property_named_title_is_not_a_documentation_annotation(self):
        with patch.dict(local_registry._handlers):
            @local.tool(handler="test.title", name="named", group="test", description="标题", side_effects=False)
            def named(title: str = "") -> str:
                return local.json_result({"title": title})
            config = local.discover()["tools"]["named"]
            config["input_schema"]["properties"].pop("title")
            with self.assertRaises(GatewayError):
                validate_config("tools", "named", config)

    def test_definition_limit_measures_utf8(self):
        self.calc["input_schema"]["description"] = "字" * (MAX_TOOL_BYTES // 3)
        with self.assertRaises(GatewayError) as caught:
            validate_config("tools", "calculator", self.calc)
        self.assertIn("64 KiB", caught.exception.message)

    async def test_declared_output_and_document_local_refs(self):
        schema = {"type": "object", "required": ["value"], "properties": {"value": {"$ref": "#/$defs/value"}},
                  "$defs": {"value": {"type": "string"}}}
        route = self.calc | {"output_schema": schema}
        validate_config("tools", "calculator", route)
        text = await adapters.execute(route, {"expression": "2+2", "precision": 2})
        self.assertEqual(numbers.loads(text)["value"], "4.00")
        schema["$defs"]["value"]["type"] = "number"
        with self.assertRaises(ToolError) as caught:
            await adapters.execute(route, {"expression": "2+2", "precision": 2})
        self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
        self.assertNotIn("4.00", caught.exception.message)
        schema["properties"]["value"] = {"$ref": "https://schemas.invalid/value"}
        with self.assertRaises(GatewayError):
            validate_config("tools", "calculator", route)
        with self.assertRaises(ToolError) as caught:
            await adapters.execute(route, {"expression": "2"})
        self.assertEqual(caught.exception.code, "OUTPUT_INVALID")

    async def test_dangling_refs_rejected_before_a_legacy_handler_can_run(self):
        with patch.object(local, "invoke", new_callable=AsyncMock) as handler:
            for ref in ("#/$defs/missing", "#absent", "#/title", "#/examples/0"):
                schema = {"type": "object", "properties": {"value": {"$ref": ref}},
                          "title": "result", "examples": [{"value": "1"}]}
                route = self.calc | {"output_schema": schema}
                with self.subTest(ref=ref), self.assertRaises(GatewayError):
                    validate_config("tools", "calculator", route)
                self.assertFalse(adapters.available(route))
                with self.assertRaises(ToolError) as caught:
                    await adapters.execute(route, {"expression": "1"})
                self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            handler.assert_not_called()

    async def test_remote_input_refs_validated_without_contacting_upstream(self):
        route = dict(self.calc, kind="mcp", source_key="remote", target={"remote_name": "view"},
                     input_schema={"type": "object", "properties": {"value": {"$ref": "#missing"}}})
        with self.assertRaises(GatewayError):
            validate_config("tools", "view", route)
        route["source"] = {"kind": "mcp", "endpoint_ref": "env:REMOTE_URL", "secret_ref": "env:LEGACY_TOKEN"}
        with patch.dict(os.environ, **legacy.binding("remote", "REMOTE_URL"),
                        REMOTE_URL="https://service.invalid/mcp"), patch("kora_mcp.adapters.mcp.legacy._session") as session:
            self.assertFalse(adapters.available(route))
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(route, {})
            self.assertEqual(caught.exception.code, "TOOL_UNAVAILABLE")
            session.assert_not_called()
            self.assertTrue(adapters.available(route | {"input_schema": None}))

    async def test_recursive_refs_and_anchors_resolve_locally_and_examples_are_literal(self):
        schema = {
            "type": "object", "$id": "https://schemas.invalid/result", "$dynamicAnchor": "root",
            "examples": [{"$ref": "example data"}],
            "properties": {"value": {"$ref": "#value"}, "child": {"$dynamicRef": "#root"},
                           "escaped": {"$ref": "#/$defs/a~1b"}},
            "$defs": {"a/b": {"type": "integer"}, "s": {"type": "string", "$anchor": "value"}},
        }
        route = self.calc | {"output_schema": schema}
        validate_config("tools", "calculator", route)
        self.assertTrue(adapters.available(route))
        result = {"value": "1", "child": {"value": "2", "escaped": 2}}
        with patch.object(local, "invoke", return_value=numbers.dumps(result)) as invoke:
            self.assertEqual(numbers.loads(await adapters.execute(route, {})), result)
            result["child"]["value"] = 2
            invoke.return_value = numbers.dumps(result)
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(route, {})
            self.assertEqual(caught.exception.code, "OUTPUT_INVALID")

    async def test_nonstring_keys_are_rejected_before_json_can_coerce_them(self):
        for value in ({2026: 2}, {"nested": [{4: "a", "4": "b"}]}, {"nested": ({None: "v"},)},
                      {"bytes": b"abc"}, {"number": Decimal("NaN")}, {"number": Decimal("Infinity")}):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                numbers.dumps(value)
            with patch.object(local, "invoke", new_callable=AsyncMock, return_value=value):
                with self.assertRaises(ToolError) as caught:
                    await adapters.execute(self.calc, {"expression": "2"})
                self.assertEqual(caught.exception.code, "OUTPUT_INVALID")

    async def test_mcp_output_is_checked_without_a_second_discovery(self):
        source = {"kind": "mcp", "endpoint_ref": "env:REMOTE_URL", "secret_ref": "env:LEGACY_TOKEN"}
        route = {"kind": "mcp", "source_key": "remote", "source": source, "target": {"remote_name": "lookup"},
                 "output_schema": {"type": "object", "required": ["status"]}}
        with patch.dict(os.environ, **legacy.binding("remote", "REMOTE_URL"),
                        REMOTE_URL="https://service.invalid/mcp"), patch("kora_mcp.adapters.mcp.legacy._session") as session:
            result = types.CallToolResult(content=[], structuredContent={"other": "value"})
            send = AsyncMock(return_value=result)
            client = Mock()
            client.reply.result.return_value = result
            session.return_value.__aenter__.return_value = (Mock(send_request=send), client)
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(route, {})
            self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            send.assert_awaited_once()
