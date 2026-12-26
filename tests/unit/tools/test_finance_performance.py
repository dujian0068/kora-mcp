"""Time-weighted and money-weighted performance with external cash flows."""

import unittest
from datetime import date, timedelta
from decimal import Decimal as D
from decimal import localcontext

from kora_mcp.tools.finance.performance import analyze


def period(day, closing, flow=0, benchmark=None):
    row = {"date": day, "before_flow": D(closing), "flow": D(flow)}
    if benchmark is not None:
        row["benchmark_return"] = D(benchmark)
    return row


def account(*periods, opening=100, start="2022-01-01"):
    return {"currency": "CNY", "start": start, "opening": D(opening), "periods": list(periods)}


class PerformanceTests(unittest.TestCase):
    def test_investment_loss_and_positive_time_weighted_return(self):
        data = account(period("2023-01-01", 12000, 12000, "0.02"), period("2024-01-01", 21600, 0, "0.02"),
                       opening=10000)
        result = analyze(data)
        self.assertEqual(result["net_flow"], 12000)
        self.assertEqual(result["investment_pnl"], -400)
        self.assertEqual(result["period_returns"], [D("0.2"), D("-0.1")])
        self.assertEqual(result["twr"], D("0.08"))
        self.assertEqual(result["excess_pp"], D("3.96"))
        self.assertEqual(result["benchmark_ending"], 22644)
        self.assertEqual(result["wealth_difference"], -1044)
        factor = 1 + result["annualized_mwr"]
        self.assertLess(abs(10000 * factor**2 + 12000 * factor - 21600), D("1e-21"))

    def test_withdrawal_that_benchmark_cannot_afford(self):
        result = analyze(account(period("2023-01-01", 110, -90, "-0.2"), period("2024-01-01", 22, 0, "0.1")))
        self.assertEqual(result["investment_pnl"], 12)
        self.assertEqual(result["twr"], D("0.21"))
        self.assertEqual(result["annualized_mwr"], D("0.1"))
        self.assertEqual(result["benchmark_twr"], D("-0.12"))
        self.assertIsNone(result["benchmark_ending"])
        self.assertIsNone(result["wealth_difference"])
        self.assertIn("benchmark_note", result)

    def test_partial_results_instead_of_unsupported_annualization(self):
        cases = [
            (account(period("2022-12-31", 101)), "不足一年"),
            (account(period("2022-02-01", 101, -30), period("2022-07-01", 71, 50),
                     period("2023-01-01", 121)), "多次变号"),
            (account(period("2023-01-01", 0)), "缺少正回款"),
            (account(period("2023-01-01", "1e37")), "超出数值求解范围"),
        ]
        for data, explanation in cases:
            with self.subTest(reason=explanation):
                result = analyze(data)
                self.assertIsNone(result["annualized_mwr"])
                self.assertIn(explanation, result["mwr_note"])
                self.assertIn("twr", result)
                self.assertNotIn("benchmark_twr", result)

    def test_no_flows_uses_elapsed_days_including_leap_day(self):
        result = analyze(account(period("2025-01-01", 121), start="2024-01-01"))
        self.assertEqual(result["twr"], D("0.21"))
        expected = D("1.21") ** (D(365) / 366) - 1
        self.assertLess(abs(expected - result["annualized_mwr"]), D("1e-26"))
        one_year = analyze(account(period("2023-01-01", 121)))
        self.assertEqual(one_year["annualized_mwr"], D("0.21"))

    def test_maximum_periods_and_irregular_deposits(self):
        start = date(2020, 1, 1)
        periods = [period((start + timedelta(days=i * (i + 1) // 2)).isoformat(),
                          i + 99, 1 if i < 1000 else 0) for i in range(1, 1001)]
        data = account(*periods, start=start.isoformat())
        data["periods"][-1]["before_flow"] += D(1)
        result = analyze(data)
        self.assertEqual(result["investment_pnl"], 1)
        self.assertEqual(len(result["period_returns"]), 1000)
        self.assertGreater(result["annualized_mwr"], 0)
        self.assertLess(result["annualized_mwr"], result["twr"])
        data["periods"].append(period("4000-01-01", 1100))
        with self.assertRaises(ValueError):
            analyze(data)

    def test_tiny_deposit_is_not_lost_next_to_large_balance(self):
        data = account(period("2023-01-01", "1e37", "1e-24"), period("2024-01-01", "1e37"), opening="1e37")
        with localcontext(prec=50):
            result = analyze(data)
        self.assertEqual(result["investment_pnl"], D("-1e-24"))
        self.assertLess(result["period_returns"][1], 0)
        self.assertLess(result["twr"], 0)
        self.assertLess(result["annualized_mwr"], 0)

    def test_invalid_dates_flows_and_benchmark_coverage(self):
        last = period("2024-01-01", 200)
        for data in [
            account(last, opening=0), account(), account(period("2022-01-01", 100)),
            account(period("2022-02-30", 100)), account(last, last),
            account(period("2023-01-01", -1), last), account(period("2023-01-01", 100, -100), last),
            account(period("2023-01-01", 100, 1)), account(period("2023-01-01", 120, 20, "0.05"), last),
            account(period("2023-01-01", 120, 20), period("2024-01-01", 200, 0, "0.01")),
            account(period("2023-01-01", 120, 0, "-1.01")),
        ]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                analyze(data)
