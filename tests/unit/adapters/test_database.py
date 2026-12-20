"""Deployment policy, adapter validation, source isolation and error redaction."""

import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import psycopg

from kora_mcp import adapters
from kora_mcp.adapters import database
from kora_mcp.adapters.database import approval
from kora_mcp.adapters.database.connection import _slot
from kora_mcp.core.errors import ToolError
from tests.support.gateway import offline_environment


class DatabaseBindingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.query = {"schema": "public", "table": "inventory",
                      "columns": ["sku", "quantity"], "filters": ["sku"]}
        self.binding = {"endpoint_ref": "env:TEST_DSN", "max_rows": 2, "timeout_ms": 1000,
                        "queries": {"by_sku": self.query}}
        self.target = {"query_id": "by_sku", "max_rows": 2, "params": {"sku": "item"}}
        self.route = {
            "kind": "database", "source_key": "db", "side_effects": False,
            "source": {"kind": "database", "endpoint_ref": "env:TEST_DSN"},
            "target": self.target,
            "input_schema": {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]},
        }
        self.enterContext(offline_environment(
            MCP_DATABASE_BINDINGS=json.dumps({"db": self.binding}),
            TEST_DSN="postgresql://reader:test-secret@inventory.invalid/warehouse",
        ))
        for name in ("PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGHOSTADDR", "PGPORT"):
            os.environ.pop(name, None)
        self.route[approval.DIGEST] = approval.query_digest("db", "by_sku")

    def policy(self):
        return database.policy("db", "env:TEST_DSN")

    def test_unapproved_identifiers_limits_duplicate_keys_and_raw_sql_are_rejected(self):
        for change in (
            {"sql": "SELECT 1"}, {"schema": "pg_catalog"}, {"schema": "kora_mcp"},
            {"schema": "information_schema"}, {"table": "table-name"}, {"table": "x" * 64},
            {"columns": ["sku", "sku"]}, {"columns": []}, {"columns": ["*"]},
            {"columns": ["c" + str(i) for i in range(65)]},
            {"filters": ["sku", "sku"]}, {"filters": ["private"]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                binding = self.binding | {"queries": {"by_sku": self.query | change}}
                os.environ["MCP_DATABASE_BINDINGS"] = json.dumps({"db": binding})
                database.validate_bindings()
        for change in (
            {"max_rows": True}, {"max_rows": 1001}, {"timeout_ms": 0}, {"timeout_ms": 300001},
            {"endpoint_ref": "env:MCP_DATABASE_URL"}, {"endpoint_ref": "env:PGPASSWORD"},
            {"queries": {}}, {"dsn": "postgresql://private"}, {"queries": {"not a key": self.query}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                os.environ["MCP_DATABASE_BINDINGS"] = json.dumps({"db": self.binding | change})
                database.validate_bindings()
        item = json.dumps(self.binding)
        for text in ["[]", "null", '{"db":' + item + ',"db":' + item + '}']:
            with self.subTest(text=text), self.assertRaises(ValueError):
                os.environ["MCP_DATABASE_BINDINGS"] = text
                database.validate_bindings()

    def test_tool_mapping_cannot_change_projection_filters_or_resource_limits(self):
        database.check_target("db", database.DatabaseTarget.model_validate(self.target))
        for change in (
            {"max_rows": 0}, {"max_rows": 3}, {"query_id": "other"}, {"sql": "SELECT 1"},
            {"params": {}}, {"params": {"sku": "item", "quantity": "item"}},
            {"params": {"other": "item"}}, {"params": {"sku": "a.b"}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                target = database.DatabaseTarget.model_validate(self.target | change)
                database.check_target("db", target)

    def test_exact_binding_and_connection_credential_isolation(self):
        with self.assertRaises(ValueError):
            database.policy("other", "env:TEST_DSN")
        with self.assertRaises(ValueError):
            database.policy("db", "env:OTHER_DSN")
        self.assertNotIn("test-secret", repr(self.policy()))
        for bad in ("invalid=test-secret", "host=local user=reader", "dbname=warehouse",
                    "host=h dbname=d user=u service=shared", "host=h dbname=d user=u passfile=credentials"):
            with self.subTest(dsn=bad), patch.dict(os.environ, TEST_DSN=bad), self.assertRaises(ValueError) as ctx:
                self.policy()
            self.assertNotIn("test-secret", str(ctx.exception))
        for key in ("PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGHOSTADDR", "PGPORT"):
            env = {"TEST_DSN": "host=h user=read dbname=d", key: "registry-secret"}
            with self.subTest(key=key), patch.dict(os.environ, env), self.assertRaises(ValueError):
                self.policy()
        with patch.dict(os.environ, PGPASSWORD="registry-secret"):
            self.assertIn("test-secret", self.policy().dsn)
            self.assertNotIn("registry-secret", self.policy().dsn)

    async def test_precheck_never_connects_and_rechecks_dsn_and_deployment(self):
        with patch.object(psycopg.AsyncConnection, "connect") as connect:
            self.assertTrue(adapters.available(self.route))
            self.assertFalse(adapters.available(self.route | {"side_effects": True}))
            with patch.dict(os.environ, TEST_DSN=""):
                self.assertFalse(adapters.available(self.route))
            with patch.dict(os.environ, MCP_DATABASE_BINDINGS="{}"):
                self.assertFalse(adapters.available(self.route))
                with self.assertRaises(adapters.InvalidRoute):
                    await adapters.execute(self.route, {"item": "A"})
            connect.assert_not_called()

    async def test_unexpected_or_missing_arguments_rejected_before_connecting(self):
        with patch.object(psycopg.AsyncConnection, "connect") as connect:
            for args in ({}, {"item": "A", "sql": "SELECT 1"}, {"item": {}}, {"item": []},
                         {"item": None}, {"item": float("inf")}, {"item": "\x00"}):
                with self.subTest(args=args), self.assertRaises(ToolError) as ctx:
                    await adapters.execute(self.route, args)
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            connect.assert_not_called()

    def test_filter_declarations_are_explicit_scalar_types_even_on_legacy_routes(self):
        field = self.route["input_schema"]["properties"]
        with patch.object(psycopg.AsyncConnection, "connect") as connect:
            for kind in ("string", "integer", "boolean"):
                field["item"] = {"type": kind}
                self.assertTrue(adapters.available(self.route))
            for entry in ({}, True, False, {"type": "number"}, {"type": ["string", "null"]},
                          {"type": "array"}, {"type": "object"}, {"type": "null"}):
                with self.subTest(entry=entry):
                    field["item"] = entry
                    self.assertFalse(adapters.available(self.route))
            connect.assert_not_called()

    async def test_database_adapter_checks_the_declared_constraints_before_connecting(self):
        field = self.route["input_schema"]["properties"]
        with patch.object(psycopg.AsyncConnection, "connect") as connect:
            for declaration, bad in (
                ({"type": "string", "minLength": 2}, ["X", 0, 1.5]),
                ({"type": "boolean"}, [0, 1, "true"]),
                ({"type": "integer", "minimum": 2}, [1, 2.0, False]),
            ):
                field["item"] = declaration
                for value in bad:
                    with self.subTest(declaration=declaration, value=value), self.assertRaises(ToolError) as ctx:
                        await adapters.execute(self.route, {"item": value})
                    self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            connect.assert_not_called()

    async def test_database_errors_do_not_expose_connection_or_statement(self):
        with patch.object(psycopg.AsyncConnection, "connect",
                          side_effect=psycopg.OperationalError("test-secret")):
            with self.assertRaises(ToolError) as ctx:
                await adapters.execute(self.route, {"item": "A"})
            self.assertEqual(ctx.exception.code, "UPSTREAM_ERROR")
            self.assertNotIn("test-secret", str(ctx.exception))
            with self.assertRaises(ToolError) as ctx:
                await database.catalog(self.policy())
            self.assertNotIn("test-secret", str(ctx.exception))

    async def test_saturated_source_and_process_limits_release_slots(self):
        with ExitStack() as stack:
            stack.enter_context(_slot("db"))
            stack.enter_context(_slot("db"))
            with self.assertRaises(ToolError) as ctx:
                await database.catalog(self.policy())
            self.assertEqual(ctx.exception.code, "TOOL_UNAVAILABLE")
            for i in range(6):
                stack.enter_context(_slot(f"db_{i}"))
            with self.assertRaises(ToolError), _slot("other"):
                self.fail("too many simultaneous connections")
        with _slot("db"), _slot("db"), _slot("other"):
            pass
