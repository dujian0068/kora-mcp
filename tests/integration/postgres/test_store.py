"""Set MCP_TEST_DATABASE_URL to a disposable PostgreSQL database for integration tests."""

import asyncio
import os
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg

from kora_mcp import local
from kora_mcp.core.errors import GatewayError
from kora_mcp.local import discover
from kora_mcp.local import registry as local_registry
from kora_mcp_store import records
from kora_mcp_store.deployment import init_db
from kora_mcp_store.store import Store
from tests.support import legacy
from tests.support.gateway import offline_environment

_DSN = os.getenv("MCP_TEST_DATABASE_URL")


@unittest.skipUnless(_DSN, "Set MCP_TEST_DATABASE_URL to run PostgreSQL tests")
class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment())
        await init_db(_DSN)
        self.store = Store(_DSN)
        await self.store.open()
        self.addAsyncCleanup(self.store.close)
        self.prefix = "test_" + uuid4().hex
        self.group = self.prefix + "_group"
        self.name = self.prefix + "_local"
        self.source = self.prefix + "_source"
        self.tool = dict(discover()["tools"]["calculator"], group_name=self.group, enabled=True)
        self.data = {"groups": {self.group: {"enabled": True}}, "tools": {self.name: self.tool}}
        self.addAsyncCleanup(self.cleanup_rows)

    async def cleanup_rows(self):
        # Only remove this test's randomly namespaced records, including after failed assertions.
        async with await psycopg.AsyncConnection.connect(_DSN) as conn:
            for table, key in (("tool", "name"), ("tool_source", "source_key"), ("tool_group", "group_name")):
                await conn.execute(f"DELETE FROM kora_mcp.{table} WHERE starts_with({key}, %s)", (self.prefix,))

    async def test_legacy_jsonb_decimal_is_not_silently_changed_during_read(self):
        await self.store.import_config(self.data)
        async with await psycopg.AsyncConnection.connect(_DSN) as conn:
            await conn.execute("""
                UPDATE kora_mcp.tool SET output_schema =
                  '{"type":"object","properties":{"price":{"type":"number","minimum":1e-400}}}'::jsonb
                WHERE name = %s
            """, (self.name,))
        for read in (self.store.tool_detail(self.name), self.store.get("tools", self.name)):
            with self.assertRaises(GatewayError) as caught:
                await read
            self.assertEqual(caught.exception.code, "INVALID_CONFIG")
        for execution in (False, True):
            self.assertEqual(await self.store.resolve([self.name], execution=execution), {})

    async def test_conditional_update_and_live_visibility(self):
        result = await self.store.import_config(self.data)
        self.assertEqual(result["created"], 2)
        self.assertFalse((await init_db(_DSN))["created"])
        self.assertTrue(await self.store.ready())
        self.assertEqual(await self.store.resolve([self.name], "other"), {})
        config, token = await self.store.get("groups", self.group)
        self.assertTrue(config["enabled"])
        with self.assertRaises(GatewayError) as duplicate:
            await self.store.put("groups", self.group, config, "*")
        self.assertEqual(duplicate.exception.status, 412)
        _, new_token = await self.store.put("groups", self.group, {"enabled": False}, token)
        self.assertNotEqual(token, new_token)
        self.assertEqual(await self.store.resolve([self.name]), {})
        with self.assertRaises(GatewayError) as stale:
            await self.store.put("groups", self.group, config, token)
        self.assertEqual(stale.exception.status, 412)
        with self.assertRaises(GatewayError) as missing:
            await self.store.put("groups", self.group, config, new_token)
        self.assertEqual(missing.exception.status, 428)
        _, tag, impact = await self.store.group_detail(self.group, signing_key=b"sample")
        self.assertEqual(tag, new_token)
        await self.store.put("groups", self.group, config, tag, signing_key=b"sample",
                             group_impact_token=impact["impact_token"])
        rows = await self.store.resolve([self.name, "server_status", self.name.upper()], self.group)
        self.assertEqual(list(rows), [self.name])
        self.assertIsNone(rows[self.name]["source"])
        self.assertNotIn("write_token", rows[self.name])
        tool, token = await self.store.get("tools", self.name)
        await self.store.put("tools", self.name, {**tool, "enabled": False}, token)
        self.assertEqual(await self.store.resolve([self.name]), {})

    async def test_atomic_import_conflict_preview_and_rollback(self):
        self.assertEqual((await self.store.import_config(self.data, dry_run=True))["created"], 2)
        self.assertEqual(await self.store.resolve([self.name]), {})
        await self.store.import_config(self.data)
        self.assertEqual((await self.store.import_config(self.data))["skipped"], 2)
        original = await self.store.get("groups", self.group)
        change = {"groups": {self.group: {"enabled": False}}}
        with self.assertRaises(GatewayError) as conflict:
            await self.store.import_config(change)
        self.assertEqual(conflict.exception.status, 412)
        invalid = {**change, "tools": {self.name: {**self.tool, "group_name": self.prefix + "_missing"}}}
        with self.assertRaises(GatewayError) as bad_reference:
            await self.store.import_config(invalid, update=True, dry_run=True, preview_key=b"example")
        self.assertEqual(bad_reference.exception.status, 422)
        options = {"update": True, "preview_key": b"example"}
        preview = await self.store.import_config(change, dry_run=True, **options)
        self.assertEqual(await self.store.get("groups", self.group), original)
        result = await self.store.import_config(change, preview_token=preview["preview_token"], **options)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(await self.store.resolve([self.name]), {})
        tool, _ = await self.store.get("tools", self.name)
        self.assertTrue(tool["enabled"])

    async def test_discovery_and_concurrent_bootstrap_preserve_admin_switches(self):
        await self.store.discover(self.data)
        tool, token = await self.store.get("tools", self.name)
        self.assertFalse(tool["enabled"])
        rows = await self.store.configs_for_tools([self.name, "server_status"])
        UUID(rows[self.name].pop("id"))
        self.assertEqual(rows, {self.name: {"source_key": None, "target": {}, "side_effects": False}})
        original = await self.store.put("tools", self.name, {**tool, "description": "changed"}, token)
        preview = await self.store.discover(self.data)
        self.assertEqual(preview["differences"][f"tools.{self.name}"], ["description"])
        self.data["tools"][self.name + "_new"] = self.tool
        # Discovery leaves the group disabled. Reuse the current group by
        # reference, without redeclaring a different switch in the file.
        data = {"tools": self.data["tools"]}
        results = await asyncio.gather(*(self.store.import_config(data, skip_existing=True) for _ in range(2)))
        self.assertEqual(sum(result["created"] for result in results), 1)
        self.assertEqual(await self.store.get("tools", self.name), original)
        self.assertFalse((await self.store.get("groups", self.group))[0]["enabled"])

    async def test_bootstrap_checks_only_declared_parents_of_new_tools(self):
        live = {"kind": "http", "endpoint_ref": "env:LIVE_URL"}
        trial = dict(live, endpoint_ref="env:TRIAL_URL")
        source = await self.store.put("sources", self.source, live, "*")
        group = await self.store.put("groups", self.group, {"enabled": True}, "*")
        remote = dict(self.tool, kind="http", source_key=self.source, side_effects=True,
                      target={"method": "POST", "path": "/orders"})
        extra, other = self.group + "_extra", self.name + "_other"
        data = {
            "groups": {self.group: {"enabled": False}, extra: {"enabled": True}},
            "sources": {self.source: trial},
            "tools": {self.name: remote, other: dict(self.tool, group_name=extra)},
        }
        for batch, parent in ((data, "sources." + self.source), (dict(data, sources={}), "groups." + self.group)):
            with self.subTest(parent=parent):
                with self.assertRaises(GatewayError) as conflict:
                    await self.store.import_config(batch, skip_existing=True)
                self.assertEqual(conflict.exception.status, 412)
                self.assertIn(parent, conflict.exception.message)
                self.assertNotIn("URL", conflict.exception.message)
                for resource, name in (("groups", extra), ("tools", self.name), ("tools", other)):
                    with self.assertRaises(GatewayError) as missing:
                        await self.store.get(resource, name)
                    self.assertEqual(missing.exception.status, 404)
        self.assertEqual(await self.store.get("sources", self.source), source)
        self.assertEqual(await self.store.get("groups", self.group), group)

        # Implicit defaults and an omitted group represent the existing records.
        first = {"sources": {self.source: dict(live, options={})}, "tools": {self.name: remote}}
        result = await self.store.import_config(first, skip_existing=True)
        self.assertEqual((result["created"], result["skipped"]), (1, 1))
        # Conflicts concern only the existing tool. They cannot block an unrelated new tool.
        result = await self.store.import_config(data, skip_existing=True)
        self.assertEqual((result["created"], result["skipped"]), (2, 3))
        with self.assertRaises(GatewayError) as explicit:
            await self.store.import_config(data, dry_run=True)
        self.assertEqual(explicit.exception.status, 412)

    async def test_bootstrap_checks_parents_after_concurrent_inserts(self):
        missing = self.store.importer._missing
        for tool_also_inserted in (False, True):
            name, group = self.name + str(tool_also_inserted), self.group + str(tool_also_inserted)
            tools = {name: dict(self.tool, group_name=group)}
            winner = {"groups": {group: {"enabled": True}}}
            if tool_also_inserted:
                winner["tools"] = tools

            async def insert_after_read(batch):
                result = await missing(batch)
                await self.store.import_config(winner, skip_existing=False)
                return result

            data = {"groups": {group: {"enabled": False}}, "tools": tools}
            with self.subTest(concurrent_tool=tool_also_inserted), patch.object(
                self.store.importer, "_missing", side_effect=insert_after_read,
            ):
                if tool_also_inserted:
                    result = await self.store.import_config(data, skip_existing=True)
                    self.assertEqual((result["created"], result["skipped"]), (0, 2))
                else:
                    with self.assertRaises(GatewayError) as conflict:
                        await self.store.import_config(data, skip_existing=True)
                    self.assertEqual(conflict.exception.status, 412)
                self.assertTrue((await self.store.get("groups", group))[0]["enabled"])
                self.assertEqual(bool(await self.store.resolve([name])), tool_also_inserted)

    async def test_concurrent_import_fails_without_overwriting(self):
        await self.store.import_config(self.data)
        original = await self.store.get("groups", self.group)
        change = {"groups": {self.group: {"enabled": False}}}
        options = {"update": True, "preview_key": b"example"}
        preview = await self.store.import_config(change, dry_run=True, **options)
        async with await psycopg.AsyncConnection.connect(_DSN) as conn:
            await conn.execute(
                "SELECT 1 FROM kora_mcp.tool_group WHERE group_name=%s FOR UPDATE",
                (self.group,),
            )
            with self.assertRaises(GatewayError) as locked:
                await self.store.import_config(change, preview_token=preview["preview_token"], **options)
            self.assertEqual(locked.exception.status, 412)
        self.assertEqual(await self.store.get("groups", self.group), original)

    async def test_source_constraints_and_keyset_pagination(self):
        source = {"kind": "http", "endpoint_ref": "env:TEST_URL", "options": {}}
        remote = {
            **self.tool, "kind": "http", "source_key": self.source,
            "target": {"method": "GET", "path": "/example", "response_fields": ["result"]},
        }
        names = [self.prefix + "_remote1", self.prefix + "_remote2"]
        self.data["sources"] = {self.source: source}
        self.data["tools"].update({name: remote for name in names})
        await self.store.import_config(self.data)
        first, cursor, _ = await self.store.page("tools", 1, group=self.group, source=self.source)
        second, end, _ = await self.store.page("tools", 1, after=cursor, source=self.source)
        self.assertEqual([item["name"] for item in first + second], names)
        self.assertIsNone(end)
        self.assertEqual(set(first[0]), {"name", "description", "group_name", "enabled", "kind", "etag",
                                         "source_etag"})
        self.assertEqual(first[0]["kind"], "http")
        _, tool_token = await self.store.get("tools", names[0])
        self.assertEqual(first[0]["etag"], f'"{tool_token}"')
        rows = await self.store.resolve(names)
        self.assertEqual(rows[names[0]]["source"]["endpoint_ref"], source["endpoint_ref"])
        _, token = await self.store.get("sources", self.source)
        self.assertEqual(first[0]["source_etag"], f'"{token}"')
        with self.assertRaises(GatewayError) as bad_kind:
            await self.store.put("sources", self.source, {**source, "kind": "mcp"}, token)
        self.assertEqual(bad_kind.exception.code, "MANAGED_SOURCE")
        # Later authentication phases may create client-bound sources. Never expose
        # them through a phase-one shared-only gateway, even when both switches are on.
        async with await psycopg.AsyncConnection.connect(_DSN) as conn:
            await conn.execute(
                """UPDATE kora_mcp.tool_source SET options='{"binding_mode":"client"}'
                   WHERE source_key=%s AND write_token=%s::uuid""",
                (self.source, token),
            )
        self.assertEqual(await self.store.resolve(names), {})

    async def test_bootstrap_skips_retired_handlers_but_rejects_invalid_new_entries(self):
        await self.store.import_config(self.data)
        previous = await self.store.get("tools", self.name)
        retired = dict(self.tool, target={"handler": "retired.absent"})
        extra = self.name + "_other"
        result = await self.store.import_config(
            {"tools": {self.name: retired, extra: self.tool}}, skip_existing=True,
        )
        self.assertEqual((result["created"], result["skipped"]), (1, 1))
        self.assertEqual(await self.store.get("tools", self.name), previous)
        with self.assertRaises(GatewayError) as invalid:
            await self.store.import_config(
                {"tools": {self.name: retired, self.name + "_invalid": retired}}, skip_existing=True,
            )
        self.assertEqual(invalid.exception.status, 422)
        with self.assertRaises(GatewayError):
            await self.store.import_config({"tools": {self.name: retired}}, update=True,
                                           dry_run=True, preview_key=b"example")

    async def test_direct_store_writes_require_preview_and_mcp_source_conditions(self):
        await self.store.import_config(self.data)
        before = await self.store.get("tools", self.name)
        change = {"tools": {self.name: {**self.tool, "enabled": False}}}
        with self.assertRaises(GatewayError) as missing:
            await self.store.import_config(change, update=True)
        self.assertEqual(missing.exception.code, "PREVIEW_REQUIRED")
        await legacy.registered(self, self.source)
        candidate = dict(self.tool, kind="mcp", source_key=self.source, target={"remote_name": "lookup"})
        with self.assertRaises(GatewayError) as missing:
            await self.store.put("tools", self.name, candidate, before[1])
        self.assertEqual(missing.exception.code, "SOURCE_REQUIRED")
        self.assertEqual(await self.store.get("tools", self.name), before)

    async def test_preview_detects_disable_even_if_update_count_is_identical(self):
        await self.store.import_config(self.data)
        group = self.group + "_new"
        change = {
            "groups": {group: {"enabled": False}},
            "tools": {self.name: {**self.tool, "description": "new description"}},
        }
        options = {"preview_key": b"example", "update": True}
        preview = await self.store.import_config(change, dry_run=True, **options)
        self.assertEqual(preview["will_enable"], [])
        current, etag = await self.store.get("tools", self.name)
        disabled = await self.store.put("tools", self.name, {**current, "enabled": False}, etag)
        with self.assertRaises(GatewayError) as conflict:
            await self.store.import_config(change, preview_token=preview["preview_token"], **options)
        self.assertEqual(conflict.exception.status, 412)
        self.assertEqual(await self.store.get("tools", self.name), disabled)
        with self.assertRaises(GatewayError) as not_created:
            await self.store.get("groups", group)
        self.assertEqual(not_created.exception.status, 404)
        refreshed = await self.store.import_config(change, dry_run=True, **options)
        self.assertEqual(refreshed["updated"], preview["updated"])
        self.assertEqual(refreshed["will_enable"], [self.name])
        result = await self.store.import_config(change, preview_token=refreshed["preview_token"], **options)
        self.assertEqual((result["created"], result["updated"]), (1, 1))
        with self.assertRaises(GatewayError) as replay:
            await self.store.import_config(change, preview_token=refreshed["preview_token"], **options)
        self.assertEqual(replay.exception.status, 412)

    async def test_preview_binds_body_mode_key_references_and_missing_rows(self):
        await self.store.put("groups", self.group, {"enabled": True}, "*")
        changes = {"tools": {self.name: self.tool}}
        options = {"preview_key": b"sample", "preview_body": b"original", "update": True}
        preview = await self.store.import_config(changes, dry_run=True, **options)
        options["preview_token"] = preview["preview_token"]
        for difference in (
            {"preview_token": None}, {"preview_token": "!"}, {"preview_token": "签名"},
            {"preview_key": b"other"}, {"preview_body": b"other"}, {"update": False},
        ):
            with self.subTest(difference=difference), self.assertRaises(GatewayError) as stale:
                await self.store.import_config(changes, **(options | difference))
            self.assertEqual(stale.exception.status, 412)
        previous, etag = await self.store.get("groups", self.group)
        await self.store.put("groups", self.group, previous, etag)
        with self.assertRaises(GatewayError) as stale_reference:
            await self.store.import_config(changes, **options)
        self.assertEqual(stale_reference.exception.status, 412)
        preview = await self.store.import_config(changes, dry_run=True, **options)
        disabled = await self.store.put("tools", self.name, {**self.tool, "enabled": False}, "*")
        options["preview_token"] = preview["preview_token"]
        with self.assertRaises(GatewayError) as inserted:
            await self.store.import_config(changes, **options)
        self.assertEqual(inserted.exception.status, 412)
        self.assertEqual(await self.store.get("tools", self.name), disabled)

    async def test_preview_includes_group_enable_and_newly_affected_tools(self):
        await self.store.import_config({**self.data, "groups": {self.group: {"enabled": False}}})
        changes = {"groups": {self.group: {"enabled": True}}}
        options = {"preview_key": b"example", "update": True}
        preview = await self.store.import_config(changes, dry_run=True, **options)
        self.assertEqual(preview["will_enable"], [self.name])
        await self.store.put("tools", self.name + "_extra", self.tool, "*")
        with self.assertRaises(GatewayError) as stale:
            await self.store.import_config(changes, preview_token=preview["preview_token"], **options)
        self.assertEqual(stale.exception.status, 412)
        self.assertEqual(await self.store.resolve([self.name]), {})

    async def test_move_preview_invalidated_by_emergency_stop_of_previous_group(self):
        destination = self.group + "_next"
        added = self.group + "_added"
        self.data["groups"][destination] = {"enabled": True}
        await self.store.import_config(self.data)
        options = {"update": True, "preview_key": b"sample"}
        change = {
            "groups": {added: {"enabled": False}},
            "tools": {self.name: dict(self.tool, group_name=destination)},
        }
        preview = await self.store.import_config(change, dry_run=True, **options)
        self.assertEqual(preview["will_enable"], [])
        _, tag = await self.store.get("groups", self.group)
        await self.store.put("groups", self.group, {"enabled": False}, tag)
        with self.assertRaises(GatewayError) as stale:
            await self.store.import_config(change, preview_token=preview["preview_token"], **options)
        self.assertEqual(stale.exception.status, 412)
        with self.assertRaises(GatewayError) as missing:
            await self.store.get("groups", added)
        self.assertEqual(missing.exception.status, 404)
        self.assertEqual(await self.store.resolve([self.name]), {})
        fresh = await self.store.import_config(change, dry_run=True, **options)
        self.assertEqual(fresh["will_enable"], [self.name])
        await self.store.import_config(change, preview_token=fresh["preview_token"], **options)
        self.assertIn(self.name, await self.store.resolve([self.name], destination))

    async def test_move_preview_uses_final_group_for_simultaneous_group_changes(self):
        destination = self.group + "_next"
        retained, reverse = self.name + "_same", self.name + "_reverse"
        self.data["groups"] = {self.group: {"enabled": False}, destination: {"enabled": True}}
        self.data["tools"][retained] = self.tool
        self.data["tools"][reverse] = dict(self.tool, group_name=destination)
        await self.store.import_config(self.data)
        change = {
            "groups": {self.group: {"enabled": True}, destination: {"enabled": False}},
            "tools": {self.name: dict(self.tool, group_name=destination), reverse: self.tool},
        }
        options = {"update": True, "preview_key": b"sample"}
        preview = await self.store.import_config(change, dry_run=True, **options)
        # The outgoing member stays hidden, and the incoming one was already visible.
        self.assertEqual(preview["will_enable"], [retained])
        await self.store.import_config(change, preview_token=preview["preview_token"], **options)
        resolved = await self.store.resolve([self.name, retained, reverse])
        self.assertEqual(set(resolved), {retained, reverse})

    async def test_move_locks_original_source_and_group_and_binds_source_tag(self):
        other_group, other_source = self.group + "_new", self.source + "_new"
        source = {"kind": "http", "endpoint_ref": "env:ORIGINAL_URL"}
        remote = dict(self.tool, kind="http", source_key=self.source, target={"method": "GET", "path": "/demo"})
        self.data["sources"] = {self.source: source, other_source: dict(source, endpoint_ref="env:NEW_URL")}
        self.data["groups"][other_group] = {"enabled": True}
        self.data["tools"][self.name] = remote
        await self.store.import_config(self.data)
        change = {"tools": {self.name: dict(remote, source_key=other_source, group_name=other_group)}}
        options = {"update": True, "preview_key": b"sample"}
        preview = await self.store.import_config(change, dry_run=True, **options)
        for table, key, value in (("tool_source", "source_key", self.source),
                                  ("tool_group", "group_name", self.group)):
            async with await psycopg.AsyncConnection.connect(_DSN) as conn:
                await conn.execute(f"SELECT 1 FROM kora_mcp.{table} WHERE {key}=%s FOR UPDATE", (value,))
                with self.assertRaises(GatewayError) as locked:
                    await self.store.import_config(change, preview_token=preview["preview_token"], **options)
                self.assertEqual(locked.exception.status, 412)
        _, tag = await self.store.get("sources", self.source)
        await self.store.put("sources", self.source, dict(source, endpoint_ref="env:ROTATED_URL"), tag,
                             confirmed_tools=await self.store.source_impact(self.source))
        with self.assertRaises(GatewayError) as stale:
            await self.store.import_config(change, preview_token=preview["preview_token"], **options)
        self.assertEqual(stale.exception.status, 412)
        current, _ = await self.store.get("tools", self.name)
        self.assertEqual(current["source_key"], self.source)

    async def test_move_during_dependency_resolution_aborts_inconsistent_preview(self):
        destination, competing = self.group + "_next", self.group + "_other"
        self.data["groups"].update({destination: {"enabled": True}, competing: {"enabled": False}})
        await self.store.import_config(self.data)
        config, tag = await self.store.get("tools", self.name)
        change = {"tools": {self.name: dict(config, group_name=destination)}}
        other = dict(config, group_name=competing)
        plan = await self.store.preview_move(self.name, other, tag, signing_key=b"move")
        original = records.lock_references

        async def concurrent_update(conn, pending, *, update=False, tool_id=None):
            result = await original(conn, pending, update=update, tool_id=tool_id)
            if update and pending[0][2]["group_name"] == destination:
                await self.store.put("tools", self.name, other, tag,
                                     move_token=plan["move_token"], signing_key=b"move")
            return result

        with patch.object(records, "lock_references", concurrent_update), self.assertRaises(GatewayError) as stale:
            await self.store.import_config(change, dry_run=True, update=True, preview_key=b"sample")
        self.assertEqual(stale.exception.status, 412)
        self.assertEqual((await self.store.get("tools", self.name))[0]["group_name"], competing)

    async def test_only_conditional_disable_allowed_for_uninstalled_local_handler(self):
        # This alias intentionally has no declared result fields.
        self.tool.pop("output_schema", None)
        await self.store.import_config(self.data)
        current, tag = await self.store.get("tools", self.name)
        disabled = dict(current, enabled=False)
        # The management API omits null output schemas.
        del disabled["output_schema"]
        with patch.dict(local_registry._handlers):
            del local_registry._handlers[current["target"]["handler"]]
            with self.assertRaises(GatewayError) as stale:
                await self.store.put("tools", self.name, disabled, str(uuid4()))
            self.assertEqual(stale.exception.status, 412)
            for changed in (dict(disabled, description="different"), dict(disabled, side_effects=0),
                            dict(disabled, enabled=0), dict(disabled, extra=True), current):
                with self.assertRaises(GatewayError) as invalid:
                    await self.store.put("tools", self.name, changed, tag)
                self.assertEqual(invalid.exception.status, 422)
            self.assertEqual(await self.store.get("tools", self.name), (current, tag))
            written, next_tag = await self.store.put("tools", self.name, disabled, tag)
            self.assertNotEqual(tag, next_tag)
            self.assertEqual(written, dict(current, enabled=False))
            with self.assertRaises(GatewayError) as unavailable:
                await self.store.put("tools", self.name, current, next_tag)
            self.assertEqual(unavailable.exception.status, 422)
        self.assertEqual(await self.store.resolve([self.name]), {})
        await self.store.put("tools", self.name, current, next_tag)
        self.assertIn(self.name, await self.store.resolve([self.name]))

    async def test_stale_local_declaration_can_be_disabled_after_signature_change(self):
        await self.store.import_config(self.data)
        current, tag = await self.store.get("tools", self.name)
        with patch.object(local, "input_matches", return_value=False):
            with self.assertRaises(GatewayError) as changed:
                await self.store.put("tools", self.name, dict(current, enabled=False, timeout_ms=5), tag)
            self.assertEqual(changed.exception.status, 422)
            await self.store.put("tools", self.name, dict(current, enabled=False), tag)
        self.assertEqual(await self.store.resolve([self.name]), {})

    async def test_boolean_and_numeric_constraints_are_distinct_in_discovery_and_import(self):
        def declaration(value):
            schema = {"type": "object", "properties": {"precision": {"enum": [value]}}}
            return {"tools": {self.name: dict(self.tool, output_schema=schema)}}

        await self.store.import_config({"groups": self.data["groups"], **declaration(1)})
        self.assertEqual((await self.store.import_config(declaration(Decimal("1.0"))))["skipped"], 1)
        difference = await self.store.discover(declaration(True), dry_run=True)
        self.assertEqual(difference["differences"][f"tools.{self.name}"], ["output_schema"])
        options = {"update": True, "preview_key": b"sample"}
        preview = await self.store.import_config(declaration(True), dry_run=True, **options)
        self.assertEqual((preview["updated"], preview["skipped"]), (1, 0))
        await self.store.import_config(declaration(True), preview_token=preview["preview_token"], **options)
        stored, _ = await self.store.get("tools", self.name)
        self.assertIs(stored["output_schema"]["properties"]["precision"]["enum"][0], True)

    async def test_admin_page_streams_with_a_cumulative_budget_and_one_lookahead(self):
        first, second = self.source + "_a", self.source + "_b"
        source = {"kind": "http", "endpoint_ref": "env:TEST_API_URL"}
        await self.store.import_config({"sources": {first: source, second: source}})
        with patch.dict(os.environ, MCP_MAX_RESPONSE_BYTES="240"):
            with self.assertRaises(GatewayError) as oversized:
                await self.store.page("sources", 2, after=self.source)
            self.assertEqual((oversized.exception.status, oversized.exception.code), (413, "CATALOG_TOO_LARGE"))
            rows, cursor, _ = await self.store.page("sources", 1, after=self.source)
            self.assertEqual([row["source_key"] for row in rows], [first])
            self.assertEqual(cursor, first)
            self.assertEqual((await self.store.page("sources", 1, after=cursor))[0][0]["source_key"], second)
            self.assertTrue(await self.store.ready())

    async def test_execution_retains_remote_input_declarations_with_references(self):
        def referenced(keyword):
            return {"type": "object", "$defs": {"id": {"type": "string"}},
                    "properties": {"id": {"anyOf": [{keyword: "#/$defs/id"}]}}}

        tools = {}
        for index, keyword in enumerate(("$ref", "$dynamicRef", "$recursiveRef")):
            tools[self.name + str(index)] = dict(self.tool, kind="mcp", source_key=self.source,
                                                target={"remote_name": "lookup"}, input_schema=referenced(keyword))
        await legacy.registered(self, self.source)
        await self.store.import_config({
            "groups": self.data["groups"],
            "tools": tools,
        })
        projected = await self.store.resolve(list(tools), execution=True)
        for name in tools:
            self.assertEqual(projected[name]["input_schema"], tools[name]["input_schema"])

    async def test_remote_source_etag_and_impact_confirmation(self):
        source = await legacy.registered(self, self.source)
        candidate = dict(self.tool, kind="mcp", source_key=self.source, target={"remote_name": "lookup"})
        await self.store.put("groups", self.group, {"enabled": True}, "*")
        _, before = await self.store.get("sources", self.source)
        updated = legacy.approve(self, self.source, "SECOND_URL")
        _, after = await self.store.put("sources", self.source, updated, before)
        for config in [candidate, {**candidate, "source_key": self.source + "_missing"}, self.tool]:
            with self.subTest(source_key=config.get("source_key")), self.assertRaises(GatewayError) as stale:
                await self.store.put("tools", self.name, config, "*", source_etag=before)
            self.assertEqual(stale.exception.status, 412)
        await self.store.put("tools", self.name, candidate, "*", source_etag=after)
        rows = await self.store.configs_for_tools([self.name])
        UUID(rows[self.name].pop("id"))
        self.assertEqual(rows, {
            self.name: {"source_key": self.source, "target": {"remote_name": "lookup"},
                        "side_effects": candidate["side_effects"]},
        })
        impact = await self.store.source_impact(self.source)
        self.assertEqual(impact, {self.name: (await self.store.get("tools", self.name))[1]})
        await self.store.put("tools", self.name + "_off", {**candidate, "enabled": False}, "*", source_etag=after)
        self.assertEqual(await self.store.source_impact(self.source), impact)
        legacy.approve(self, self.source, "FIRST_URL")
        for names in (None, {}, {self.name + "_other": impact[self.name]}, {self.name: str(uuid4())}):
            with self.subTest(names=names), self.assertRaises(GatewayError) as stale:
                await self.store.put("sources", self.source, source, after, confirmed_tools=names)
            self.assertEqual(stale.exception.status, 412)
        preview = await self.store.import_config(
            {"sources": {self.source: source}}, update=True, dry_run=True, preview_key=b"sample",
        )
        self.assertEqual(preview["affected_tools"], [self.name])
        legacy.approve(self, self.source, "SECOND_URL")
        await self.store.put("tools", self.name + "_extra", candidate, "*", source_etag=after)
        legacy.approve(self, self.source, "FIRST_URL")
        with self.assertRaises(GatewayError) as stale:
            await self.store.import_config(
                {"sources": {self.source: source}}, update=True, preview_key=b"sample",
                preview_token=preview["preview_token"],
            )
        self.assertEqual(stale.exception.status, 412)
        with self.assertRaises(GatewayError) as stale:
            await self.store.put("sources", self.source, source, after, confirmed_tools=impact)
        self.assertEqual(stale.exception.status, 412)
        current, new_etag = await self.store.put(
            "sources", self.source, source, after, confirmed_tools=await self.store.source_impact(self.source),
        )
        self.assertEqual(current["endpoint_ref"], "env:FIRST_URL")
        self.assertNotEqual(after, new_etag)

    async def test_source_lock_protects_activation_and_discovery_save(self):
        await legacy.registered(self, self.source)
        candidate = dict(self.tool, kind="mcp", source_key=self.source, target={"remote_name": "lookup"})
        await self.store.put("groups", self.group, {"enabled": True}, "*")
        _, etag = await self.store.get("sources", self.source)
        _, tag = await self.store.put("tools", self.name, {**candidate, "enabled": False}, "*", source_etag=etag)
        async with await psycopg.AsyncConnection.connect(_DSN) as conn:
            await conn.execute("SELECT 1 FROM kora_mcp.tool_source WHERE source_key=%s FOR UPDATE", (self.source,))
            with self.assertRaises(GatewayError) as locked:
                await self.store.put("tools", self.name, candidate, tag, source_etag=etag)
            self.assertEqual(locked.exception.status, 412)
            with self.assertRaises(GatewayError) as locked:
                await self.store.put("tools", self.name + "_new", candidate, "*", source_etag=etag)
            self.assertEqual(locked.exception.status, 412)
        self.assertEqual(await self.store.source_impact(self.source), {})

    async def test_streaming_budget_and_execution_projection(self):
        candidate = dict(self.tool, kind="mcp", source_key=self.source, target={"remote_name": "lookup"},
                         input_schema={"type": "object", "description": "示" * 12000})
        names = [self.name + "_one", self.name + "_two", self.name + "_three"]
        await legacy.registered(self, self.source)
        await self.store.import_config({
            "groups": self.data["groups"],
            "tools": {name: candidate for name in names},
        })
        with patch.dict(os.environ, MCP_MAX_RESPONSE_BYTES="4096"):
            with self.assertRaises(GatewayError) as oversized:
                await self.store.resolve(names)
            self.assertEqual((oversized.exception.status, oversized.exception.code), (413, "CATALOG_TOO_LARGE"))
            # Early exit from streaming must not poison the pool.
            self.assertTrue(await self.store.ready())
            projected = await self.store.resolve(names, execution=True)
            self.assertEqual(set(projected), set(names))
            self.assertIsNone(projected[names[0]]["input_schema"])
            self.assertNotIn("description", projected[names[0]])
            self.assertIn("output_schema", projected[names[0]])
            self.assertNotIn("input_schema", (await self.store.configs_for_tools(names))[names[0]])
