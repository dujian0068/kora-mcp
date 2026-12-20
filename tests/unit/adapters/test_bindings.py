"""Deployment source binding checks."""

import json
import os
import unittest
from unittest.mock import patch

from kora_mcp import adapters
from kora_mcp.core.config import validate_config, validate_source_bindings
from kora_mcp.core.errors import GatewayError, ToolError


class BindingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.orders = {"kind": "http", "endpoint_ref": "env:ORDERS_URL", "secret_ref": "env:ORDERS_TOKEN"}
        self.shipping = {"kind": "mcp", "endpoint_ref": "env:SHIPPING_URL", "secret_ref": "env:SHIPPING_TOKEN"}
        self.route = {"kind": "http", "source_key": "orders", "source": self.orders,
                      "target": {"method": "GET", "path": "/orders"}}
        self.enterContext(patch.dict(os.environ, {
            "MCP_SOURCE_BINDINGS": json.dumps({"orders": self.orders, "shipping": self.shipping}),
            "MCP_SOURCE_REFS": "ORDERS_URL,ORDERS_TOKEN,SHIPPING_URL,SHIPPING_TOKEN",
            "ORDERS_URL": "https://orders.invalid", "ORDERS_TOKEN": "orders-value",
            "SHIPPING_URL": "https://shipping.invalid/mcp", "SHIPPING_TOKEN": "shipping-value",
        }))

    async def test_mismatched_binding_fails_on_write_discovery_and_execution(self):
        validate_config("sources", "orders", self.orders)
        self.assertTrue(adapters.available(self.route))
        self.assertFalse(adapters.available(self.route | {"source_key": "shipping"}))
        self.assertFalse(adapters.available(self.route | {"source_key": "missing"}))
        with patch("kora_mcp.adapters.outbound.client") as client:
            for mismatch in ({"secret_ref": "env:SHIPPING_TOKEN"}, {"secret_ref": None},
                             {"endpoint_ref": "env:SHIPPING_URL"}, {"kind": "mcp"}):
                source = self.orders | mismatch
                with self.subTest(mismatch=mismatch), self.assertRaises(GatewayError):
                    validate_config("sources", "orders", source)
                with self.assertRaises(ToolError) as caught:
                    await adapters.execute(self.route | {"source": source}, {})
                self.assertEqual(caught.exception.code, "TOOL_UNAVAILABLE")
            with self.assertRaises(ToolError):
                await adapters.discover_remote(self.shipping | {"source_key": "orders"})
            client.assert_not_called()

    def test_tls_and_late_environment_changes(self):
        for overrides in ({"ORDERS_URL": "http://orders.invalid"}, {"ORDERS_URL": ""},
                          {"ORDERS_TOKEN": ""}, {"ORDERS_TOKEN": "not a bearer token"}):
            with patch.dict(os.environ, overrides):
                with self.assertRaises(GatewayError):
                    validate_config("sources", "orders", self.orders)
                self.assertFalse(adapters.available(self.route))
        self.assertTrue(adapters.available(self.route))

    def test_rotation_rejects_previous_binding_without_blocking_replacement(self):
        replacement = self.orders | {"secret_ref": "env:NEW_TOKEN"}
        with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps({"orders": replacement}),
                        NEW_TOKEN="rotated-token", ORDERS_TOKEN=""):
            self.assertFalse(adapters.available(self.route))
            with self.assertRaises(GatewayError):
                validate_config("sources", "orders", self.orders)
            updated = validate_config("sources", "orders", replacement)
            self.assertTrue(adapters.available(self.route | {"source": updated}))
            validate_config("tools", "disabled", {
                "kind": "http", "source_key": "orders", "target": self.route["target"],
                "description": "停用旧工具", "enabled": False, "side_effects": False,
                "input_schema": {"type": "object"}, "group_name": "orders",
            })

    def test_legacy_list_can_only_enable_uncredentialed_endpoints(self):
        public = {"kind": "http", "endpoint_ref": "env:ORDERS_URL"}
        route = self.route | {"source": public}
        with patch.dict(os.environ, MCP_SOURCE_BINDINGS="", ORDERS_URL="http://orders.invalid"):
            self.assertFalse(adapters.available(self.route))
            self.assertTrue(adapters.available(route))
            with patch.dict(os.environ, MCP_SOURCE_REFS=""):
                validate_config("sources", "orders", public)
                self.assertFalse(adapters.available(route))

    def test_invalid_bindings_fail_closed(self):
        for invalid in ("[1]", "{}", "{", '{"orders":1,"orders":2}'):
            with patch.dict(os.environ, MCP_SOURCE_BINDINGS=invalid):
                if invalid != "{}":
                    with self.assertRaises(GatewayError):
                        validate_source_bindings()
                self.assertFalse(adapters.available(self.route))
        for reserved in ("MCP_DATABASE_URL", "MCP_TOKEN", "PGPASSWORD", "PGPASSFILE",
                         "DATABASE_URL", "POSTGRES_PASSWORD"):
            binding = self.orders | {"secret_ref": f"env:{reserved}"}
            with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps({"orders": binding})):
                with self.assertRaises(GatewayError):
                    validate_source_bindings()
                with self.assertRaises(GatewayError):
                    validate_config("sources", "orders", binding)
                self.assertFalse(adapters.available(self.route | {"source": binding}))

    def test_environment_reference_lengths_are_bounded_in_records_and_bindings(self):
        limit = "env:" + "A" * 128
        source = {"kind": "http", "endpoint_ref": limit}
        validate_config("sources", "public", source)
        for field in ("endpoint_ref", "secret_ref"):
            binding = self.orders | {field: limit}
            with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps({"orders": binding})):
                validate_source_bindings()
            invalid = binding | {field: limit + "A"}
            with self.assertRaises(GatewayError):
                validate_config("sources", "public", invalid)
            with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps({"orders": invalid})):
                with self.assertRaises(GatewayError):
                    validate_source_bindings()
