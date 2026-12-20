"""Business database adapter tests using only a uniquely named disposable schema."""

import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from kora_mcp.adapters import database
from kora_mcp.adapters.database.connection import connection
from kora_mcp.adapters.database.query import _select
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from tests.support.gateway import offline_environment

_DSN = os.getenv("MCP_TEST_DATABASE_URL")


def inputs(**fields):
    return {"type": "object", "required": list(fields), "additionalProperties": False,
            "properties": {key: {"type": kind} for key, kind in fields.items()}}


_ITEM = inputs(item="string")


@unittest.skipUnless(_DSN, "Set MCP_TEST_DATABASE_URL to run PostgreSQL query tests")
class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.schema = "stock_" + uuid4().hex
        self.table = sql.Identifier(self.schema, "inventory")
        self.query = {"schema": self.schema, "table": "inventory",
                      "columns": ["sku", "warehouse", "quantity"], "filters": ["sku"]}
        self.binding = {"endpoint_ref": "env:TEST_INVENTORY", "max_rows": 3, "timeout_ms": 5000,
                        "queries": {"stock": self.query}}
        self.target = database.DatabaseTarget(query_id="stock", max_rows=2, params={"sku": "item"})
        self.enterContext(offline_environment())
        self.conn = await psycopg.AsyncConnection.connect(_DSN, autocommit=True)
        self.addAsyncCleanup(self.conn.close)
        # Test URLs may use libpq defaults. Give the adapter the exact
        # connection just established, independent of the host environment.
        info = self.conn.info
        settings = info.get_parameters()
        settings.update(host=info.host, port=info.port, user=info.user, dbname=info.dbname)
        if info.password:
            settings["password"] = info.password
        for key in ("service", "passfile"):
            settings.pop(key, None)
        for key in ("PGSERVICE", "PGPASSWORD", "PGPASSFILE", "PGHOSTADDR", "PGPORT"):
            os.environ.pop(key, None)
        os.environ["TEST_INVENTORY"] = make_conninfo(**settings)
        await self.conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addAsyncCleanup(self.conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        await self.conn.execute(sql.SQL("""
            CREATE TABLE {} (
                sku text, warehouse varchar(100), quantity integer, price numeric DEFAULT 3.141592653589793238,
                hidden text DEFAULT 'must-not-appear'
            )
        """).format(self.table))
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, warehouse, quantity) VALUES
            ('A', '北京', 1), ('A', '广州', 2), ('A', '深圳', 3), ('B', '西安', 4)
        """).format(self.table))

    def policy(self):
        os.environ["MCP_DATABASE_BINDINGS"] = json.dumps({"inventory": self.binding})
        return database.policy("inventory", "env:TEST_INVENTORY")

    async def test_read_only_truncated_results_and_bound_strings(self):
        policy = self.policy()
        text = await database.invoke(policy, self.target, {"item": "A"}, _ITEM)
        self.assertIs(type(text), str)
        result = numbers.loads(text)
        self.assertEqual(result["columns"], ["sku", "warehouse", "quantity"])
        self.assertEqual(len(result["rows"]), result["row_count"])
        self.assertEqual(result["row_count"], 2)
        self.assertTrue(result["truncated"])
        self.assertTrue(all(row[0] == "A" and len(row) == 3 for row in result["rows"]))
        self.assertNotIn("must-not-appear", str(result))
        full = self.target.model_copy(update={"max_rows": 3})
        exact = numbers.loads(await database.invoke(policy, full, {"item": "A"}, _ITEM))
        self.assertEqual(exact["row_count"], 3)
        self.assertFalse(exact["truncated"])
        empty = numbers.loads(await database.invoke(policy, full, {"item": "A' OR 1=1 --"}, _ITEM))
        self.assertEqual(empty["rows"], [])
        self.assertFalse(empty["truncated"])
        async with connection(policy) as conn:
            cur = await conn.execute("SHOW transaction_read_only")
            self.assertEqual(await cur.fetchone(), ("on",))
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                await conn.execute(sql.SQL("DELETE FROM {}").format(self.table))
        count = await self.conn.execute(sql.SQL("SELECT count(*) FROM {}").format(self.table))
        self.assertEqual(await count.fetchone(), (4,))

    async def test_catalog_and_execution_honor_same_projection_and_current_schema(self):
        self.binding["queries"]["missing"] = {**self.query, "table": "elsewhere"}
        info = await database.catalog(self.policy())
        self.assertEqual((info["max_rows"], info["timeout_ms"]), (3, 5000))
        stock, missing = info["queries"]
        self.assertTrue(stock["available"])
        self.assertEqual([c["name"] for c in stock["columns"]], self.query["columns"])
        self.assertEqual([c["type"] for c in stock["columns"]], ["text", "character varying", "integer"])
        self.assertNotIn("hidden", str(info))
        self.assertNotIn("price", str(info))
        self.assertFalse(missing["available"])
        self.assertTrue(all(c["type"] is None and not c["available"] for c in missing["columns"]))
        await self.conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN quantity").format(self.table))
        stock = (await database.catalog(self.policy()))["queries"][0]
        self.assertFalse(stock["available"])
        self.assertIsNone(stock["columns"][2]["type"])
        with self.assertRaises(ToolError) as error:
            await database.invoke(self.policy(), self.target, {"item": "B"}, _ITEM)
        self.assertEqual(error.exception.code, "UPSTREAM_ERROR")
        self.assertNotIn(self.schema, str(error.exception))

    async def test_missing_or_unapproved_target_cannot_read_a_different_table(self):
        policy = self.policy()
        other = self.target.model_copy(update={"query_id": "other"})
        with self.assertRaises(ToolError) as error:
            await database.invoke(policy, other, {"item": "A"}, _ITEM)
        self.assertEqual(error.exception.code, "TOOL_UNAVAILABLE")
        await self.conn.execute(
            sql.SQL("CREATE TABLE {} () INHERITS ({})").format(sql.Identifier(self.schema, "other"), self.table)
        )
        await self.conn.execute(
            sql.SQL("INSERT INTO {} (sku) VALUES ('other')").format(sql.Identifier(self.schema, "other"))
        )
        rows = numbers.loads(await database.invoke(policy, self.target, {"item": "other"}, _ITEM))
        self.assertEqual(rows["row_count"], 0)

    async def test_type_errors_are_generic_and_exact_numeric_values_survive(self):
        self.query["columns"].append("price")
        self.query["filters"] = ["quantity"]
        target = database.DatabaseTarget(query_id="stock", max_rows=2, params={"quantity": "count"})
        schema = inputs(count="integer")
        for value in ("1", False, 2 ** 100, 1.0, 1.5):
            with self.subTest(value=value), self.assertRaises(ToolError) as error:
                await database.invoke(self.policy(), target, {"count": value}, schema)
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        exact = numbers.loads(await database.invoke(self.policy(), target, {"count": 4}, schema))
        self.assertEqual(exact["rows"], [["B", "西安", 4, "3.141592653589793238"]])

    async def test_current_column_type_and_declared_type_must_both_match(self):
        self.query["filters"] = ["quantity"]
        target = database.DatabaseTarget(query_id="stock", max_rows=2, params={"quantity": "count"})
        for value in ("4", 4):
            with self.subTest(value=value), self.assertRaises(ToolError) as error:
                await database.invoke(self.policy(), target, {"count": value}, inputs(count="string"))
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    async def test_bigint_and_boolean_filters_keep_distinct_types_and_keys(self):
        await self.conn.execute(sql.SQL("ALTER TABLE {} ADD id bigint, ADD active boolean").format(self.table))
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, id, active) VALUES
            ('first', 9007199254740992, true), ('next', 9007199254740993, true),
            ('inactive', 9007199254740993, false)
        """).format(self.table))
        self.query.update(columns=["sku", "id", "active"], filters=["id", "active"])
        target = database.DatabaseTarget(query_id="stock", max_rows=2, params={"id": "key", "active": "active"})
        schema = inputs(key="integer", active="boolean")
        policy = self.policy()
        for active, label in ((True, "next"), (False, "inactive")):
            args = {"key": 9007199254740993, "active": active}
            exact = numbers.loads(await database.invoke(policy, target, args, schema))
            self.assertEqual(exact["rows"], [[label, args["key"], active]])
            self.assertIs(exact["rows"][0][2], active)

    async def test_approximate_columns_cannot_be_read_or_used_as_filters(self):
        await self.conn.execute(sql.SQL("ALTER TABLE {} ADD rate real, ADD weight double precision").format(self.table))
        for name in ("rate", "weight"):
            self.query["columns"] = ["sku", name]
            self.query["filters"] = ["sku"]
            item, = (await database.catalog(self.policy()))["queries"]
            self.assertFalse(item["available"])
            self.assertEqual(item["columns"][1], {"name": name, "type": None, "available": False})
            for field in ("sku", name):
                self.query["filters"] = [field]
                target = database.DatabaseTarget(query_id="stock", max_rows=2, params={field: "item"})
                with self.subTest(name=name, filter=field), self.assertRaises(ToolError) as error:
                    await database.invoke(self.policy(), target, {"item": "0"}, _ITEM)
                self.assertEqual(error.exception.code, "UPSTREAM_ERROR")

    async def test_decimal_text_does_not_round_to_the_column_scale(self):
        await self.conn.execute(sql.SQL("""
            ALTER TABLE {} ALTER COLUMN price TYPE numeric(20, 2)
        """).format(self.table))
        self.query["columns"] = ["sku", "price"]
        self.query["filters"] = ["price"]
        target = database.DatabaseTarget(query_id="stock", max_rows=2, params={"price": "item"})
        policy = self.policy()
        exact = numbers.loads(await database.invoke(policy, target, {"item": "3.140"}, _ITEM))
        self.assertEqual(exact["rows"][0][1], "3.14")
        for value in ("3.1400001", "3.1399999"):
            result = numbers.loads(await database.invoke(policy, target, {"item": value}, _ITEM))
            self.assertEqual(result["rows"], [])
        for value in ("", " ", " 3.14", "3.14\n", "3_14", "NaN", "Infinity", "-Infinity", "0x10",
                      "3e", "1e-16384", "1e131072", "3.14' OR true --"):
            with self.subTest(value=value), self.assertRaises(ToolError) as error:
                await database.invoke(policy, target, {"item": value}, _ITEM)
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    async def test_numeric_result_rejects_non_finite_prices_but_preserves_null_and_text(self):
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, warehouse, price) VALUES
            ('nan', 'ok', 'NaN'), ('positive', 'ok', 'Infinity'), ('negative', 'ok', '-Infinity'),
            ('missing', 'NaN', NULL), ('valid', 'Infinity', '23.400')
        """).format(self.table))
        self.query["columns"] = ["warehouse", "price", "sku"]
        policy = self.policy()
        for key in ("nan", "positive", "negative"):
            with self.subTest(key=key), self.assertRaises(ToolError) as error:
                await database.invoke(policy, self.target, {"item": key}, _ITEM)
            self.assertEqual(error.exception.code, "OUTPUT_INVALID")
        for key, expected in (("missing", ["NaN", None, "missing"]), ("valid", ["Infinity", "23.400", "valid"])):
            result = numbers.loads(await database.invoke(policy, self.target, {"item": key}, _ITEM))
            self.assertEqual(result["rows"], [expected])

    async def test_timestamp_filters_preserve_instants_and_microseconds_with_or_without_zone(self):
        await self.conn.execute(sql.SQL("ALTER TABLE {} ADD plain timestamp, ADD zoned timestamptz").format(self.table))
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, plain, zoned) VALUES
            ('utc', '2026-12-13 00:00:00', '2026-12-13 00:00:00Z'),
            ('other', '2026-12-13 08:00:00', '2026-12-13 08:00:00Z'),
            ('fine', '2026-12-13 00:00:00.000001', '2026-12-13 00:00:00.000001Z')
        """).format(self.table))
        for field in ("plain", "zoned"):
            self.query.update(columns=["sku", field], filters=[field])
            target = database.DatabaseTarget(query_id="stock", max_rows=2, params={field: "item"})
            policy = self.policy()
            for value, key in (("2026-12-13T00:00:00Z", "utc"), ("2026-12-13T08:00:00+08:00", "utc"),
                               ("2026-12-12 16:00-08:00", "utc"), ("2026-12-13 08:00", "other"),
                               ("2026-12-13T08:00:00.000001+0800", "fine"),
                               ("2026-12-13T00:00:00.0000010Z", "fine")):
                with self.subTest(field=field, value=value):
                    result = numbers.loads(await database.invoke(policy, target, {"item": value}, _ITEM))
                    self.assertEqual([row[0] for row in result["rows"]], [key])
            for value in ("2026-12-13T00:00:00.0000001Z", "2026-12-13 08:00:00.0000009+08:00",
                          "2026-12-13T08:00:00+07:60", "0001-01-01T00:00:00+01:00"):
                with self.subTest(field=field, value=value), self.assertRaises(ToolError) as error:
                    await database.invoke(policy, target, {"item": value}, _ITEM)
                self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    async def test_clock_filters_normalize_offsets_and_honor_column_precision(self):
        await self.conn.execute(sql.SQL("""
            ALTER TABLE {} ADD wall time(3), ADD clock timetz(3), ADD moment timestamp(3), ADD day date
        """).format(self.table))
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, wall, clock, moment, day)
            VALUES ('midnight', '23:00:00.123', '07:00:00.123+08', '2026-12-13 23:00:00.123', '2026-12-13')
        """).format(self.table))
        for field, valid, invalid in (
            ("wall", "07:00:00.123+08:00", "07:00:00.1231+08:00"),
            ("clock", "23:00:00.123Z", "23:00:00.1231Z"),
            ("moment", "2026-12-14T07:00:00.123+08:00", "2026-12-13T23:00:00.1231Z"),
            ("day", "2026-12-13", "2026-12-13T23:00:00Z"),
        ):
            with self.subTest(field=field):
                self.query.update(columns=["sku", "wall", "clock", "moment", "day"], filters=[field])
                target = database.DatabaseTarget(query_id="stock", max_rows=2, params={field: "item"})
                policy = self.policy()
                result = numbers.loads(await database.invoke(policy, target, {"item": valid}, _ITEM))
                self.assertEqual(result["rows"], [["midnight", "23:00:00.123", "23:00:00.123+00",
                                                  "2026-12-13T23:00:00.123", "2026-12-13"]])
                with self.assertRaises(ToolError) as error:
                    await database.invoke(policy, target, {"item": invalid}, _ITEM)
                self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    async def test_column_privileges_suffice_without_broader_table_grants(self):
        # The configured test account may not have permission to create a
        # role. In that case exercise the same query with existing grants.
        cur = await self.conn.execute(
            "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
        )
        if not (await cur.fetchone())[0]:
            result = numbers.loads(await database.invoke(self.policy(), self.target, {"item": "B"}, _ITEM))
            self.assertEqual(result["rows"], [["B", "西安", 4]])
            return
        role = sql.Identifier("inventory_reader_" + uuid4().hex)
        async with self.conn.transaction(force_rollback=True):
            await self.conn.execute(sql.SQL("CREATE ROLE {}").format(role))
            await self.conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(self.schema), role
            ))
            await self.conn.execute(sql.SQL("GRANT SELECT(sku, warehouse, quantity) ON {} TO {}").format(
                self.table, role
            ))
            await self.conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
            policy = self.policy()
            result = await _select(self.conn, policy.binding.queries["stock"], {"sku": "B"}, 2)
            self.assertEqual(result["rows"], [["B", "西安", 4]])

    async def test_server_and_aggregate_response_limits(self):
        with patch.dict(os.environ, MCP_MAX_RESPONSE_BYTES="25"):
            with self.assertRaises(ToolError) as error:
                await database.invoke(self.policy(), self.target, {"item": "A"}, _ITEM)
            self.assertEqual(error.exception.code, "OUTPUT_INVALID")
        await self.conn.execute(sql.SQL("UPDATE {} SET sku = repeat('a', 2000)").format(self.table))
        self.query["filters"] = []
        target = database.DatabaseTarget(query_id="stock", max_rows=2, params={})
        with patch.dict(os.environ, MCP_MAX_RESPONSE_BYTES="1000"):
            with self.assertRaises(ToolError) as error:
                await database.invoke(self.policy(), target, {}, inputs())
            self.assertEqual(error.exception.code, "OUTPUT_INVALID")

    async def test_timeout_releases_connection_and_skips_late_results(self):
        self.binding["timeout_ms"] = 100
        async with self.conn.transaction():
            await self.conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(self.table))
            with self.assertRaises(ToolError) as error:
                await database.invoke(self.policy(), self.target, {"item": "B"}, _ITEM)
            self.assertEqual(error.exception.code, "TIMEOUT")
        self.binding["timeout_ms"] = 5000
        result = numbers.loads(await database.invoke(self.policy(), self.target, {"item": "B"}, _ITEM))
        self.assertEqual(result["rows"], [["B", "西安", 4]])
