"""Regression cases for named FCFF scenarios and five-method valuation."""

import unittest
from copy import deepcopy
from decimal import Decimal, localcontext

from kora_mcp.tools.finance.valuation import evaluate, is_partial

DAY = "2025-10-31"
ORIGIN = "2024-12-31"
ALIGNMENT = {"method": "year_end_act365", "basis": "年末收付，期内无现金分派，股本和净债务不变"}


def models():
    return {
        "security_id": "US:DEMO", "issuer_type": "corporate", "currency": "USD", "unit": "百万",
        "as_of": DAY, "price": Decimal(20), "price_as_of": DAY, "capital_as_of": DAY,
        "share_basis": {"as_of": DAY, "basis": "同日同权股数"},
        "capital": {"shares": Decimal(100), "excess_cash": Decimal(110), "other_assets": Decimal(10),
                    "debt": Decimal(200), "other_claims": Decimal(20)},
        "models": {
            "pe": {"eps": Decimal("1.2"), "multiple": Decimal(16), "basis": "正常化每股收益"},
            "pb": {"bvps": Decimal(8), "multiple": Decimal(2), "basis": "账面资产可比"},
            "ev_ebitda": {"ebitda": Decimal(240), "multiple": Decimal(9), "basis": "同业倍数"},
            "ddm": {"next_dividend": Decimal("0.9"), "equity_cost": Decimal("0.08"),
                    "growth": Decimal("0.03"), "basis": "股利持续"},
            "dcf": {"fcff": list(map(Decimal, [125, 138, 150])), "wacc": Decimal("0.085"), "growth": Decimal("0.025"),
                    "ronic": Decimal("0.125"), "terminal_nopat": Decimal(190), "discount_origin": DAY,
                    "first_flow_date": "2026-10-31", "basis": "三年预测后进入稳态"},
        },
    }


def scenarios():
    return {
        "currency": "CNY", "unit": "百万", "as_of": DAY, "shares": Decimal(100), "price": Decimal(12),
        "price_as_of": DAY, "capital_as_of": DAY, "discount_origin": DAY, "first_flow_date": "2026-10-31",
        "share_basis": {"as_of": DAY, "basis": "同日同权股数"}, "debt": Decimal(200),
        "excess_cash": Decimal(80), "other_assets": Decimal(20), "other_claims": Decimal(10),
        "scenarios": {"基准": {
            "fcff": list(map(Decimal, [75, 88, 100])), "wacc": Decimal("0.095"), "growth": Decimal("0.025"),
            "ronic": Decimal("0.125"), "terminal_nopat": Decimal(130),
        }},
    }


def split():
    return {"security_id": "US:DEMO", "date": "2025-01-10", "available_on": "2025-01-08",
            "source": "拆股公告", "type": "split", "shares_after_per_before": Decimal(2)}


class ValuationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(localcontext()).prec = 50

    def test_named_scenarios_sensitivity_and_price_inversion(self):
        data = scenarios()
        data["scenarios"]["低增长"] = dict(data["scenarios"]["基准"], growth=Decimal(0))
        result = evaluate(data)
        self.assertFalse(is_partial(result))
        self.assertEqual(result["forecast_years"], 3)
        self.assertEqual(result["equity_adjustment"], -110)
        base = result["scenarios"]["基准"]
        self.assertEqual(base["implied_terminal_nopat"], Decimal("125.444771921875"))
        self.assertEqual(base["terminal_fcff"], 104)
        self.assertLess(base["sensitivity_per_share"]["wacc_plus_100bp"], base["value_per_share"])
        self.assertIsNone(result["scenarios"]["低增长"]["sensitivity_per_share"]["growth_minus_50bp"])
        del data["price_as_of"]
        blocked = evaluate(data)
        self.assertTrue(is_partial(blocked))
        self.assertEqual(blocked["comparison_reasons"], ["missing_price_as_of"])
        for row in blocked["scenarios"].values():
            self.assertNotIn("value_vs_price", row)
            self.assertNotIn("implied_terminal_nopat", row)

    def test_invalid_periods_and_singular_models(self):
        for field, bad in (("fcff", []), ("fcff", [Decimal(1)] * 101), ("wacc", Decimal("0.025")),
                           ("ronic", Decimal("0.02")), ("terminal_nopat", Decimal(0))):
            data = scenarios()
            data["scenarios"]["基准"][field] = bad
            with self.subTest(field=field), self.assertRaises(ValueError):
                evaluate(data)
        data = scenarios()
        data["scenarios"]["另一情景"] = dict(data["scenarios"]["基准"], fcff=[Decimal(10)])
        with self.assertRaises(ValueError):
            evaluate(data)
        data = models()
        data["models"]["ddm"]["growth"] = Decimal("0.08")
        with self.assertRaises(ValueError):
            evaluate(data)

    def test_five_methods_and_exact_eps(self):
        data = models()
        result = evaluate(data)
        self.assertFalse(is_partial(result))
        self.assertEqual(result["usable_count"], 5)
        rows = result["methods"]
        self.assertEqual(rows["pe"]["value_per_share"], Decimal("19.2"))
        self.assertEqual(rows["pe"]["implied_eps"], Decimal("1.25"))
        self.assertEqual(rows["pb"]["value_per_share"], 16)
        self.assertEqual(rows["ev_ebitda"]["value_per_share"], Decimal("20.6"))
        self.assertEqual(rows["ddm"]["value_per_share"], 18)
        self.assertEqual(rows["dcf"]["terminal_fcff"], 152)
        self.assertAlmostEqual(rows["dcf"]["value_per_share"], Decimal("22.332356"))
        self.assertEqual(result["range_per_share"], [16, rows["dcf"]["value_per_share"]])
        self.assertTrue(result["straddles_price"])
        data["models"]["pe"]["eps"] = Decimal("1.20000000000000000001")
        self.assertEqual(evaluate(data)["methods"]["pe"]["value_per_share"], Decimal("19.20000000000000000016"))

    def test_multiple_and_enterprise_bridge_preserve_low_digits(self):
        data = models()
        # Both operands have 38 significant digits, with a combined scale of 48.
        coefficient = 10**38 - 1
        amount = Decimal(f"{coefficient}e-24")
        data["models"]["pe"].update(eps=amount, multiple=amount)
        data["models"]["ev_ebitda"].update(ebitda=Decimal("1e37"), multiple=Decimal(1))
        data["capital"].update(shares=Decimal(1), debt=Decimal("1e37"), excess_cash=Decimal("1e-24"),
                               other_assets=Decimal(0), other_claims=Decimal(0))
        rows = evaluate(data)["methods"]
        self.assertEqual(rows["pe"]["value_per_share"], Decimal(f"{coefficient ** 2}e-48"))
        self.assertEqual(rows["ev_ebitda"]["value_per_share"], Decimal("1e-24"))

    def test_missing_dates_block_only_affected_models(self):
        for field, blocked in (("capital_as_of", ["dcf", "ev_ebitda"]), ("discount_origin", ["dcf"]),
                               ("first_flow_date", ["dcf"])):
            data = models()
            del (data if field in data else data["models"]["dcf"])[field]
            result = evaluate(data)
            self.assertTrue(is_partial(result))
            self.assertCountEqual(result["blocked_methods"], blocked)
            self.assertIsNone(result["range_per_share"])
            self.assertIn("missing_" + field, result["methods"]["dcf"]["comparison_reasons"])
            self.assertNotIn("implied_terminal_nopat", result["methods"]["dcf"])
            self.assertIn("implied_eps", result["methods"]["pe"])

    def test_misaligned_dates_and_impossible_capital(self):
        for updates in ({"capital_as_of": ORIGIN}, {"price_as_of": "2025-11-01"},
                        {"share_basis": {"as_of": ORIGIN, "basis": "旧口径"}}):
            with self.assertRaises(ValueError):
                evaluate(dict(models(), **updates))
        data = models()
        data["capital"]["cash"] = Decimal(100)
        with self.assertRaises(ValueError):
            evaluate(data)
        data = models()
        data["models"]["dcf"]["first_flow_date"] = "2026-09-30"
        with self.assertRaises(ValueError):
            evaluate(data)

    def test_alignment_reprices_operating_assets_without_discounting_bridge(self):
        data = models()
        data["capital_as_of"] = ORIGIN
        data["models"]["dcf"].update(discount_origin=ORIGIN, first_flow_date="2025-12-31")
        base = evaluate(data)
        self.assertCountEqual(base["blocked_methods"], ["ev_ebitda", "dcf"])
        data["alignment"] = ALIGNMENT
        aligned = evaluate(data)
        self.assertFalse(is_partial(aligned))
        dcf = aligned["methods"]["dcf"]
        self.assertEqual(dcf["first_period_years"], Decimal(61) / 365)
        factor = Decimal("1.085") ** (1 - Decimal(61) / 365)
        expected = base["methods"]["dcf"]["operating_value"] * factor
        self.assertAlmostEqual(dcf["common_equity_residual"], expected - 100, places=40)
        data["models"]["dcf"]["terminal_nopat"] = dcf["implied_terminal_nopat"]
        self.assertAlmostEqual(evaluate(data)["methods"]["dcf"]["value_per_share"], 20, places=40)
        dividend = dict(split(), type="dividend", currency="USD", cash_per_share=Decimal("0.4"))
        del dividend["shares_after_per_before"]
        with self.assertRaises(ValueError):
            evaluate(dict(data, corporate_actions=[dividend]))

    def test_inapplicable_models_and_nonpositive_residual(self):
        data = models()
        data["issuer_type"] = "financial"
        data["models"]["pe"]["eps"] = Decimal(-1)
        result = evaluate(data)
        self.assertTrue(is_partial(result))
        self.assertEqual(result["range_per_share"], [16, 18])
        for name in ("ev_ebitda", "dcf", "pe"):
            self.assertIn("excluded", result["methods"][name])
        with self.assertRaises(ValueError):
            evaluate(dict(data, models={"pe": data["models"]["pe"]}))
        data = scenarios()
        data["debt"] = Decimal(9000)
        row = evaluate(data)["scenarios"]["基准"]
        self.assertIsNone(row["value_per_share"])
        self.assertNotIn("implied_terminal_nopat", row)

    def test_split_preserves_enterprise_totals_restates_per_share_once(self):
        data = models()
        base = evaluate(data)
        data["share_basis"].update(as_of=ORIGIN, actions_through=DAY)
        data["corporate_actions"] = [split()]
        original = deepcopy(data)
        result = evaluate(data)
        self.assertEqual(data, original)
        self.assertEqual(result["capital"]["shares"], 200)
        self.assertEqual(result["share_reconciliation"]["status"], "adjusted")
        for name, row in result["methods"].items():
            self.assertAlmostEqual(row["value_per_share"], base["methods"][name]["value_per_share"] / 2, places=40)
        self.assertEqual(result["methods"]["dcf"]["operating_value"], base["methods"]["dcf"]["operating_value"])
        data["share_basis"]["as_of"] = DAY
        self.assertEqual(evaluate(data)["capital"]["shares"], 100)

    def test_incomplete_split_window_or_missing_anchor_prevents_comparison(self):
        data = models()
        data["share_basis"]["as_of"] = ORIGIN
        data["corporate_actions"] = [split()]
        for status in ("incomplete_window", "unconfirmed"):
            result = evaluate(data)
            self.assertTrue(is_partial(result))
            self.assertEqual(result["share_reconciliation"]["status"], status)
            self.assertCountEqual(result["blocked_methods"], data["models"])
            self.assertIsNone(result["range_per_share"])
            data.pop("share_basis", None)

    def test_unknown_duplicate_and_malformed_actions(self):
        for actions in ([split(), split()], [dict(split(), is_complete=False)], [dict(split(), type="rights")],
                        [dict(split(), shares_after_per_before=True)], [dict(split(), security_id="US:OTHER")],
                        [dict(split(), available_on="2026-01-01")], [dict(split(), cash_per_share=Decimal(1))]):
            with self.subTest(actions=actions), self.assertRaises(ValueError):
                evaluate(dict(models(), corporate_actions=actions))
