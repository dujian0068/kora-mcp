"""Offline conversion contracts. Importing never follows the documented servers."""

import json
import unittest
from copy import deepcopy

from jsonschema import Draft202012Validator

from kora_mcp.core.config import validate_config
from kora_mcp.core.errors import GatewayError
from kora_mcp.openapi import convert, operations, suggested_name
from tests.support import PROJECT_ROOT
from tests.support.gateway import offline_environment

ORDER = "/orders/{order_id}"


def content(schema):
    return {"content": {"application/json": {"schema": schema}}}


class OpenAPITests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_environment())
        self.doc = json.loads((PROJECT_ROOT / "examples/orders.openapi.json").read_text(encoding="utf-8"))
        self.get = self.doc["paths"][ORDER]["get"]
        self.post = self.doc["paths"]["/orders"]["post"]
        self.schemas = self.doc["components"]["schemas"]

    def selected(self, method="GET", path=ORDER, name=None):
        return convert(self.doc, "orders_api", method, path, "orders", name)

    def invalid(self, *args, message=None):
        with self.assertRaises(GatewayError) as failed:
            self.selected(*args)
        self.assertEqual((failed.exception.status, failed.exception.code), (422, "INVALID_OPENAPI"))
        self.assertNotIn("private", failed.exception.message)
        if message:
            self.assertIn(message, failed.exception.message)

    def test_sample_maps_object_results_and_never_publishes(self):
        before = deepcopy(self.doc)
        self.assertCountEqual(operations(self.doc), [("GET", ORDER), ("POST", "/orders")])
        name, item = self.selected()
        self.assertEqual(name, "query_order")
        self.assertEqual(item, validate_config("tools", name, item))
        self.assertEqual(item["source_key"], "orders_api")
        self.assertFalse(item["enabled"] or item["side_effects"])
        self.assertEqual(item["input_schema"]["required"], ["order_id"])
        self.assertEqual(item["output_schema"], self.schemas["Order"])
        self.assertEqual(item["target"], {
            "method": "GET", "path": ORDER, "path_params": {"order_id": "order_id"},
            "query": {"lang": "lang"}, "headers": {"X-Locale": "X-Locale"},
            "response_fields": ["order_id", "status"], "empty_response_statuses": [],
        })
        name, post = self.selected("POST", "/orders", "place_order")
        self.assertEqual(name, "place_order")
        self.assertFalse(post["enabled"])
        self.assertTrue(post["side_effects"])
        self.assertEqual(post["target"]["body"], {"sku": "sku", "quantity": "quantity"})
        self.assertEqual(post["input_schema"]["required"], ["sku", "quantity"])
        self.assertEqual(self.doc, before)

    def test_parameter_override_does_not_duplicate_required_fields(self):
        self.get["parameters"].append({"name": "order_id", "in": "path", "required": True,
                                       "schema": {"type": "integer"}, "description": "编号"})
        _, item = self.selected()
        self.assertEqual(item["input_schema"]["required"], ["order_id"])
        self.assertEqual(item["input_schema"]["properties"]["order_id"], {"type": "integer", "description": "编号"})
        self.get["parameters"].append(self.get["parameters"][-1])
        self.invalid(message="重复")

    def test_operation_name_fallback_is_stable_and_invalid_renames_are_not_ignored(self):
        for identifier, expected in (("order.find", "order_find"), (None, "get_orders_order_id"),
                                     ("server_status", "get_orders_order_id"), ("A" * 100, "A" * 64)):
            with self.subTest(identifier=identifier):
                self.get["operationId"] = identifier
                self.assertEqual(suggested_name(self.doc, "GET", ORDER), expected)
                self.assertEqual(self.selected()[0], expected)
        for name in ("", "server_status", "invalid.name"):
            self.invalid("GET", ORDER, name)

    def test_malformed_path_and_unsupported_methods_do_not_hide_good_operations(self):
        entries = self.doc["paths"]
        entries["/bad"] = {"$ref": "https://private.invalid/openapi.json"}
        entries["/another"] = {"head": {}}
        entries["/broken"] = {"get": {"operationId": [], "responses": {}}}
        self.assertIn(("*", "/bad"), operations(self.doc))
        self.assertIn(("HEAD", "/another"), operations(self.doc))
        for method, path in operations(self.doc):
            self.assertTrue(suggested_name(self.doc, method, path))
            if path not in (ORDER, "/orders"):
                self.invalid(method, path)
        self.assertEqual(self.selected()[0], "query_order")

    def test_keeps_deployment_endpoints_and_secrets_out_of_tool_definitions(self):
        self.doc["servers"] = self.get["servers"] = [{"url": "https://private.invalid"}]
        self.doc["components"]["securitySchemes"] = {"private": {"type": "http", "scheme": "bearer"}}
        self.get["security"] = [{"private": []}]
        self.get["x-private"] = "private"
        self.get["parameters"][0]["schema"].update(example="private", default="private", examples=["private"])
        _, item = self.selected()
        self.assertNotIn("private", json.dumps(item))
        self.assertEqual(item["source_key"], "orders_api")
        for header in ("Authorization", "Host", "X-API-Key", "X-Forwarded-For", "Cookie"):
            self.get["parameters"][1]["name"] = header
            self.invalid(message="请求头")

    def test_legacy_nullable_and_exclusive_bounds_and_local_request_body(self):
        self.doc["openapi"] = "3.0.3"
        self.doc["components"]["requestBodies"] = {"Create": content({
            "type": "object", "properties": {
                "amount": {"type": "number", "minimum": 0, "exclusiveMinimum": True, "nullable": True},
                "id": {"type": "string", "readOnly": True},
            },
            "required": ["amount", "id"],
        })}
        self.post["requestBody"] = {"$ref": "#/components/requestBodies/Create"}
        _, item = self.selected("POST", "/orders")
        schema = item["input_schema"]
        self.assertEqual(schema["properties"], {"amount": {"type": ["number", "null"], "exclusiveMinimum": 0}})
        self.assertNotIn("required", schema)
        self.assertEqual(schema["then"]["required"], ["amount"])
        self.assertFalse(item["target"]["body_required"])
        self.assertEqual(item["target"]["body"], {"amount": "amount"})

    def test_flattened_optional_body_obeys_conditional_requirements(self):
        self.post["parameters"] = [{"in": "query", "name": "lang", "required": True, "schema": {"type": "string"}}]
        self.post["requestBody"].update(required=False)
        self.post["requestBody"]["content"]["application/json"]["schema"]["required"] = ["sku"]
        _, item = self.selected("POST", "/orders")
        self.assertFalse(item["target"]["body_required"])
        self.assertEqual(item["target"]["required_body_fields"], ["sku"])
        self.assertEqual(item["input_schema"]["required"], ["lang"])
        public = Draft202012Validator(item["input_schema"])
        self.assertTrue(public.is_valid({"lang": "zh"}))
        self.assertTrue(public.is_valid({"lang": "en", "sku": "A100"}))
        self.assertFalse(public.is_valid({"lang": "zh", "quantity": 1}))
        self.assertFalse(public.is_valid({"sku": "A100"}))
        self.post["requestBody"]["required"] = True
        _, required = self.selected("POST", "/orders")
        self.assertTrue(required["target"]["body_required"])
        self.assertEqual(required["input_schema"]["required"], ["lang", "sku"])
        self.assertNotIn("if", required["input_schema"])
        for required in (None, 1, "false"):
            self.post["requestBody"]["required"] = required
            self.invalid("POST", "/orders", message="requestBody.required")

    def test_projection_rejects_constraints_that_could_lose_required_fields(self):
        schema = {"type": "object", "properties": {"status": {"type": "string"}}}
        for extra in ({"required": ["id", "status"]}, {"required": [["id"]]},
                      {"minProperties": 2, "additionalProperties": False}, {"minProperties": 1},
                      {"maxProperties": 0, "required": ["status"]},
                      {"const": {"id": "A100"}}, {"enum": [{"status": "shipped", "id": "A100"}]},
                      {"properties": {**schema["properties"], "key": {"type": "string", "writeOnly": True}},
                       "minProperties": 1, "additionalProperties": False}):
            with self.subTest(extra=extra):
                self.get["responses"] = {"200": content(schema | extra)}
                self.invalid(message="投影")
        for extra in ({"minProperties": 1, "additionalProperties": False},
                      {"minProperties": 1, "required": ["status"]}, {"const": {"status": "shipped"}}):
            self.get["responses"] = {"200": content(schema | extra)}
            self.assertEqual(self.selected()[1]["target"]["response_fields"], ["status"])

    def test_response_projection_omits_write_only_and_blocks_nested_unprojectable_fields(self):
        self.schemas["Order"]["properties"]["note"] = {"type": "string", "writeOnly": True}
        self.schemas["Order"]["required"].append("note")
        _, item = self.selected()
        self.assertEqual(item["target"]["response_fields"], ["order_id", "status"])
        self.assertNotIn("note", item["output_schema"]["required"])
        self.assertNotIn("note", item["output_schema"]["properties"])
        self.schemas["Order"]["properties"]["lines"] = {"type": "array", "items": {
            "type": "object", "properties": {"key": {"type": "string", "writeOnly": True}}}}
        self.invalid()

    def test_document_and_operation_errors_are_sanitized(self):
        for doc in ({}, None, {"openapi": "3.2.0", "paths": {}}, {"openapi": "3.1.0", "paths": []},
                    {"openapi": "3.1.0", "paths": {str(i): {} for i in range(8193)}}):
            with self.assertRaises(GatewayError):
                operations(doc)
        self.invalid("GET", "/private")
        self.invalid("DELETE", ORDER)
        self.doc["paths"]["/../private"] = {"get": {"responses": {"204": {}}}}
        self.invalid("GET", "/../private")
        self.doc["paths"][ORDER].pop("parameters")
        self.invalid(message="路径占位符")

    def test_request_shapes_that_do_not_round_trip_fail_individually(self):
        for parameter in ({"name": "x", "in": "cookie"}, {"name": "x", "in": "query", "style": "deepObject"},
                          {"name": "x", "in": "query", "schema": {"type": "array"}},
                          {"name": "order_id", "in": "query", "schema": {"type": "string"}},
                          {"name": "order_id", "in": "path", "required": False, "schema": {"type": "string"}}):
            with self.subTest(parameter=parameter):
                self.get["parameters"] = [parameter]
                self.invalid()
        self.post["parameters"] = [{"name": "sku", "in": "query", "schema": {"type": "string"}}]
        self.invalid("POST", "/orders", message="同名")
        self.post["requestBody"] = {"content": {"multipart/form-data": {"schema": {"type": "object"}}}}
        self.invalid("POST", "/orders", message="application/json")

    def test_unresolved_remote_cross_component_and_cyclic_references(self):
        self.schemas["Loop"] = {"$ref": "#/components/schemas/Loop"}
        self.schemas["Tree"] = {"type": "object", "properties": {"leaf": {"$ref": "#/components/schemas/Tree"}}}
        for ref in ("https://private.invalid/spec", "file:///private", "#/components/schemas/Missing",
                    "#/components/responses/Order", "#/components/schemas/Loop", "#/components/schemas/Tree"):
            with self.subTest(ref=ref):
                self.get["responses"] = {"200": content({"$ref": ref})}
                self.invalid()
                self.assertEqual(self.selected("POST", "/orders")[0], "create_order")

    def test_repeated_component_references_are_charged_after_expansion(self):
        self.schemas["Chunk"] = {"type": "string", "description": "x" * 4096}
        self.schemas["Order"]["properties"] = {str(i): {"$ref": "#/components/schemas/Chunk"} for i in range(20)}
        self.invalid(message="64 KiB")
        for i in range(10):
            self.schemas[f"Chunk{i}"] = {"type": "object", "properties": {
                key: {"$ref": f"#/components/schemas/Chunk{i - 1}"} if i else {"type": "integer"}
                for key in ("a", "b")}}
        self.get["responses"] = {"200": content({"$ref": "#/components/schemas/Chunk9"})}
        self.invalid(message="512")

    def test_json_alternative_and_text_only_success(self):
        media = {"text/plain": {"schema": {"type": "string"}}}
        self.get["responses"] = {"200": {"description": "order", "content": media}}
        self.invalid(message="application/json")
        media["application/json"] = {"schema": self.schemas["Order"]}
        _, item = self.selected()
        self.assertEqual(item["target"]["empty_response_statuses"], [])
        self.assertEqual(item["output_schema"], self.schemas["Order"])

    def test_empty_statuses_are_explicit_and_do_not_override_json(self):
        self.get["responses"] = {"202": {"description": "queued", "content": {}},
                                 "201": {"description": "created"}, "204": {}, "400": {}}
        _, item = self.selected()
        self.assertEqual(item["target"]["empty_response_statuses"], [201, 202, 204])
        self.assertIsNone(item["output_schema"])
        self.get["responses"]["2XX"] = {"description": "accepted"}
        self.assertEqual(self.selected()[1]["target"]["empty_response_statuses"], "2XX")
        self.get["responses"]["201"] = content({"type": "object"})
        self.invalid(message="混用")
        self.get["responses"] = {"204": content({"type": "object"})}
        self.invalid(message="204")
        self.get["responses"] = {"201": {"description": "created", "content": None}}
        self.invalid(message="application/json")

    def test_supported_success_responses_and_ambiguous_contracts(self):
        self.get["responses"] = {"204": {"description": "empty"}}
        self.assertEqual(self.selected()[1]["output_schema"], {"type": "object", "maxProperties": 0})
        self.assertEqual(self.selected()[1]["target"]["empty_response_statuses"], [204])
        self.get["responses"] = {"200": {"description": "ok"}}
        self.assertIsNone(self.selected()[1]["output_schema"])
        self.assertEqual(self.selected()[1]["target"]["empty_response_statuses"], [200])
        for responses in ({"default": {}}, {"200": content({"type": "array"})},
                          {"200": content({"oneOf": [{"type": "object"}]})},
                          {"200": content({"type": "object"}), "204": {"description": "empty"}}):
            self.get["responses"] = responses
            self.invalid()
