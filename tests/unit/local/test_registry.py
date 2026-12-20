"""Discovery of built-in and installed local handlers."""

import os
import unittest
from unittest.mock import patch

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.local import registry as local_registry


class LocalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tools = local.discover()["tools"]

    def test_discover(self):
        route = self.tools["calculator"]
        self.assertEqual(route["target"], {"handler": "math.calculate"})
        self.assertEqual(route["input_schema"]["required"], ["expression"])
        self.assertEqual(route["input_schema"]["properties"]["precision"]["default"], 6)
        self.assertTrue(all(not tool["enabled"] for tool in self.tools.values()))
        optional = {"web_fetch", "parse_document"}
        with patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="", MCP_DOCUMENT_ROOT=""):
            self.assertEqual({key for key, tool in self.tools.items() if not adapters.available(tool)}, optional)
        with patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="example.org",
                        MCP_DOCUMENT_ROOT=os.path.dirname(os.path.abspath(__file__))):
            self.assertTrue(all(adapters.available(tool) for tool in self.tools.values()))
        self.assertFalse(adapters.available({**route, "target": {"handler": "os.getcwd"}}))

    def test_retired_search_handler_is_absent_and_web_reading_remains(self):
        self.assertNotIn("web_search", self.tools)
        self.assertIsNone(local_registry.get_handler("web.search"))
        self.assertEqual(self.tools["web_fetch"]["target"], {"handler": "web.fetch"})

    def test_builtin_fields_include_descriptions_and_match_the_deployment_example(self):
        from kora_mcp.core.config import read_config
        from tests.support import PROJECT_ROOT

        def check_fields(schema):
            for key, spec in schema["properties"].items():
                self.assertTrue(spec.get("description", "").strip(), key)
                if "items" in spec:
                    check_fields(spec["items"])

        deployed = read_config(PROJECT_ROOT / "examples/local.yaml")["tools"]
        for name, tool in deployed.items():
            with self.subTest(name=name):
                for field in ("input_schema", "output_schema"):
                    self.assertEqual(tool[field], self.tools[name][field])
                    check_fields(tool[field])

    def test_declared_result_schema_is_validated_and_copied_per_draft(self):
        def action() -> str:
            return "{}"

        with patch.dict(local_registry._handlers):
            def declare(schema):
                local.tool(name="action", handler="demo.action", group="test", description="动作",
                           side_effects=True, output_schema=schema)(action)

            for schema in ({"type": "array"}, {"type": "object", "properties": {"x": {"minimum": 0.1}}},
                           {"type": "object", "properties": {"x": {"$ref": "#/missing"}}}):
                with self.assertRaisesRegex(ValueError, "output_schema"):
                    declare(schema)
            declared = {"type": "object", "properties": {"id": {"type": "string", "description": "单号"}}}
            declare(declared)
            declared["properties"].clear()
            first = local.discover()["tools"]["action"]["output_schema"]
            self.assertEqual(first["properties"]["id"]["description"], "单号")
            first["properties"].clear()
            self.assertIn("id", local.discover()["tools"]["action"]["output_schema"]["properties"])

    async def test_builtin_tools_return_json_strings_directly(self):
        for tool in self.tools.values():
            entry = local_registry.get_handler(tool["target"]["handler"])
            self.assertIs(entry.function.__annotations__["return"], str)
        raw = await local.invoke("math.calculate", {"expression": "1/8", "precision": 5})
        self.assertIs(type(raw), str)
        self.assertEqual(numbers.loads(raw), {"value": "0.12500", "precision": 5})

    async def test_installed_async_function(self):
        with patch.dict(local_registry._handlers):
            @local.tool(handler="demo.increment", name="increment", group="test",
                        description="加一", side_effects=False)
            async def increment(number: int = 0) -> str:
                return numbers.dumps({"value": number + 1})

            route = local.discover()["tools"]["increment"]
            self.assertEqual(numbers.loads(await adapters.execute(route, {})), {"value": 1})
            with self.assertRaises(ValueError):
                local.tool(handler="demo.duplicate", name="increment", group="test",
                           description="同名", side_effects=False)(increment)
