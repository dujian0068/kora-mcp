"""Provider-specific scope validation, without any live OAuth credentials."""

import unittest

from kora_mcp.adapters.mcp.oauth import _granted_scopes
from kora_mcp.adapters.mcp.profiles import PROFILES
from kora_mcp.core.errors import GatewayError

FUTU = PROFILES["futu"].endpoint
QUOTE = ["quote:read"]
ACCOUNT = "accid:1234567890123456789"


class OAuthScopeTests(unittest.TestCase):
    def assert_denied(self, endpoint, expected, raw, refreshing=False):
        with self.assertRaises(GatewayError) as problem:
            _granted_scopes(endpoint, expected, raw, refreshing=refreshing)
        self.assertEqual((problem.exception.status, problem.exception.code), (422, "FORBIDDEN"))
        self.assertNotIn(ACCOUNT, problem.exception.message)

    def test_exact_quote_or_one_futu_account_in_either_order(self):
        for raw in ("quote:read", "quote:read " + ACCOUNT, ACCOUNT + " quote:read"):
            self.assertEqual(_granted_scopes(FUTU, QUOTE, raw, refreshing=False), raw.split())

    def test_no_implicit_grants_for_other_providers_or_other_requests(self):
        for endpoint in ("https://data.example.test/mcp", "https://mcp.futunn.com/other",
                         "https://example.org/mcp"):
            self.assert_denied(endpoint, QUOTE, "quote:read " + ACCOUNT)
        self.assert_denied(FUTU, ["trade:read"], "trade:read " + ACCOUNT)
        self.assert_denied(FUTU, ["quote:read", "trade:read"], "quote:read " + ACCOUNT)
        self.assertEqual(_granted_scopes("https://example.org/mcp", ["a", "b"], "a", refreshing=False), ["a"])

    def test_malformed_or_expanded_grants_do_not_echo_scope_data(self):
        for suffix in ("*", "0", "-1", "1.0", "1e12", "1,2", "123:456", "１", "9" * 21, ""):
            self.assert_denied(FUTU, QUOTE, "quote:read accid:" + suffix)
        for raw in (None, [], ["quote:read", ACCOUNT], "", ACCOUNT, "quote:read " + ACCOUNT + " trade:write",
                    "quote:read " + ACCOUNT + " " + ACCOUNT, "quote:read " * 17):
            self.assert_denied(FUTU, QUOTE, raw)

    def test_explicit_refresh_cannot_drop_swap_or_add_an_account_or_grant(self):
        pinned = [*QUOTE, ACCOUNT]
        for raw in ("quote:read", ACCOUNT, "quote:read accid:*", "quote:read accid:234567",
                    "trade:read " + ACCOUNT, "quote:read quote:write " + ACCOUNT):
            self.assert_denied(FUTU, pinned, raw, refreshing=True)
        self.assert_denied(FUTU, QUOTE, "quote:read " + ACCOUNT, refreshing=True)
