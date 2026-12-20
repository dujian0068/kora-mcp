"""Exact matching for adjacent PostgreSQL numeric values and extremely small amounts."""

import json
import os
import unittest
from decimal import Decimal
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from kora_mcp.adapters import database
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from tests.support.gateway import offline_environment
from tests.support.management import TEST_DSN


@unittest.skipUnless(TEST_DSN, "requires a disposable test database")
class RegistryNumbers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment())
        db = await psycopg.AsyncConnection.connect(TEST_DSN, autocommit=True)
        self.addAsyncCleanup(db.close)
        info = db.info
        options = info.get_parameters()
        options.update(host=info.host, user=info.user, dbname=info.dbname, port=info.port)
        if info.password:
            options["password"] = info.password
        for name in ["service", "passfile"]:
            options.pop(name, None)
        for key in ["PGSERVICE", "PGPASSFILE", "PGPASSWORD", "PGHOSTADDR", "PGPORT"]:
            os.environ.pop(key, None)
        name = "review_" + uuid4().hex
        namespace = sql.Identifier(name)
        await db.execute(sql.SQL("CREATE SCHEMA {}").format(namespace))
        self.addAsyncCleanup(db.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(namespace))
        table = sql.Identifier(name, "prices")
        await db.execute(sql.SQL("CREATE TABLE {} (label text, amount numeric, approx real)").format(table))
        await db.execute(
            sql.SQL("""INSERT INTO {} (label, amount) VALUES
            ('a',9007199254740993.000000000000000001), ('b',9007199254740993.000000000000000002),
            ('tiny',1e-400),('zero',0),('negative',-1e-400)""").format(table)
        )
        lookup = {"schema": name, "table": "prices", "columns": ["label", "amount"], "filters": ["amount"]}
        binding = {
            "endpoint_ref": "env:REVIEW_DSN",
            "queries": {"lookup": lookup, "unsupported": lookup | {"columns": ["approx"], "filters": []}},
            "max_rows": 10,
            "timeout_ms": 3000,
        }
        os.environ.update(
            REVIEW_DSN=make_conninfo(**options), MCP_DATABASE_BINDINGS=json.dumps({"review": binding})
        )
        self.policy = database.policy("review", "env:REVIEW_DSN")
        self.target = database.DatabaseTarget(query_id="lookup", max_rows=2, params={"amount": "p"})
        self.schema = {"type": "object", "properties": {"p": {"type": "string"}}, "required": ["p"]}

    async def test_exact_string_selection_on_both_sides_of_zero(self):
        for label, given in [
            ("a", "9007199254740993.000000000000000001"),
            ("b", "9007199254740993.000000000000000002"),
            ("tiny", "1e-400"),
            ("negative", "-1e-400"),
            ("zero", "0"),
        ]:
            result = numbers.loads(await database.invoke(self.policy, self.target, {"p": given}, self.schema))
            self.assertEqual(result["row_count"], 1)
            name, raw = result["rows"][0]
            self.assertEqual(name, label)
            self.assertIs(type(raw), str)
            self.assertEqual(Decimal(raw), Decimal(given))

    async def test_disallow_float_column_and_nonstring_price(self):
        catalog = await database.catalog(self.policy)
        self.assertEqual(
            {q["query_id"]: q["available"] for q in catalog["queries"]},
            {"lookup": True, "unsupported": False},
        )
        for number in [Decimal("1e-400"), 0.25, 0, False]:
            with self.assertRaises(ToolError) as rejected:
                await database.invoke(self.policy, self.target, {"p": number}, self.schema)
            self.assertEqual(rejected.exception.code, "INVALID_ARGUMENT")
