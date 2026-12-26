"""Window alignment, risk metrics and turnover capacity for the local market calculator."""

import unittest
from datetime import date, timedelta
from decimal import Decimal, localcontext

from kora_mcp.tools.finance.market import analyze


def market_data(size=25):
    start = date(2025, 1, 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range(size)]
    rows = [{"date": day, "stock": Decimal(100), "benchmark": Decimal(100),
             "amount": Decimal(2_000_000 if i < 20 else 4_000_000)} for i, day in enumerate(days)]
    return {
        "as_of": days[-1], "currency": "CNY", "basis": "price", "rows": rows, "calendar": days,
        "order_value": Decimal(225_000), "participation_rate": Decimal("0.05"), "sessions_per_year": Decimal(242),
    }


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(localcontext()).prec = 50

    def test_paired_returns_peak_trough_and_disjoint_amount_windows(self):
        data = market_data()
        rows = data["rows"]
        rows[5]["stock"], rows[9]["stock"], rows[-1]["stock"] = map(Decimal, (120, 90, 110))
        rows[-1]["benchmark"] = Decimal(105)
        result = analyze(data)
        self.assertEqual(result["notes"], [])
        self.assertNotIn("rows", result)
        self.assertNotIn("calendar", result)
        self.assertEqual(result["observations"], 25)
        stock = result["stock"]
        self.assertEqual(stock["interval_return"], Decimal("0.1"))
        self.assertEqual(result["benchmark"]["interval_return"], Decimal("0.05"))
        self.assertEqual(result["return_gap_pp"], 5)
        self.assertEqual(stock["max_drawdown"], Decimal("0.25"))
        self.assertEqual((stock["peak"], stock["trough"]), (rows[5]["date"], rows[9]["date"]))
        self.assertIsNone(result["benchmark"]["peak"])
        self.assertEqual(stock["sma20"], 101)
        self.assertEqual(stock["vs_sma20"], Decimal(9) / 101)
        self.assertEqual(stock["annualized_volatility"], stock["daily_volatility"] * Decimal(242).sqrt())
        self.assertEqual(result["liquidity"], {
            "amount_ratio_5_vs_prior_20": Decimal(2), "median_amount_20": Decimal(2_000_000),
            "estimated_sessions": 3,
        })

    def test_sample_volatility_and_window_thresholds(self):
        data = market_data(3)
        for row, value in zip(data["rows"], (100, 90, 108)):
            row["stock"] = Decimal(value)
        stock = analyze(data)["stock"]
        self.assertEqual(stock["max_drawdown"], Decimal("0.1"))
        self.assertEqual(stock["daily_volatility"], Decimal("0.045").sqrt())
        self.assertIsNone(analyze(market_data(2))["stock"]["daily_volatility"])
        self.assertIsNone(analyze(market_data(19))["stock"]["sma20"])
        at_twenty = analyze(market_data(20))
        self.assertEqual(at_twenty["stock"]["sma20"], 100)
        self.assertEqual(at_twenty["liquidity"]["estimated_sessions"], 3)
        self.assertIsNone(at_twenty["stock"]["annualized_volatility"])
        self.assertEqual(analyze(market_data(21))["stock"]["annualized_volatility"], 0)
        self.assertIsNone(analyze(market_data(24))["liquidity"]["amount_ratio_5_vs_prior_20"])

    def test_unprovided_assumptions_skip_only_dependent_results(self):
        data = market_data()
        for key in ("order_value", "participation_rate", "sessions_per_year"):
            del data[key]
        output = analyze(data)
        self.assertFalse(output["notes"])
        self.assertIsNone(output["stock"]["annualized_volatility"])
        self.assertIsNone(output["liquidity"]["estimated_sessions"])
        del data["calendar"]
        data["as_of"] = "2025-01-31"
        notes = analyze(data)["notes"]
        self.assertTrue(any("交易日历" in note for note in notes))
        self.assertTrue(any("截止日" in note for note in notes))

    def test_missing_and_zero_turnover_do_not_create_executable_capacity(self):
        data = market_data()
        rows = data["rows"]
        del rows[0]["amount"]
        result = analyze(data)["liquidity"]
        self.assertIsNone(result["amount_ratio_5_vs_prior_20"])
        self.assertEqual(result["estimated_sessions"], 3)
        rows[-1]["amount"] = Decimal(0)
        self.assertIsNone(analyze(data)["liquidity"]["estimated_sessions"])
        del rows[-1]["amount"]
        self.assertIsNone(analyze(data)["liquidity"]["median_amount_20"])
        for row in rows:
            row["amount"] = Decimal(0)
        self.assertEqual(analyze(data)["liquidity"], {
            "amount_ratio_5_vs_prior_20": None, "median_amount_20": Decimal(0), "estimated_sessions": None,
        })

    def test_precision_without_rounding_capacity_down(self):
        data = market_data()
        data["order_value"] = Decimal(200_000)
        self.assertEqual(analyze(data)["liquidity"]["estimated_sessions"], 2)
        data["order_value"] = Decimal("200000.000000000000000000000001")
        self.assertEqual(analyze(data)["liquidity"]["estimated_sessions"], 3)
        for row in data["rows"]:
            row["amount"] = Decimal("3e-24")
        data.update(order_value=Decimal("1e37"), participation_rate=Decimal("1e-24"))
        self.assertEqual(analyze(data)["liquidity"]["estimated_sessions"], 10**85 // 3 + 1)

    def test_maximum_window_and_subcent_price_change(self):
        data = market_data(5000)
        data["rows"][-1]["stock"] = Decimal("100.000000000000000000000001")
        result = analyze(data)
        self.assertEqual(result["observations"], 5000)
        self.assertEqual(result["stock"]["interval_return"], Decimal("1e-26"))
        self.assertEqual(result["return_gap_pp"], Decimal("1e-24"))

    def test_nearly_equal_returns_do_not_hide_the_spread(self):
        data = market_data(2)
        n = 10**31
        first, last = data["rows"]
        first.update(stock=Decimal(n), benchmark=Decimal(n - 1))
        last.update(stock=Decimal(2 * n + 1), benchmark=Decimal(2 * n - 1))
        self.assertEqual(analyze(data)["return_gap_pp"], -100 / Decimal(n * (n - 1)))

    def test_invalid_alignment_amounts_and_capacity_inputs(self):
        data = market_data()
        rows = data["rows"]
        for changes in (
            {"as_of": rows[-2]["date"]}, {"calendar": data["calendar"][:-1]},
            {"rows": rows[::-1]}, {"rows": rows + [rows[-1]]}, {"rows": rows[:1]},
            {"basis": "other"}, {"currency": "cny"}, {"sessions_per_year": Decimal("2.5")},
            {"sessions_per_year": Decimal(367)},
            {"order_value": Decimal(0)}, {"participation_rate": Decimal("1.01")},
        ):
            with self.subTest(keys=tuple(changes)), self.assertRaises(ValueError):
                analyze({**data, **changes})
        for key, value in (("amount", Decimal(-1)), ("stock", Decimal(0)), ("benchmark", None),
                           ("stock", True), ("amount", Decimal("NaN")), ("stock", Decimal("Infinity"))):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                analyze({**data, "rows": [{**rows[0], key: value}, *rows[1:]]})
        for key in ("participation_rate", "order_value"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                analyze({k: v for k, v in data.items() if k != key})
