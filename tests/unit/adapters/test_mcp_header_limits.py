"""Exact wire limits for a managed MCP connection's additional HTTP headers."""

import unittest

from kora_mcp.adapters.mcp.headers import validated_headers


class HeaderLimits(unittest.TestCase):
    def test_header_count_and_name_lengths(self):
        fields = {f"X-Example-{i}": "value" for i in range(15)}
        fields["0" + "a" * 63] = "1"
        self.assertEqual(validated_headers(fields, "bearer"), fields)
        for invalid in ({}, {**fields, "X-Extra": "1"}, {"a" * 65: "v"}):
            with self.subTest(count=len(invalid)), self.assertRaises(ValueError):
                validated_headers(invalid, "bearer")

    def test_total_includes_colon_space_and_crlf_per_line(self):
        # Two one-byte names, two four-byte delimiters, and 8182 bytes of values.
        fields = {"A": "a" * 4096, "B": "b" * 4086}
        wire = "".join(f"{key}: {value}\r\n" for key, value in fields.items())
        self.assertEqual(len(wire.encode("ascii")), 8192)
        self.assertEqual(validated_headers(fields, "oauth2"), fields)
        with self.assertRaises(ValueError):
            validated_headers({**fields, "B": fields["B"] + "b"}, "oauth2")

    def test_values_preserve_interior_spaces(self):
        value = "! one  two ~"
        self.assertEqual(validated_headers({"X-Tenant": value}, "bearer")["X-Tenant"], value)
        for invalid in ("", " " + value, value + " ", value + "\t", value + "\x7f", "a" * 4097):
            with self.subTest(length=len(invalid)), self.assertRaises(ValueError):
                validated_headers({"X-Tenant": invalid}, "bearer")

    def test_normalization_only_affects_comparison(self):
        field = {"X.Api_Key": "second-layer"}
        self.assertEqual(validated_headers(dict(field), "bearer"), field)
        with self.assertRaises(ValueError):
            validated_headers(field, "api_key")
        with self.assertRaises(ValueError):
            validated_headers({**field, "x-api-key": "another"}, "bearer")
