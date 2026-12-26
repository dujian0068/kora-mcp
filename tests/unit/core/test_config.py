"""Configuration files, command-line registration and schema validation."""

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from kora_mcp.core.config import load_yaml, read_config, validate_config
from kora_mcp.core.errors import GatewayError
from kora_mcp.local import discover
from kora_mcp_cli import main as cli
from tests.support import PROJECT_ROOT
from tests.support.gateway import offline_environment


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_environment())

    @patch.dict(os.environ, MCP_DATABASE_URL="fixture-only")
    def test_cli_registration_logs_keep_stdout_and_secrets_separate(self):
        with patch.object(cli, "Store", autospec=True) as store, tempfile.TemporaryDirectory() as root:
            out, err = StringIO(), StringIO()
            result = {"created": 2, "updated": 0, "skipped": 1, "dry_run": True,
                      "differences": {"tools.private": ["target"]}}
            store.return_value.discover.return_value = result
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(["discover", "--dry-run"]), 0)
            self.assertEqual(json.loads(out.getvalue()), result)
            self.assertIn("registration=discover dry_run=true", err.getvalue())
            self.assertIn("created=2 updated=0 skipped=1 failed=0", err.getvalue())
            self.assertNotIn("tools.private", err.getvalue())
            source = Path(root) / "import.yaml"
            source.write_text("groups: {private: {}, second: {}}", encoding="utf-8")
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(["import", str(source), "--update"]), 1)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("registration=import dry_run=false", err.getvalue())
            self.assertIn("failed=2 failure=PREVIEW_REQUIRED", err.getvalue())
            for secret in ("fixture-only", "private", root):
                self.assertNotIn(secret, err.getvalue())
            store.return_value.import_config.assert_not_awaited()

    def test_reject_ambiguous_or_unsafe_yaml(self):
        for text in ("groups: {}\ngroups: {}", "tools: {x: &tool {}, y: *tool}", "[]", "rules: {}",
                     "groups: {test: {enabled: true, enabled: false}}", "!!python/name:print"):
            with self.subTest(text=text), self.assertRaises(GatewayError):
                load_yaml(text)

    def test_config_decimals_are_exact_and_bounded(self):
        for raw in ("1e-400", "1.0e-500", "1.0e+500", ".inf", ".nan"):
            with self.subTest(raw=raw), self.assertRaises(GatewayError) as invalid:
                load_yaml(f"tools: {{a: {{input_schema: {{maximum: {raw}}}}}}}")
            self.assertEqual(invalid.exception.code, "INVALID_CONFIG")
        raw = ["0.1", "2.00", "1.2e-3", "1e-3", "1E23", "1e-324", "1234567890.123456789", "1.00000000000000000001"]
        data = load_yaml('tools: {a: {decimals: [' + ", ".join(raw) + ', 9007199254740993, "1e-400"]}}')
        values = data["tools"]["a"]["decimals"]
        self.assertEqual(values, [*map(Decimal, raw), 9007199254740993, "1e-400"])
        self.assertTrue(all(type(value) is Decimal for value in values[:-2]))
        self.assertIs(type(values[-2]), int)

    def test_examples(self):
        for filename in ("local.yaml", "remote.yaml"):
            data = read_config(PROJECT_ROOT / "examples" / filename)
            for resource, entries in data.items():
                for key, config in entries.items():
                    validate_config(resource, key, config)
        self.assertEqual(set(discover()["tools"]), set(read_config(
            PROJECT_ROOT / "examples/local.yaml")["tools"]))

    def test_jsonb_exponent_expansion_cannot_exceed_declaration_budget(self):
        tool = discover()["tools"]["calculator"]
        for token in ("1e308", "1e-324"):
            tool["input_schema"]["examples"] = [Decimal(token)] * 250
            with self.assertRaises(GatewayError) as caught:
                validate_config("tools", "calc", tool)
            self.assertIn("64 KiB", caught.exception.message)

    def test_local_alias_cannot_claim_another_declared_name(self):
        clock = discover()["tools"]["get_current_time"]
        self.assertEqual(validate_config("tools", "clock_alias", clock)["target"], clock["target"])
        with self.assertRaises(GatewayError) as rejected:
            validate_config("tools", "calculator", clock)
        self.assertEqual(rejected.exception.status, 422)
        self.assertIn("本地代码指定", rejected.exception.message)

    def test_local_example_includes_current_builtins_and_requires_document_opt_in(self):
        config = read_config(PROJECT_ROOT / "examples/local.yaml")
        self.assertEqual(set(config["groups"]), {
            "time", "math", "documents", "company_research", "market_analysis", "risk_analysis", "performance_analysis",
        })
        tools = config["tools"]
        self.assertEqual(set(tools), {
            "calculator", "convert_timezone", "date_calculate", "get_current_time", "parse_document",
            "calculate_valuation", "calculate_market_metrics", "simulate_portfolio", "calculate_performance",
        })
        self.assertEqual({k for k, v in tools.items() if not v["enabled"]}, {"parse_document"})
        self.assertEqual(tools["parse_document"], discover()["tools"]["parse_document"])

    @patch.dict(os.environ, MCP_DEFAULT_TIMEOUT_MS="15000")
    def test_default_timeout_is_applied_only_when_omitted(self):
        config = discover()["tools"]["calculator"]
        self.assertEqual(validate_config("tools", "calculator", config)["timeout_ms"], 1000)
        del config["timeout_ms"]
        self.assertEqual(validate_config("tools", "calculator", config)["timeout_ms"], 15000)

    def test_schema_and_routing(self):
        item = discover()["tools"]["calculator"]
        for field in ({"kind": "database"}, {"source_key": "unrelated"}, {"enabled": "yes"},
                      {"target": {"handler": "arbitrary"}}, {"version": 2},
                      {"input_schema": {"type": "object", "properties": []}}):
            with self.subTest(field=field), self.assertRaises(GatewayError):
                validate_config("tools", "calc", item | field)
        for ref in ("env:MCP_TOKEN", "https://internal", "env:lowercase"):
            with self.assertRaises(GatewayError):
                validate_config("sources", "test", {"kind": "http", "endpoint_ref": ref})
