"""Run provisioning tests only against a separate disposable PostgreSQL cluster."""

import argparse
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
import yaml
from psycopg.conninfo import make_conninfo

from kora_mcp.core.errors import GatewayError
from kora_mcp.local import discover
from kora_mcp_cli.main import run
from kora_mcp_store.deployment import ROLE, _ensure_group_index, init_db, provision_runtime, verify_registry
from kora_mcp_store.store import Store
from tests.support.gateway import offline_environment

_OWNER = os.getenv("MCP_TEST_PROVISION_DSN")


@unittest.skipUnless(_OWNER, "Set MCP_TEST_PROVISION_DSN only for a disposable PostgreSQL cluster")
class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        password = uuid4().hex
        self.enterContext(offline_environment(MCP_DATABASE_URL=_OWNER, MCP_RUNTIME_PASSWORD=password))
        await init_db(_OWNER)
        self.runtime = make_conninfo(_OWNER, user=ROLE, password=password)

    async def test_incomplete_schema_is_rejected(self):
        async with await psycopg.AsyncConnection.connect(_OWNER) as conn:
            async with conn.transaction(force_rollback=True):
                await conn.execute("ALTER TABLE kora_mcp.tool DISABLE TRIGGER tool_update")
                with self.assertRaises(GatewayError) as error:
                    await verify_registry(conn)
                self.assertEqual(error.exception.code, "SCHEMA_CONFLICT")
            await verify_registry(conn)

    async def test_incompatible_identity_column_index_and_trigger_are_rejected(self):
        async with await psycopg.AsyncConnection.connect(_OWNER) as conn:
            for mutation in ["ALTER COLUMN id DROP DEFAULT", "ALTER COLUMN id DROP NOT NULL",
                             "DROP CONSTRAINT tool_id_unique CASCADE", "DISABLE TRIGGER tool_keep_identity"]:
                with self.subTest(mutation=mutation):
                    async with conn.transaction(force_rollback=True):
                        await conn.execute("ALTER TABLE kora_mcp.tool " + mutation)
                        with self.assertRaises(GatewayError) as error:
                            await verify_registry(conn)
                        self.assertEqual(error.exception.code, "SCHEMA_CONFLICT")
            await verify_registry(conn)

    async def test_upgrade_adds_full_group_index_once_and_preserves_partial_index(self):
        async with await psycopg.AsyncConnection.connect(_OWNER) as conn:
            async with conn.transaction(force_rollback=True):
                await conn.execute("ALTER INDEX kora_mcp.tool_group_name_idx RENAME TO prior_index")
                ids = []
                for _ in range(2):
                    await _ensure_group_index(conn)
                    row = await conn.execute("""
                        SELECT indexrelid, indpred IS NULL, pg_get_indexdef(indexrelid)
                        FROM pg_index WHERE indexrelid = 'kora_mcp.tool_group_name_idx'::regclass
                    """)
                    index, all_rows, definition = await row.fetchone()
                    self.assertTrue(all_rows)
                    self.assertIn("(group_name, name)", definition)
                    ids.append(index)
                self.assertEqual(ids[0], ids[1])
                partial = await conn.execute("""
                    SELECT indpred IS NOT NULL FROM pg_index
                    WHERE indexrelid = 'kora_mcp.tool_group_enabled_idx'::regclass
                """)
                self.assertEqual(await partial.fetchone(), (True,))

    async def test_upgrade_does_not_overwrite_an_incompatible_namesake(self):
        async with await psycopg.AsyncConnection.connect(_OWNER) as conn:
            async with conn.transaction(force_rollback=True):
                await conn.execute("ALTER INDEX kora_mcp.tool_group_name_idx RENAME TO prior_index")
                await conn.execute("CREATE INDEX tool_group_name_idx ON kora_mcp.tool (name)")
                with self.assertRaises(GatewayError) as error:
                    await _ensure_group_index(conn)
                self.assertEqual(error.exception.code, "SCHEMA_CONFLICT")

    async def test_incompatible_keys_types_and_defaults_are_rejected_without_data_loss(self):
        changes = (
            "ALTER TABLE kora_mcp.tool DROP CONSTRAINT tool_pkey, ADD PRIMARY KEY (name, group_name)",
            "ALTER TABLE kora_mcp.tool DROP CONSTRAINT tool_group_name_fkey",
            "ALTER TABLE kora_mcp.tool DROP CONSTRAINT tool_source_key_kind_fkey, "
            "ADD FOREIGN KEY (source_key) REFERENCES kora_mcp.tool_source(source_key)",
            "ALTER TABLE kora_mcp.tool DROP CONSTRAINT tool_group_name_fkey, "
            "ADD FOREIGN KEY (group_name) REFERENCES kora_mcp.tool_group(group_name) NOT VALID",
            "ALTER TABLE kora_mcp.tool ALTER COLUMN timeout_ms TYPE bigint",
            "ALTER TABLE kora_mcp.tool ALTER COLUMN inherit_timeout DROP NOT NULL",
            "ALTER TABLE kora_mcp.tool ALTER COLUMN inherit_timeout SET DEFAULT true",
            "ALTER TABLE kora_mcp.tool DROP CONSTRAINT tool_inherit_mcp_timeout",
            "ALTER TABLE kora_mcp.tool ALTER COLUMN enabled DROP NOT NULL",
            "ALTER TABLE kora_mcp.tool_group ALTER COLUMN write_token DROP DEFAULT",
            "ALTER TABLE kora_mcp.mcp_server DISABLE TRIGGER mcp_server_update",
            "ALTER TABLE kora_mcp.mcp_item DROP CONSTRAINT mcp_item_tool_id_fkey",
            "ALTER TABLE kora_mcp.mcp_item DROP CONSTRAINT mcp_item_tool_id_fkey, "
            "ADD CONSTRAINT mcp_item_tool_id_fkey FOREIGN KEY (tool_id) REFERENCES kora_mcp.mcp_server(id)",
            "ALTER TABLE kora_mcp.mcp_item DROP CONSTRAINT mcp_item_tool_id_key, "
            "ADD CONSTRAINT mcp_item_tool_id_key UNIQUE (tool_id, server_id)",
            "ALTER TABLE kora_mcp.mcp_scan_stage DROP CONSTRAINT mcp_scan_stage_job_id_fkey, "
            "ADD CONSTRAINT mcp_scan_stage_job_id_fkey FOREIGN KEY (job_id) REFERENCES kora_mcp.mcp_job(id)",
            "ALTER TABLE kora_mcp.mcp_server ALTER COLUMN write_token SET DEFAULT "
            "'00000000-0000-0000-0000-000000000001'::uuid",
            "DROP TRIGGER mcp_server_update ON kora_mcp.mcp_server; "
            "CREATE TRIGGER mcp_server_update BEFORE UPDATE OF name ON kora_mcp.mcp_server "
            "FOR EACH ROW EXECUTE FUNCTION kora_mcp.rotate_write_token()",
            "ALTER TABLE kora_mcp.mcp_server_secret ALTER COLUMN ciphertext DROP NOT NULL",
            "ALTER TABLE kora_mcp.mcp_job ALTER COLUMN lease_until TYPE timestamp",
            "ALTER TABLE kora_mcp.mcp_server ALTER COLUMN enabled SET DEFAULT true",
            "ALTER TABLE kora_mcp.mcp_server_state ALTER COLUMN verified SET DEFAULT true",
            "ALTER TABLE kora_mcp.mcp_job ALTER COLUMN status DROP DEFAULT",
            "ALTER TABLE kora_mcp.mcp_job ALTER COLUMN page_count SET DEFAULT 1",
            "ALTER TABLE kora_mcp.mcp_item ALTER COLUMN updated_at DROP DEFAULT",
            "DROP INDEX kora_mcp.mcp_job_queue_idx; CREATE INDEX mcp_job_queue_idx ON kora_mcp.mcp_item(updated_at)",
            "DROP INDEX kora_mcp.mcp_job_expiry_idx; CREATE INDEX mcp_job_expiry_idx ON kora_mcp.mcp_job"
            "(lease_until, id) WHERE status='queued'",
            "DROP INDEX kora_mcp.mcp_job_recent_idx; CREATE INDEX mcp_job_recent_idx ON kora_mcp.mcp_job"
            "(created_at DESC, id ASC)",
            "DROP INDEX kora_mcp.mcp_item_status_idx; CREATE INDEX mcp_item_status_idx ON kora_mcp.mcp_item"
            "(status, server_id, remote_name, id)",
            "DROP INDEX kora_mcp.mcp_job_active_uk",
            "DROP FUNCTION kora_mcp.purge_mcp_jobs()",
        )
        async with await psycopg.AsyncConnection.connect(_OWNER, autocommit=True) as conn:
            for ddl in changes:
                with self.subTest(ddl=ddl):
                    async with conn.transaction(force_rollback=True):
                        await conn.execute(ddl)
                        with self.assertRaises(GatewayError) as error:
                            await verify_registry(conn)
                        self.assertEqual(error.exception.code, "SCHEMA_CONFLICT")
                    await verify_registry(conn)

    async def test_compatible_constraint_renames_are_accepted(self):
        async with await psycopg.AsyncConnection.connect(_OWNER) as conn:
            async with conn.transaction(force_rollback=True):
                await conn.execute("ALTER TABLE kora_mcp.tool RENAME CONSTRAINT tool_pkey TO renamed_tool_key")
                await conn.execute("ALTER TABLE kora_mcp.tool RENAME CONSTRAINT tool_group_name_fkey TO renamed_fk")
                await conn.execute("ALTER TABLE kora_mcp.mcp_item RENAME CONSTRAINT mcp_item_tool_id_fkey TO item_fk")
                await conn.execute("ALTER TABLE kora_mcp.mcp_server RENAME CONSTRAINT mcp_server_endpoint_key TO url_uk")
                await verify_registry(conn)

    async def test_repeat_provision_grants_only_required_access(self):
        args = argparse.Namespace(command="init-db", provision_runtime=True)
        for _ in range(2):
            self.assertEqual(await run(args), {"created": False, "runtime_role": ROLE})
        async with await psycopg.AsyncConnection.connect(self.runtime) as conn:
            result = await conn.execute("""
                SELECT current_user, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls,
                       has_schema_privilege('kora_mcp', 'CREATE')
                FROM pg_roles WHERE rolname = current_user
            """)
            self.assertEqual(await result.fetchone(), (ROLE,) + (False,) * 6)
            result = await conn.execute("""
                SELECT has_column_privilege('kora_mcp.tool', 'id', 'INSERT,UPDATE'),
                       has_column_privilege('kora_mcp.tool', 'id', 'SELECT')
            """)
            self.assertEqual(await result.fetchone(), (False, True))
            for table, key in (("tool", "name"), ("tool_group", "group_name"), ("tool_source", "source_key")):
                result = await conn.execute("""
                    SELECT pg_get_userbyid(relowner) = current_user,
                        has_table_privilege(oid, 'DELETE,TRUNCATE,TRIGGER'),
                        has_column_privilege(oid, %s::text, 'UPDATE'),
                        has_column_privilege(oid, 'write_token', 'INSERT,UPDATE'),
                        has_table_privilege(oid, 'SELECT')
                    FROM pg_class WHERE oid = %s::regclass
                """, (key, "kora_mcp." + table))
                self.assertEqual(await result.fetchone(), (False, False, False, False, True))

    async def test_runtime_bootstrap_conditional_write_and_cli_confirmation(self):
        await provision_runtime(_OWNER)
        key = "role_" + uuid4().hex
        tool = dict(discover()["tools"]["calculator"], group_name=key, enabled=True)
        data = {"groups": {key: {"enabled": True}}, "tools": {key: tool},
                "sources": {key: {"kind": "http", "endpoint_ref": "env:ROLE_TEST_URL"}}}
        store = Store(self.runtime)
        await store.open()
        try:
            self.assertTrue(await store.ready())
            self.assertEqual((await store.import_config(data, skip_existing=True))["created"], 3)
            self.assertIn(key, await store.resolve([key]))
            self.assertEqual(await store.source_impact(key), {})
            config, tag = await store.get("sources", key)
            await store.put("sources", key, dict(config, endpoint_ref="env:ROLE_NEW_URL"), tag)
            item, original = await store.get("tools", key)
            with TemporaryDirectory() as directory, patch.dict(os.environ, MCP_DATABASE_URL=self.runtime):
                path = Path(directory) / "input.yaml"
                path.write_text(yaml.safe_dump({"tools": {key: dict(tool, description="new")}}))
                cmd = argparse.Namespace(command="import", file=path, update=True, dry_run=False, preview_token=None)
                with self.assertRaises(GatewayError) as error:
                    await run(cmd)
                self.assertEqual(error.exception.status, 428)
                cmd.dry_run = True
                first = await run(cmd)
                cmd.dry_run, cmd.preview_token = False, first["preview_token"]
                raw = path.read_bytes()
                path.write_bytes(raw + b"\n")
                with self.assertRaises(GatewayError) as error:
                    await run(cmd)
                self.assertEqual(error.exception.status, 412)
                path.write_bytes(raw)
                _, tag = await store.put("tools", key, dict(item, enabled=False), original)
                self.assertNotEqual(original, tag)
                with self.assertRaises(GatewayError) as error:
                    await run(cmd)
                self.assertEqual(error.exception.status, 412)
                self.assertNotIn(key, await store.resolve([key]))
                cmd.dry_run, cmd.preview_token = True, None
                fresh = await run(cmd)
                self.assertEqual(fresh["will_enable"], [key])
                cmd.dry_run, cmd.preview_token = False, fresh["preview_token"]
                self.assertEqual((await run(cmd))["updated"], 1)
                self.assertIn(key, await store.resolve([key]))
        finally:
            await store.close()
            async with await psycopg.AsyncConnection.connect(_OWNER) as conn:
                await conn.execute("DELETE FROM kora_mcp.tool WHERE name = %s", (key,))
                await conn.execute("DELETE FROM kora_mcp.tool_source WHERE source_key = %s", (key,))
                await conn.execute("DELETE FROM kora_mcp.tool_group WHERE group_name = %s", (key,))
