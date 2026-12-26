"""Financial tools exercised through MCP and the exact JSON transport used by clients."""

import unittest
from decimal import Decimal

import httpx

from kora_mcp.core import numbers
from kora_mcp.core.config import read_config
from kora_mcp_server.app import create_app
from tests.support import PROJECT_ROOT
from tests.support.gateway import RPC, SELECT, mock_registry, offline_environment, running

GROUPS = {
    "calculate_valuation": "company_research",
    "calculate_market_metrics": "market_analysis",
    "simulate_portfolio": "risk_analysis",
    "calculate_performance": "performance_analysis",
}


def example(name):
    return numbers.loads((PROJECT_ROOT / "examples" / "finance" / f"{name}.json").read_bytes())["data"]


class FinanceGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_UPSTREAM_WORKERS="0"))
        self.app = create_app("127.0.0.1", "agent")
        entries = read_config(PROJECT_ROOT / "examples" / "local.yaml")["tools"]
        mock_registry(self.app.state.store, entries)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765",
            headers={**RPC, SELECT: ",".join(GROUPS), "Content-Type": "application/json"},
        ))

    async def rpc(self, method, path="/mcp", **params):
        request = {"id": 1, "jsonrpc": "2.0", "method": method, "params": params}
        response = await self.client.post(path, content=numbers.dumps(request).encode())
        self.assertEqual(response.status_code, 200)
        msg = numbers.loads(response.content)
        self.assertNotIn("error", msg)
        return msg["result"]

    async def call(self, name, data, status="ok"):
        result = await self.rpc("tools/call", name=name, arguments={"data": data})
        payload = numbers.loads(result["content"][0]["text"])
        if status == "invalid":
            self.assertTrue(result["isError"])
            self.assertNotIn("structuredContent", result)
            self.assertEqual(payload["code"], "INVALID_ARGUMENT")
            return numbers.dumps(result)
        self.assertFalse(result["isError"], payload)
        self.assertEqual(result["structuredContent"], payload)
        self.assertEqual(payload["status"], status)
        self.assertFalse(numbers.has_decimal(payload))
        return payload["data"]

    @running
    async def test_discovery_readonly_contract_and_group_filter(self):
        tools = (await self.rpc("tools/list"))["tools"]
        self.assertCountEqual([tool["name"] for tool in tools], GROUPS)
        for tool in tools:
            self.assertIs(tool["annotations"]["readOnlyHint"], True)
            self.assertEqual(tool["inputSchema"]["required"], ["data"])
            self.assertEqual(tool["inputSchema"]["properties"]["data"]["type"], "object")
            self.assertEqual(tool["outputSchema"]["required"], ["status", "data"])
            group = GROUPS[tool["name"]]
            filtered = await self.rpc("tools/list", path=f"/mcp?group={group}")
            self.assertEqual([item["name"] for item in filtered["tools"]], [tool["name"]])

    @running
    async def test_dcf_quote_date_controls_comparability(self):
        data = example("valuation-scenarios")
        result = await self.call("calculate_valuation", data)
        base = result["scenarios"]["基准"]
        self.assertEqual(Decimal(base["implied_terminal_nopat"]), Decimal("125.444771921875"))
        await self.call("calculate_valuation", dict(data, capital_as_of="2025-11-30"), "invalid")
        del data["price_as_of"]
        partial = await self.call("calculate_valuation", data, "partial")
        self.assertIn("missing_price_as_of", partial["comparison_reasons"])
        for row in partial["scenarios"].values():
            self.assertFalse(row["price_comparable"])
            self.assertNotIn("implied_terminal_nopat", row)
            self.assertNotIn("value_vs_price", row)

    @running
    async def test_five_models_exact_inputs_and_independent_date_requirements(self):
        data = example("valuation-models")
        result = await self.call("calculate_valuation", data)
        self.assertEqual(result["usable_count"], 5)
        self.assertEqual(set(result["methods"]), {"pe", "pb", "ev_ebitda", "ddm", "dcf"})
        self.assertEqual(Decimal(result["methods"]["pe"]["value_per_share"]), Decimal("19.2"))
        self.assertEqual(Decimal(result["methods"]["dcf"]["terminal_fcff"]), 152)
        del data["models"]["dcf"]["discount_origin"]
        data["models"]["pe"]["eps"] = Decimal("1.20000000000000000001")
        partial = await self.call("calculate_valuation", data, "partial")
        self.assertEqual(partial["blocked_methods"], ["dcf"])
        self.assertNotIn("implied_terminal_nopat", partial["methods"]["dcf"])
        self.assertIn("implied_eps", partial["methods"]["pe"])
        self.assertEqual(partial["methods"]["pe"]["value_per_share"], "19.20000000000000000016")
        await self.call("calculate_valuation", dict(data, scenarios=example("valuation-scenarios")["scenarios"]), "invalid")

    @running
    async def test_market_alignment_and_liquidity(self):
        data = example("market")
        out = await self.call("calculate_market_metrics", data, "partial")
        self.assertTrue(out["notes"])
        self.assertEqual(out["stock"]["max_drawdown"], "0.25")
        self.assertEqual(out["liquidity"]["estimated_sessions"], 3)
        data["calendar"] = [r["date"] for r in data["rows"]]
        aligned = await self.call("calculate_market_metrics", data)
        self.assertEqual(aligned["notes"], [])
        data["calendar"].pop()
        await self.call("calculate_market_metrics", data, "invalid")

    @running
    async def test_portfolio_fx_limits_and_confidential_errors(self):
        data = example("portfolio")
        out = await self.call("simulate_portfolio", data)
        self.assertEqual(out["before"]["breaches"], {})
        self.assertEqual(Decimal(out["after"]["breaches"]["max_loss"]["需求回落"]), 2500)
        fx = await self.call("simulate_portfolio", example("portfolio-fx"))
        self.assertEqual(Decimal(fx["before"]["available_cash"]), 860)
        amount = Decimal("9007199254740993.00000100")
        out = await self.call("simulate_portfolio", {"cash": amount, "positions": {}})
        self.assertEqual(out["before"]["cash"], str(amount))
        data["positions"]["PRIVATE_POSITION"] = amount
        rejected = await self.call("simulate_portfolio", data, "invalid")
        self.assertNotIn("PRIVATE_POSITION", rejected)
        self.assertNotIn("9007199254740993", rejected)

    @running
    async def test_performance_external_flows_and_incomplete_year(self):
        data = example("performance")
        out = await self.call("calculate_performance", data)
        self.assertEqual(out["period_returns"], ["0.2", "-0.1"])
        self.assertEqual(out["twr"], "0.08")
        self.assertEqual(Decimal(out["wealth_difference"]), -1044)
        data["periods"] = [{"date": "2022-02-01", "before_flow": 11000, "flow": 0}]
        partial = await self.call("calculate_performance", data, "partial")
        self.assertIsNone(partial["annualized_mwr"])
        self.assertTrue(partial["mwr_note"])
        self.assertEqual(partial["twr"], "0.1")

    @running
    async def test_nested_schema_and_numeric_bounds(self):
        for cash in (True, "10", Decimal("1e9999999"), Decimal("1e-9999999"), 10**38, Decimal("1e-25")):
            with self.subTest(cash=cash):
                await self.call("simulate_portfolio", {"cash": cash, "positions": {}}, "invalid")
        await self.call("simulate_portfolio", {"cash": 1, "positions": {" A": 2}}, "invalid")
        for tool, filename in zip(GROUPS, ("valuation-models", "market", "portfolio", "performance")):
            with self.subTest(tool=tool):
                await self.call(tool, {**example(filename), "unexpected": 1}, "invalid")
        data = example("performance")
        data["periods"][0]["flow"] = True
        await self.call("calculate_performance", data, "invalid")
