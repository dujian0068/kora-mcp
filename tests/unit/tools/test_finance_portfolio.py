"""Portfolio accounting, shock coverage and exact currency reconciliation."""

import unittest
from decimal import Decimal as D

from kora_mcp.tools.finance.portfolio import analyze


def sample():
    return {
        "cash": D(35000), "positions": {"甲": D(35000), "乙": D(30000)},
        "changes": {"甲": D(15000), "乙": D(-5000)},
        "scenarios": {"需求回落": {"甲": D("-0.30"), "乙": D("-0.10")}},
        "limits": {"min_cash": D(30000), "max_weight": D("0.40"), "max_loss": D(15000)},
    }


def fx_sample():
    return {
        "cash": D(770), "positions": {"US:DEMO": D(700)},
        "cash_details": {"base_currency": "CNY", "balances": {"USD": D(100), "CNY": D(70)},
                         "fx_rates": {"USD": D(7)}},
        "scenarios": {"down": {"US:DEMO": D(0)}}, "cash_fx_shocks": {"down": {"USD": D("-0.1")}},
    }


class PortfolioTests(unittest.TestCase):
    def test_same_wealth_and_limit_breaches(self):
        result = analyze(sample())
        self.assertEqual(result["before"]["nav"], result["after"]["nav"])
        self.assertEqual(result["before"]["breaches"], {})
        self.assertEqual(result["before"]["scenarios"]["需求回落"]["loss"], 13500)
        self.assertEqual(result["after"]["breaches"], {
            "min_cash": 5000, "max_weight": {"甲": D("0.1")}, "max_loss": {"需求回落": 2500},
        })

    def test_fee_affects_cash_nav_and_loss_once(self):
        data = dict(sample(), changes={"甲": D(5000), "乙": D(-5000)}, trade_cost=D(100))
        result = analyze(data)
        after = result["after"]
        self.assertEqual((after["cash"], after["nav"], after["trade_cost"]), (34900, 99900, 100))
        self.assertNotIn("trade_cost", result["before"])
        self.assertEqual(after["weights"]["甲"], D(40000) / D(99900))
        row = after["scenarios"]["需求回落"]
        self.assertEqual(sum(row["pnl_by_position"].values()), -14500)
        self.assertEqual((row["pnl"], row["budget_left"], row["loss_fraction"]), (-14600, 400, D("0.146")))

    def test_shocks_cover_positions_before_and_after_switch(self):
        data = {"cash": D(50), "positions": {"A": D(50)}, "changes": {"A": D(-50), "B": D(50)},
                "scenarios": {"shock": {"A": D(-1), "B": D("0.1")}}}
        result = analyze(data)
        self.assertEqual(result["before"]["scenarios"]["shock"]["loss"], 50)
        self.assertEqual(result["after"]["scenarios"]["shock"]["pnl_by_position"], {"B": D(5)})
        for symbols in ({"A"}, {"B"}, {"A", "B", "C"}):
            with self.subTest(symbols=symbols), self.assertRaises(ValueError):
                analyze(dict(data, scenarios={"shock": dict.fromkeys(symbols, D(0))}))

    def test_hk_aliases_share_weights_free_labels_remain_distinct(self):
        data = {"cash": D(60), "positions": {"hk:700": D(30), "Abc": D(5), "abc": D(5)},
                "changes": {"HK:00700": D(30)}, "limits": {"max_weight": D("0.4")},
                "scenarios": {"跌": {"HK:700": D("-0.1"), "Abc": D(0), "abc": D(0)}}}
        after = analyze(data)["after"]
        self.assertEqual(after["weights"], {"HK:00700": D("0.6"), "Abc": D("0.05"), "abc": D("0.05")})
        self.assertEqual(after["breaches"]["max_weight"], {"HK:00700": D("0.2")})
        duplicate = dict.fromkeys(["hk:700", "HK:00700"], D(1))
        for change in (dict(positions=duplicate), dict(changes=duplicate), dict(scenarios={"跌": duplicate})):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "重复"):
                analyze(dict(data, **change))

    def test_invalid_trades_and_limits(self):
        for change in (
            dict(changes={"甲": D(-35001)}), dict(changes={"甲": D(35001)}),
            dict(changes={"甲": D(0)}, trade_cost=D(1)), dict(trade_cost=D(-1)),
            dict(limits={"max_weight": D("1.01")}), dict(scenarios={}),
            dict(scenarios={"跌": {"甲": D(-30), "乙": D(0)}}),
            dict(cash_after={"CNY": D(25000)}), dict(cash_fx_shocks={"需求回落": {}}),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                analyze(dict(sample(), **change))
        with self.assertRaises(ValueError):
            analyze({"positions": {}, "cash": D(0)})

    def test_locked_cash_contributes_to_nav_and_fx_pnl_only(self):
        data = fx_sample()
        data["cash_details"].update(as_of="2025-03-03", available_on={"USD": "2025-03-04"})
        data["limits"] = {"min_cash": D(80), "max_loss": D(100)}
        data["scenarios"]["down"]["US:DEMO"] = D("-0.1")
        before = analyze(data)["before"]
        self.assertEqual((before["nav"], before["available_cash"]), (1470, 70))
        row = before["scenarios"]["down"]
        self.assertEqual((row["pnl"], row["cash_fx_pnl"], row["available_cash_after_shock"]), (-140, -70, 70))
        self.assertEqual(before["breaches"]["max_loss"], {"down": 40})
        data["cash_details"]["as_of"] = "2025-03-04"
        settled = analyze(data)["before"]
        self.assertEqual(settled["available_cash"], 770)
        self.assertEqual(settled["scenarios"]["down"]["available_cash_after_shock"], 700)

    def test_after_trade_fx_mix_and_settlement(self):
        data = dict(fx_sample(), trade_cost=D(5), changes={"US:DEMO": D(350)},
                    cash_after={"USD": D(50), "CNY": D(65)})
        after = analyze(data)["after"]
        self.assertEqual(after["cash_values"], {"USD": 350, "CNY": 65})
        self.assertEqual(after["scenarios"]["down"]["loss"], 40)
        data["cash_details"].update(as_of="2025-03-03", available_on={"USD": "2025-03-04"})
        with self.assertRaises(ValueError):
            analyze(data)
        del data["cash_after"]
        with self.assertRaises(ValueError):
            analyze(data)

    def test_fx_dates_codes_and_shocks_are_reconciled(self):
        data = fx_sample()
        for update in (dict(fx_rates={}), dict(fx_rates={"USD": D(7), "CNY": D(2)}),
                       dict(available_on={"CNY": "2025-01-01"}), dict(as_of="2025-02-29"),
                       dict(as_of="2024-02-29", available_on={"EUR": "2024-03-01"})):
            with self.subTest(update=update), self.assertRaises(ValueError):
                analyze(dict(data, cash_details={**data["cash_details"], **update}))
        for shocks in ({}, {"down": {}}, {"up": {"USD": D(0)}}, {"down": {"USD": D("-1.01")}},
                       {"down": {"USD": D(0), "CNY": D(0)}}):
            with self.subTest(shocks=shocks), self.assertRaises(ValueError):
                analyze(dict(data, cash_fx_shocks=shocks))

    def test_exact_reconciliation_at_opposite_ends_of_the_input_range(self):
        amount = D("1e37")
        data = {"cash": amount, "positions": {}, "cash_details": {
            "base_currency": "CNY", "balances": {"CNY": amount}, "fx_rates": {"USD": D(1)},
        }}
        self.assertEqual(analyze(data)["before"]["cash_weight"], 1)
        data["cash_details"]["balances"]["USD"] = D("1e-24")
        with self.assertRaises(ValueError):
            analyze(data)
        data["cash"] = D("9007199254740993.00000100")
        data["cash_details"]["balances"] = {"CNY": D("9007199254740993.00000101")}
        with self.assertRaises(ValueError):
            analyze(data)
