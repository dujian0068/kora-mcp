"""Documents posted as text must preserve configuration values across formats."""

import json
import unittest
from decimal import Decimal

from kora_mcp.core.errors import GatewayError
from kora_mcp.openapi import convert, load_document
from tests.support import PROJECT_ROOT
from tests.support.gateway import offline_environment


class OpenAPILoaderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_environment())

    def reject(self, text):
        with self.assertRaises(GatewayError) as failed:
            load_document(text)
        self.assertEqual((failed.exception.status, failed.exception.code), (422, "INVALID_OPENAPI"))
        self.assertNotIn("private", failed.exception.message)

    def test_text_json_keeps_schema_numbers_and_handles_utf8_bom(self):
        sample = (PROJECT_ROOT / "examples/orders.openapi.json").read_text(encoding="utf-8")
        self.assertEqual(load_document("\ufeff" + sample), json.loads(sample))
        doc = load_document('{"openapi":"3.1.0","paths":{},"x-values":[12345.67,9007199254740993]}')
        self.assertEqual(doc["x-values"], [Decimal("12345.67"), 9007199254740993])

    def test_yaml_unquoted_status_codes_and_non_json_scalars_remain_strings(self):
        doc = load_document("""openapi: 3.0.3
paths:
  /items:
    get:
      summary: on
      responses:
        200:
          description: ok
          content:
            application/json:
              schema:
                type: object
                properties:
                  off: {type: string}
                  01: {type: integer}
                  true: {type: boolean}
x-values: [12345.67, 9007199254740993, 1e2, 010, 2026-12-13, false, null]
""")
        self.assertIn("200", doc["paths"]["/items"]["get"]["responses"])
        self.assertEqual(doc["x-values"], [Decimal("12345.67"), 9007199254740993, 100, "010", "2026-12-13", False, None])
        _, config = convert(doc, "items_api", "GET", "/items", "inventory")
        self.assertEqual(config["description"], "on")
        self.assertEqual(config["target"]["response_fields"], ["off", "01", "true"])

    def test_declines_duplicates_aliases_tags_and_merges_without_echoing_payloads(self):
        self.reject('{"openapi":"3.1.0","paths":{"private":{},"private":{}}}')
        for value in ('{200: {}, "200": {}}', "{private: 1, private: 2}", "[&private {}, *private]",
                      "!!python/name:private", "{<<: {private: 1}}", "{[private]: 0}"):
            with self.subTest(value=value):
                self.reject(f"openapi: 3.1.0\npaths: {{}}\nx-values: {value}")

    def test_finite_decimals_depth_and_size_limits_apply_before_preview(self):
        self.reject('{"openapi":"3.1.0","paths":{},"x-values":NaN}')
        for number in ("1234567890.123456789", "1.00000000000000000001", "1e-123", "1.0e+23"):
            for text in ('{"openapi":"3.1.0","paths":{},"x-values":' + number + "}",
                         f"openapi: 3.1.0\npaths: {{}}\nx-values: {number}"):
                self.assertEqual(load_document(text)["x-values"], Decimal(number))
        for number in ("1e-500", "1e500"):
            self.reject('{"openapi":"3.1.0","paths":{},"x-values":' + number + "}")
        for value in ("1e-500", "1e500", ".NaN", "-.Inf", "[" * 49 + "]" * 49):
            self.reject(f"openapi: 3.1.0\npaths: {{}}\nx-values: {value}")
        for invalid in ("", "openapi: 3.1.0", "a" * 1048577, "openapi: 3.1.0\npaths: {}\n---\npaths: {}"):
            self.reject(invalid)
