"""Arithmetic, argument validation and recovery after failures."""

import unittest
from decimal import Decimal, Inexact, localcontext

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from kora_mcp.tools.calculator import _calculate


class CalculatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tools = local.discover()["tools"]

    async def test_arithmetic(self):
        for expression, precision, expected in (
            ("(2+3)*-2", 2, "-10.00"), ("1/3*3", 18, "1.000000000000000000"),
            ("1.005", 2, "1.01"), ("-2.5", 0, "-3"), ("-.1+ .1", 1, "0.0"),
            ("1-2-3", 3, "-4.000"), ("1+4/2*2", 0, "5"),
        ):
            args = {"expression": expression, "precision": precision}
            result = numbers.loads(await adapters.execute(self.tools["calculator"], args))
            self.assertEqual(result, {"value": expected, "precision": precision})

    def test_decimal_rounding_is_independent_of_context(self):
        with localcontext() as ctx:
            ctx.prec = 2
            ctx.traps[Inexact] = True
            for expression, expected in (
                ("1/3*3", "1.00"), ("1/3*3+0.005", "1.01"), ("-1/8", "-0.13"),
                ("-0.00001", "0.00"), ("999999999999999999.995", "1000000000000000000.00"),
            ):
                value = _calculate(expression, 2)
                self.assertIs(type(value), Decimal)
                self.assertEqual(format(value, "f"), expected)

    async def test_invalid_arguments(self):
        cases = [
            {}, {"expression": 1}, {"expression": "2", "precision": True},
            {"expression": "2", "precision": -1}, {"expression": "2", "precision": 19},
            {"expression": "3", "other": "hidden"},
        ]
        cases.extend({"expression": x} for x in (
            "2**3", "(2", "", " ", "1/0", "func()", "1e5", "1 2", "x", "9" * 513, "-" * 40 + "1"
        ))
        for arguments in cases:
            with self.subTest(arguments=arguments), self.assertRaises(ToolError) as caught:
                await adapters.execute(self.tools["calculator"], arguments)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
            self.assertNotIn("hidden", caught.exception.message)

    async def test_calculator_recovers_after_division_by_zero(self):
        route = self.tools["calculator"]
        result = numbers.loads(await adapters.execute(route, {"expression": "(2 + 3) * 4", "precision": 0}))
        self.assertEqual(result, {"value": "20", "precision": 0})
        with self.assertRaises(ToolError) as caught:
            await adapters.execute(route, {"expression": "1 / 0"})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("除数为零", caught.exception.message)
        result = numbers.loads(await adapters.execute(route, {"expression": "1 / 8", "precision": 3}))
        self.assertEqual(result, {"value": "0.125", "precision": 3})
