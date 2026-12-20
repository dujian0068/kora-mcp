"""Registry connection and invalid input behavior without PostgreSQL."""

import unittest

from kora_mcp.core.errors import GatewayError
from kora_mcp_store.store import Store


class OfflineTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_or_malformed_dsn(self):
        for dsn in ("", "invalid-dsn-do-not-log"):
            store = Store(dsn)
            self.assertFalse(store.configured)
            await store.open()
            self.addAsyncCleanup(store.close)
            self.assertFalse(await store.ready())
            with self.assertRaises(GatewayError) as failure:
                await store.resolve(["example"])
            self.assertEqual(failure.exception.status, 503)
            self.assertNotIn("do-not-log", str(failure.exception))

    async def test_invalid_import_is_rejected_before_writing(self):
        for data in ({"tools": []}, {"unexpected": {}}, {"tools": {"server_status": {}}}):
            with self.assertRaises(GatewayError) as failure:
                await Store("").import_config(data)
            self.assertEqual(failure.exception.status, 422)

