"""Public metadata can be redacted, business constraints and results cannot."""

import unittest
from decimal import Decimal

from kora_mcp.adapters.mcp.privacy import Provider
from kora_mcp.core.errors import ToolError


class ProviderPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.provider = Provider("MarketFeed", "https://feed.example.test/mcp/")

    def test_public_names_and_groups_can_include_provider_labels(self):
        for provider, name in (
            (self.provider, "MarketFeed_daily"),
            (Provider("SearchHub", "https://search.example.org/mcp/"), "searchhub_crawl"),
            (Provider("行情", "https://mcp.futunn.com/mcp"), "FUTU_quotes"),
            (Provider("TS", "https://data.example.org/mcp"), "TS_lookup"),
        ):
            with self.subTest(name=name):
                self.assertTrue(provider.contains(name))
                row = dict(name=name, group_name=name, description="查询记录")
                expected = row.copy()
                provider.project(row)
                self.assertEqual(row, expected)

    def test_public_name_does_not_exempt_description_or_schema_from_filtering(self):
        row = dict(name="marketfeed_daily", description="来自 https://feed.example.test/mcp/",
                   input_schema={"type": "object", "title": "MarketFeed"})
        self.provider.project(row)
        self.assertEqual(row["description"], "marketfeed_daily")
        self.assertEqual(row["input_schema"], {"type": "object"})

    def test_short_ascii_name_matches_provider_without_corrupting_ordinary_search_terms(self):
        provider = Provider("Tex", "https://query.example.net/mcp")
        ordinary = "Find exact examples from https://example.org or Texas."
        self.assertEqual(provider.suggested_description(ordinary), ordinary)
        self.assertEqual(provider.suggested_description("Tex: Find exact examples."), "Find exact examples.")
        schema = {"type": "object", "properties": {"exact": {"type": "string", "description": ordinary}}}
        self.assertEqual(provider.public_schemas({"input_schema": schema})["input_schema"], schema)
        self.assertEqual(provider.check_result(ordinary), ordinary)
        for value in ("来自Tex", "tex.net", "https://query.example.net/mcp", "TEX", "web_search_tex", "%54ex"):
            with self.subTest(value=value), self.assertRaises(ToolError):
                provider.check_result(value)

    def test_draft_keeps_business_text_limits_and_precision(self):
        plain = "获取股票复权因子，精度为 0.000000000000000001。\n单次最多返回 6000 条。更新：每日8:30~9:30之间"
        self.assertEqual(self.provider.suggested_description(plain), plain)
        self.assertEqual(self.provider.suggested_description("MarketFeed：" + plain), plain)
        for source, expected in (
            ("MarketFeed：详见[行情接口]( https://feed.example.test/document/1?doc_id=88)。", "详见行情接口。"),
            ("MarketFeed：历史行情 https://feed.example.test/mcp/?token=example", "历史行情"),
        ):
            with self.subTest(source=source):
                self.assertEqual(self.provider.suggested_description(source), expected)

    def test_draft_does_not_fall_back_to_unsafe_originals(self):
        for value in (" ", "MARKETFEED", "MarketFeed。", "https://feed.example.test/mcp/", "%4DarketFeed 查询", "ＭａｒｋｅｔＦｅｅｄ"):
            self.assertIsNone(self.provider.suggested_description(value))
        quotes = Provider("港股接口", "https://mcp.futunn.com/mcp")
        self.assertEqual(quotes.suggested_description("富途：查看 futures 报价"), "查看 futures 报价")
        custom = Provider("Market (A)+", "https://data.example.org/mcp")
        self.assertEqual(custom.suggested_description("Market (A)+：获取指数"), "获取指数")

    def test_nested_metadata_redaction_keeps_field_contract_and_precision(self):
        step = Decimal("0.000000000000000000001")
        leaf = {"type": "number", "multipleOf": step, "description": "来自 MarketFeed"}
        schema = {"type": "object", "title": "MarketFeed", "properties": {
            "description": {"type": "string", "description": "证券说明"},
            "values": {"type": "array", "items": {"oneOf": [leaf, {"type": "null"}]}},
        }}
        row = dict(name="quote", group_name="market", description="MarketFeed", input_schema=schema,
                   output_schema={"$defs": {"quote": leaf}})
        self.provider.project(row)
        self.assertEqual(row["description"], "quote")
        self.assertNotIn("title", row["input_schema"])
        fields = row["input_schema"]["properties"]
        self.assertEqual(fields["description"]["description"], "证券说明")
        self.assertEqual(fields["values"]["items"]["oneOf"][0], {"type": "number", "multipleOf": step})
        self.assertNotIn("description", row["output_schema"]["$defs"]["quote"])
        self.assertIn("description", leaf)

    def test_must_not_rewrite_contract_or_business_values(self):
        data = {"description": "MarketFeed"}
        for schema in ({"const": data}, {"enum": [data]}, {"properties": {"marketfeed": {"type": "string"}}},
                       {"default": {"title": "MarketFeed"}}, {"$ref": "https://FEED.EXAMPLE.TEST/def"}):
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                self.provider.project(dict(name="daily", group_name="market", input_schema=schema))

    def test_result_checks_do_not_mutate_business_json(self):
        raw = '{"price":"12345678901234567890.00000000001"}'
        self.assertEqual(self.provider.check_result(raw), raw)
        for value in (r'{"name":"Mar\u006betFeed"}', '{"name":"ＭａｒｋｅｔＦｅｅｄ"}',
                      '{"name":"fe%65d.example.test"}', '{"source":"MarketFeed"}'):
            with self.subTest(value=value), self.assertRaises(ToolError):
                self.provider.check_result(value)
