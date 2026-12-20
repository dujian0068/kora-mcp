"""A18. Register and call a read-only tool through the real administration and MCP endpoints."""

import json
import os
from unittest.mock import patch
from uuid import uuid4

import psycopg
import yaml
from psycopg import sql
from psycopg.conninfo import make_conninfo

from kora_mcp.adapters import database
from tests.support import PROJECT_ROOT
from tests.support.integrations import IntegrationCase, running_gateway
from tests.support.management import (
    ADMIN,
    CALLER,
    IMPORT_PATH,
    RESOLVE_PATH,
    TEST_DSN,
    YAML_HEADERS,
    selected_tools,
    tool_path,
)


class InventoryGatewayTests(IntegrationCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = self.source + "_db"
        self.name = self.remote + "_stock"
        self.schema = "inventory_" + uuid4().hex
        self.catalog = "/admin/v1/sources/" + self.key + "/catalog"
        example = yaml.safe_load((PROJECT_ROOT / "examples/database.yaml").read_text())
        self.record = example["sources"]["inventory_db"]
        self.config = dict(example["tools"]["inventory_by_sku"], group_name=self.group, source_key=self.key)

        self.conn = conn = await psycopg.AsyncConnection.connect(TEST_DSN, autocommit=True)
        self.addAsyncCleanup(conn.close)
        schema = sql.Identifier(self.schema)
        await conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addAsyncCleanup(conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        await conn.execute(sql.SQL("""
            CREATE TABLE {}.inventory (sku text, warehouse text, quantity integer, internal_note text)
        """).format(schema))
        await conn.execute(sql.SQL("""
            INSERT INTO {}.inventory VALUES ('A100', '上海', 3, 'private'), ('A100', '成都', 2, 'private'),
                                           ('A100', '武汉', 1, 'private'), ('B100', '北京', 5, 'private')
        """).format(schema))
        # Use a separate business connection to the disposable test database.
        # Include a unique marker to detect DSN leaks even for passwordless local sockets.
        info = conn.info
        self.marker = "business_" + uuid4().hex
        settings = info.get_parameters()
        settings.update(host=info.host, port=info.port, user=info.user, dbname=info.dbname,
                        application_name=self.marker)
        if info.password:
            settings["password"] = info.password
        settings.pop("passfile", None)
        settings.pop("service", None)
        binding = {
            "endpoint_ref": self.record["endpoint_ref"], "max_rows": 2, "timeout_ms": 3000,
            "queries": {"inventory_by_sku": {
                "schema": self.schema, "table": "inventory",
                "columns": ["sku", "warehouse", "quantity"], "filters": ["sku"],
            }},
        }
        self.configure(INVENTORY_DSN=make_conninfo(**settings), MCP_DATABASE_BINDINGS=json.dumps({self.key: binding}))

    @running_gateway
    async def test_approved_catalog_source_precondition_and_invalid_mappings(self):
        other = await self.client.get("/admin/v1/sources/" + self.source + "/catalog", headers=ADMIN)
        self.assertEqual(other.status_code, 400)
        tag = await self.source_record(self.key, self.record)
        result = await self.client.get(self.catalog, headers=ADMIN)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(self.marker, result.text)
        self.assertNotIn("internal_note", result.text)
        self.assertEqual(result.json()["source_etag"], tag)
        query, = result.json()["queries"]
        self.assertEqual(query["query_id"], "inventory_by_sku")
        self.assertTrue(query["available"])
        self.assertEqual([col["name"] for col in query["columns"]], ["sku", "warehouse", "quantity"])

        create = ADMIN
        missing = await self.client.post("/admin/v1/tools", headers=create, json={"name": self.name, "config": self.config})
        self.assertEqual(missing.status_code, 428)
        stale = await self.client.post("/admin/v1/tools", headers={**create, "If-Source-Match": f'"{uuid4()}"'},
                                      json={"name": self.name, "config": self.config})
        self.assertEqual(stale.status_code, 412)
        target = self.config["target"]
        for change in (
            {"side_effects": True}, {"target": dict(target, max_rows=3)}, {"input_schema": {"type": "object"}},
            {"target": dict(target, query_id="not_approved")}, {"target": dict(target, sql="SELECT 1")},
            {"target": dict(target, params={"internal_note": "sku"})},
        ):
            with self.subTest(change=change):
                invalid = await self.client.post("/admin/v1/tools", json={"name": self.name, "config": self.config | change},
                                                headers={**create, "If-Source-Match": tag})
                self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(await self.selection(self.name), {})
        await self.register(self.name, self.config, tag)
        detail = await self.client.get(await tool_path(self.name), headers=ADMIN)
        self.assertEqual(detail.json()["source_etag"], tag)
        self.assertNotIn(self.marker, detail.text)

    @running_gateway
    async def test_unsupported_filter_schema_never_registers(self):
        tag = await self.source_record(self.key, self.record)
        headers = {**ADMIN, "If-Source-Match": tag}
        for kind in ("array", "object", "null", "number", ["string", "integer"]):
            with self.subTest(kind=kind):
                self.config["input_schema"]["properties"]["sku"] = {"type": kind}
                response = await self.client.post("/admin/v1/tools", headers=headers, json={"name": self.name, "config": self.config})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(await self.selection(self.name), {})

    @running_gateway
    async def test_numeric_filters_are_exact_text_from_raw_mcp_requests_to_query_results(self):
        table = sql.Identifier(self.schema, "inventory")
        await self.conn.execute(sql.SQL("ALTER TABLE {} ADD price numeric").format(table))
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, price) VALUES
            ('exact', 1234567890.123456789), ('near', 1234567890.1234567),
            ('small', 1e-400), ('zero', 0), ('normal', 3.50)
        """).format(table))
        bindings = json.loads(os.environ["MCP_DATABASE_BINDINGS"])
        definition = bindings[self.key]["queries"]["inventory_by_sku"]
        definition.update(columns=["sku", "price"], filters=["price"])
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(bindings))
        self.config["target"]["params"] = {"price": "amount"}
        self.config["input_schema"] = {
            "type": "object", "properties": {"amount": {"type": "string"}},
            "required": ["amount"], "additionalProperties": False,
        }
        tag = await self.source_record(self.key, self.record)
        await self.register(self.name, dict(self.config, enabled=True), tag)
        tools = await self.selection(self.name)
        self.assertEqual(tools[self.name]["inputSchema"], self.config["input_schema"])
        for amount, row in (
            ("1234567890.123456789", ["exact", "1234567890.123456789"]),
            ("1234567890.1234567", ["near", "1234567890.1234567"]),
            ("1e-400", ["small", "0." + "0" * 399 + "1"]),
            ("0", ["zero", "0"]),
            ("+3.5", ["normal", "3.50"]),
        ):
            with self.subTest(amount=amount):
                result = await self.invoke(self.name, {"amount": amount})
                self.assertEqual(result["rows"], [row])
        # Build unquoted JSON tokens by hand. Otherwise the test client itself
        # would round the input before the MCP SDK got a chance to decode it.
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": self.name, "arguments": {"amount": "TOKEN"}}})
        headers = {**CALLER, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        for token in ("1234567890.123456789", "1e-400", "0", "3.50"):
            with self.subTest(token=token):
                body = request.replace('"TOKEN"', token).encode()
                response = await self.client.post("/mcp", content=body, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENT")

    @running_gateway
    async def test_mcp_normalizes_utc_filters_and_rejects_unrepresentable_input_or_output(self):
        table = sql.Identifier(self.schema, "inventory")
        await self.conn.execute(sql.SQL("ALTER TABLE {} ADD observed timestamp, ADD price numeric").format(table))
        await self.conn.execute(sql.SQL("""
            INSERT INTO {} (sku, observed, price) VALUES
            ('utc', '2026-12-13 00:00:00', '1.2300'), ('later', '2026-12-13 08:00:00', '2'),
            ('invalid', '2026-12-13 12:00:00', 'NaN')
        """).format(table))
        bindings = json.loads(os.environ["MCP_DATABASE_BINDINGS"])
        query = bindings[self.key]["queries"]["inventory_by_sku"]
        query.update(columns=["sku", "price", "observed"], filters=["observed"])
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(bindings))
        self.config["target"]["params"] = {"observed": "at"}
        self.config["input_schema"] = {
            "type": "object", "properties": {"at": {"type": "string"}},
            "required": ["at"], "additionalProperties": False,
        }
        tag = await self.source_record(self.key, self.record)
        await self.register(self.name, dict(self.config, enabled=True), tag)
        for at in ("2026-12-13T08:00:00+08:00", "2026-12-13T00:00:00Z"):
            found = await self.invoke(self.name, {"at": at})
            self.assertEqual(found["rows"], [["utc", "1.2300", "2026-12-13T00:00:00"]])
        await self.invoke(self.name, {"at": "2026-12-13T00:00:00.0000001Z"}, failure="INVALID_ARGUMENT")
        await self.invoke(self.name, {"at": "2026-12-13T12:00:00Z"}, failure="OUTPUT_INVALID")

    @running_gateway
    async def test_changed_policy_expires_drafts_and_suspends_only_affected_query_until_reapproved(self):
        source = "/admin/v1/sources/" + self.key
        policy = json.loads(os.environ["MCP_DATABASE_BINDINGS"])
        binding = policy[self.key]
        queries = binding["queries"]
        queries["stable"] = dict(queries["inventory_by_sku"])
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(policy))
        original = await self.source_record(self.key, self.record)
        tag = await self.register(self.name, self.config, original)
        alias = self.name + "_stable"
        stable = dict(self.config, enabled=True, target=dict(self.config["target"], query_id="stable"))
        await self.register(alias, stable, original)
        listed = await self.client.get("/admin/v1/tools", params={"source_key": self.key}, headers=ADMIN)
        row = next(item for item in listed.json()["items"] if item["name"] == self.name)
        self.assertEqual((row["etag"], row["source_etag"]), (tag, original))
        catalog = await self.client.get(self.catalog, headers={**ADMIN, "If-Source-Match": original})
        draft_tag = catalog.json()["source_etag"]
        self.assertEqual(draft_tag, original)
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(policy, sort_keys=True, indent=2))
        self.assertEqual((await self.client.get(source, headers=ADMIN)).headers["etag"], original)
        new_table = sql.Identifier(self.schema, "new_inventory")
        await self.conn.execute(sql.SQL("CREATE TABLE {} (sku text, quantity integer)").format(new_table))
        await self.conn.execute(sql.SQL("INSERT INTO {} VALUES ('B100', 777)").format(new_table))
        queries["inventory_by_sku"].update(table="new_inventory", columns=["sku", "quantity"])
        changed = json.dumps(policy)
        with patch.dict(os.environ, MCP_DATABASE_BINDINGS=changed):
            stale = await self.client.patch(await tool_path(self.name), json={"enabled": True},
                headers={**ADMIN, "If-Match": tag, "If-Source-Match": original})
            self.assertEqual(stale.status_code, 412, stale.text)
            self.data["tools"][self.name + "_draft"] = self.config
            stale = await self.client.post("/admin/v1/tools", json={"name": self.name + "_draft", "config": self.config},
                headers={**ADMIN, "If-Source-Match": draft_tag})
            self.assertEqual(stale.status_code, 412, stale.text)
            with patch.object(database, "catalog") as read:
                stale = await self.client.get(self.catalog, headers={**ADMIN, "If-Source-Match": original})
                self.assertEqual(stale.status_code, 412)
                read.assert_not_called()
        tag = await self.switch(self.name, True, tag, original)
        self.assertEqual((await self.invoke(self.name, {"sku": "B100"}))["rows"], [["B100", "北京", 5]])
        self.configure(MCP_DATABASE_BINDINGS=changed)
        self.assertEqual(set(await self.selection(self.name, alias)), {alias})
        await self.invoke(self.name, {"sku": "B100"}, failure="TOOL_UNAVAILABLE")
        current = await self.client.get(await tool_path(self.name), headers=ADMIN)
        self.assertEqual(current.headers["etag"], tag)
        self.assertTrue(current.json()["policy_changed"])
        self.assertNotIn("_query_digest", current.text)
        self.assertEqual(current.json()["database_query"]["table"], "new_inventory")
        refreshed = current.json()["source_etag"]
        self.assertNotEqual(refreshed, original)
        self.assertEqual((await self.client.get(source, headers=ADMIN)).headers["etag"], refreshed)
        self.assertEqual((await self.client.get(self.catalog, headers=ADMIN)).json()["source_etag"], refreshed)
        listed = await self.client.get("/admin/v1/tools", params={"source_key": self.key}, headers=ADMIN)
        rows = {item["name"]: item for item in listed.json()["items"]}
        self.assertTrue(rows[self.name]["policy_changed"])
        self.assertEqual(rows[self.name]["source_etag"], refreshed)
        self.assertNotIn("policy_changed", rows[alias])
        condition = {**ADMIN, "If-Match": tag, "If-Source-Match": refreshed}
        denied = await self.client.patch(await tool_path(self.name), json={"enabled": True}, headers=condition)
        self.assertEqual(denied.status_code, 412)
        approved = await self.client.put(await tool_path(self.name), json=current.json()["config"], headers=condition)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertNotIn("_query_digest", approved.text)
        self.assertEqual((await self.invoke(self.name, {"sku": "B100"}))["rows"], [["B100", 777]])
        # Reverting to the old policy on another replica cannot expose a different table.
        with patch.dict(os.environ, MCP_DATABASE_BINDINGS=json.dumps({self.key: dict(binding,
                queries={"inventory_by_sku": queries["stable"]})})):
            self.assertEqual(await self.selection(self.name), {})

    @running_gateway
    async def test_cross_source_move_and_import_bind_original_database_policy_and_activation(self):
        other_key = self.key + "_next"
        alias = self.name + "_batch"
        policy = json.loads(os.environ["MCP_DATABASE_BINDINGS"])
        policy[other_key] = json.loads(json.dumps(policy[self.key]))
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(policy))
        old = await self.source_record(self.key, self.record)
        new = await self.source_record(other_key, self.record)
        active = dict(self.config, enabled=True)
        tag = await self.register(self.name, active, old)
        await self.register(alias, active, old)
        change = dict(active, group_name=self.other, source_key=other_key)
        headers = {**ADMIN, "If-Match": tag, "If-Source-Match": new}
        body = yaml.safe_dump({"tools": {alias: change}}).encode()
        url = IMPORT_PATH + "?update=true"

        async def previews(names):
            move = await self.client.post(await tool_path(self.name) + "/move-preview", headers=headers, json=change)
            batch = await self.client.post(url, headers=YAML_HEADERS, content=body)
            self.assertEqual(move.json()["will_enable"], names[:1])
            self.assertEqual(batch.json()["will_enable"], names[1:])
            return move.json()["move_token"], batch.json()["preview_token"]

        original = await previews([])
        policy[self.key]["queries"]["inventory_by_sku"]["table"] = "changed"
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(policy))
        self.assertEqual(await self.selection(self.name, alias), {})
        fresh = await previews([self.name, alias])
        for before, after in zip(original, fresh):
            self.assertNotEqual(before, after)
        for (move, preview), status in [(original, 412), (fresh, 200)]:
            r = await self.client.put(await tool_path(self.name), json=change, headers={**headers, "X-Move-Token": move})
            self.assertEqual(r.status_code, status, r.text)
            r = await self.client.post(url + "&dry_run=false", content=body,
                headers={**YAML_HEADERS, "X-Preview-Token": preview})
            self.assertEqual(r.status_code, status, r.text)
            self.assertEqual(set(await self.selection(self.name, alias)),
                             set() if status == 412 else {self.name, alias})

    @running_gateway
    async def test_yaml_reconfirmation_detects_limits_and_legacy_rows_with_no_approval(self):
        tag = await self.source_record(self.key, self.record)
        config = dict(self.config, enabled=True)
        await self.register(self.name, config, tag)
        data = yaml.safe_dump({"tools": {self.name: config}}).encode()
        path = IMPORT_PATH + "?update=true"
        preview = await self.client.post(path, headers=YAML_HEADERS, content=data)
        self.assertEqual(preview.json()["skipped"], 1)
        policy = json.loads(os.environ["MCP_DATABASE_BINDINGS"])
        policy[self.key].update(timeout_ms=2500, max_rows=10)
        self.configure(MCP_DATABASE_BINDINGS=json.dumps(policy))
        old = {**YAML_HEADERS, "X-Preview-Token": preview.json()["preview_token"]}
        stale = await self.client.post(path + "&dry_run=false", headers=old, content=data)
        self.assertEqual(stale.status_code, 412)
        for legacy in (False, True):
            if legacy:
                await self.conn.execute("UPDATE kora_mcp.tool SET target = target - '_query_digest' WHERE name = %s",
                                        (self.name,))
            self.assertEqual(await self.selection(self.name), {})
            pending = await self.client.post(path, headers=YAML_HEADERS, content=data)
            self.assertEqual(pending.json()["will_enable"], [self.name])
            self.assertEqual(pending.json()["updated"], 1)
            review, = pending.json()["database_queries"]
            self.assertEqual(review["source_key"], self.key)
            self.assertEqual(review["tools"], [self.name])
            self.assertEqual(review["query"]["table"], "inventory")
            self.assertEqual(review["query"]["max_rows"], 10)
            self.assertNotIn(self.marker, pending.text)
            fresh = {**YAML_HEADERS, "X-Preview-Token": pending.json()["preview_token"]}
            saved = await self.client.post(path + "&dry_run=false", headers=fresh, content=data)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertIn(self.name, await self.selection(self.name))

    @running_gateway
    async def test_visibility_execution_and_emergency_stop_after_revocation(self):
        source_tag = await self.source_record(self.key, self.record)
        tag = await self.register(self.name, self.config, source_tag)
        args = {"sku": "A100"}
        with patch.object(database, "invoke", wraps=database.invoke) as upstream:
            self.assertEqual(await self.selection(self.name), {})
            await self.invoke(self.name, args, failure="TOOL_UNAVAILABLE")
            tag = await self.switch(self.name, True, tag, source_tag)
            selected = await self.selection(self.name)
            self.assertTrue(selected[self.name]["annotations"]["readOnlyHint"])
            batch = await self.client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.name]))
            self.assertTrue(batch.json()["all_valid"])
            for hidden in (self.marker, self.key, self.schema, "INVENTORY_DSN", "inventory_by_sku"):
                self.assertNotIn(hidden, batch.text)
                self.assertNotIn(hidden, str(selected))
            upstream.assert_not_called()
            result = await self.invoke(self.name, args)
            self.assertEqual((result["row_count"], len(result["rows"]), result["truncated"]), (2, 2, True))
            self.assertEqual(result["columns"], ["sku", "warehouse", "quantity"])
            self.assertNotIn("private", str(result))
            self.assertNotIn(self.marker, str(result))
            await self.invoke(self.name, {**args, "sql": "DELETE FROM inventory"}, failure="INVALID_ARGUMENT")
            tag = await self.switch(self.name, False, tag, source_tag)
            await self.invoke(self.name, args, failure="TOOL_UNAVAILABLE")
            self.assertEqual(await self.selection(self.name), {})
            tag = await self.switch(self.name, True, tag, source_tag)
            result = await self.invoke(self.name, {"sku": "B100"})
            self.assertEqual(result["rows"], [["B100", "北京", 5]])
            self.assertFalse(result["truncated"])
            upstream.reset_mock()
            with patch.dict(os.environ, MCP_DATABASE_BINDINGS="{}"):
                self.assertEqual(await self.selection(self.name), {})
                await self.invoke(self.name, args, failure="TOOL_UNAVAILABLE")
                self.assertEqual((await self.client.get(self.catalog, headers=ADMIN)).status_code, 422)
                stale = await self.client.patch(await tool_path(self.name), json={"enabled": False},
                    headers={**ADMIN, "If-Match": tag, "If-Source-Match": source_tag})
                self.assertEqual(stale.status_code, 412, stale.text)
                detail = await self.client.get(await tool_path(self.name), headers=ADMIN)
                self.assertTrue(detail.json()["config"]["enabled"])
                revoked_tag = detail.json()["source_etag"]
                self.assertNotEqual(revoked_tag, source_tag)
                tag = await self.switch(self.name, False, tag, revoked_tag)
                restart = await self.client.patch(await tool_path(self.name), json={"enabled": True},
                    headers={**ADMIN, "If-Match": tag, "If-Source-Match": revoked_tag})
                self.assertEqual(restart.status_code, 422)
            self.assertEqual(await self.selection(self.name), {})
            upstream.assert_not_called()
            detail = await self.client.get(await tool_path(self.name), headers=ADMIN)
            self.assertEqual(detail.json()["source_etag"], source_tag)
            await self.switch(self.name, True, tag, source_tag)
            self.assertEqual((await self.invoke(self.name, args))["row_count"], 2)
