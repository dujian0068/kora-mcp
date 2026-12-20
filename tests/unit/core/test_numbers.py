"""Exact numeric semantics, independent of Python's decimal arithmetic context."""

import unittest
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import product

from kora_mcp.core import numbers, schema
from kora_mcp.core.config import json_equal


class NumberTests(unittest.TestCase):
    def test_integer_decimal_and_boolean_equality(self):
        boundary = 100000000000000000000000
        for a, b, equal in (
            (Decimal("1.00E+23"), boundary, True),
            (Decimal("1.00E+23"), 99999999999999991611392, False),
            (Decimal("0.0000000"), 0, True),
            (Decimal("0"), False, False),
            (Decimal("1.0"), True, False),
            (Decimal("1234567890.123456789"), Decimal("1234567890.1234567"), False),
        ):
            self.assertEqual(json_equal({"enum": [a]}, {"enum": [b]}), equal)
            self.assertEqual(json_equal({"enum": [b]}, {"enum": [a]}), equal)

    def test_multiple_of_rejects_binary_floats_even_for_zero(self):
        for value, step in ((0.0, 1), (0, 0.25), (0.25, Decimal("0.25")), (1, 0.25)):
            with self.subTest(value=value, step=step), self.assertRaises(ValueError):
                schema.is_multiple(value, step)

    def test_exact_multiples_match_a_rational_oracle_under_low_precision(self):
        values = numbers.loads('[0,1,-7,0.29,-0.2900,0.291,7,9007199254740993,1E-400,1E+120,'
                               '1234567890.123456789,1234567890.1234567,0.29000000000000000000000000001]')
        steps = numbers.loads('[2,2.0,0.07,0.01,7e-2,0.01000,1e-300,1e23,1234567890.123456789]')
        with localcontext() as context:
            context.prec = 3
            for value, step in product(values, steps):
                with self.subTest(value=value, step=step):
                    expected = (Fraction(value) / Fraction(step)).denominator == 1
                    self.assertEqual(schema.is_multiple(value, step), expected)

    def test_nested_dialect_and_ref_keep_decimal_rules_and_leave_literals_untouched(self):
        uri = "https://json-schema.org/draft/2020-12/schema"
        original = {"$schema": uri, "$defs": {"count": {
            "$schema": uri, "type": "integer", "multipleOf": Decimal("2.0"),
        }}, "properties": {"n": {"$ref": "#/$defs/count"}, "data": {"const": {"$schema": "literal"}}}}
        check = schema.validator(original)
        for value, valid in ((Decimal("2.0"), True), (Decimal("1e100000000"), True),
                             (Decimal("1e-100000000"), False), (9007199254740993, False), (True, False)):
            self.assertEqual(check.is_valid({"n": value, "data": {"$schema": "literal"}}), valid)
        self.assertFalse(check.is_valid({"n": 2, "data": {}}))
        self.assertEqual(original["$defs"]["count"]["$schema"], uri)

    def test_integral_decimal_count_keywords_remain_valid(self):
        spec = numbers.loads('{"type":"array","maxItems":2.0,"items":{"type":"integer"}}')
        schema.check_schema(spec)
        check = schema.validator(spec)
        self.assertTrue(check.is_valid([Decimal("1.0"), 2]))
        self.assertFalse(check.is_valid([1, 2, 3]))
        self.assertFalse(check.is_valid([Decimal("1.000000000000000001")]))
