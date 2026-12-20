"""Check precision across registry writes, discovery, dispatch and emergency stops."""

import json
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
import yaml
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tests.support.integrations import IntegrationCase
from tests.support.management import (
    ADMIN,
    CALLER,
    IMPORT_PATH,
    RESOLVE_PATH,
    TEST_DSN,
    YAML_HEADERS,
    gateway,
    remote,
    selected_tools,
    tool_id,
    tool_path,
)


class GatewayCase(IntegrationCase):
    @asynccontextmanager
    async def started(self):
        async with gateway() as self.client:
            await self.publish(self.client)
            yield


class LegacyRouteChecks(GatewayCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.calls = []

        def fake_http(request):
            self.calls.append(request.method)
            return httpx.Response(200, json={"ok": True})

        self.configure(fake_http, TEST_API_URL="https://sample.invalid", MCP_SOURCE_REFS="TEST_API_URL")

    async def legacy_row(self):
        # Model an old stored declaration, never a valid new management write.
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute("""
                UPDATE kora_mcp.tool SET enabled=true,
                  input_schema='{"type":"object","properties":{"amount":{"type":"number","minimum":1e-400}}}'::jsonb
                WHERE name=%s
            """, (self.remote,))

    async def test_invalid_remote_definition_cannot_be_called_by_name(self):
        async with self.started():
            await self.legacy_row()
            result = await self.rpc("tools/call", {"name": self.remote, "arguments": {}})
        self.assertEqual(self.calls, [], result)
        self.assertEqual(result["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    async def test_invalid_remote_definition_does_not_break_other_preflight_items(self):
        async with self.started():
            await self.legacy_row()
            names = [self.active, self.remote, "server_status"]
            reply = await self.client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools(names))
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual([i["id"] for i in reply.json()["items"]], (await selected_tools(names))["ids"])
        self.assertEqual([i["valid"] for i in reply.json()["items"]], [True, False, False])
        self.assertEqual(reply.json()["items"][1]["code"], "TOOL_UNAVAILABLE")

    async def test_invalid_remote_definition_does_not_break_tools_list(self):
        async with self.started():
            await self.legacy_row()
            names = [self.active, self.remote, "server_status"]
            msg = await self.rpc("tools/list", headers={"X-MCP-Tool-Names": ",".join(names)})
        self.assertIn("result", msg)
        self.assertEqual([t["name"] for t in msg["result"]["tools"]], [self.active])

    async def test_only_bad_name_still_has_a_per_item_failure(self):
        async with self.started():
            await self.legacy_row()
            reply = await self.client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.remote]))
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.json(), {"all_valid": False, "items": [
                {"id": await tool_id(self.remote), "valid": False, "code": "TOOL_UNAVAILABLE"},
            ]})
            self.assertEqual(await self.selection(self.remote), {})
            self.assertEqual((await self.client.get("/readyz")).status_code, 200)
        self.assertEqual(self.calls, [])

    async def test_switch_off_does_not_depend_on_reading_the_invalid_schema(self):
        async with self.started():
            await self.legacy_row()
            page = await self.client.get("/admin/v1/tools", headers=ADMIN, params={"group_name": self.group})
            row = next(r for r in page.json()["items"] if r["name"] == self.remote)
            reply = await self.client.patch(await tool_path(self.remote),
                headers={**ADMIN, "If-Match": row["etag"], "If-Source-Match": row["source_etag"]},
                json={"enabled": False})
        self.assertEqual((reply.status_code, reply.content), (204, b""))
        self.assertNotEqual(reply.headers["etag"], row["etag"])
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            result = await conn.execute("SELECT enabled FROM kora_mcp.tool WHERE name=%s", (self.remote,))
            self.assertEqual(await result.fetchone(), (False,))

    async def test_legacy_stop_checks_both_tags_and_requires_repair_before_restart(self):
        async with self.started():
            await self.legacy_row()
            path = await tool_path(self.remote)
            self.assertEqual((await self.client.get(path, headers=ADMIN)).status_code, 422)
            page = await self.client.get("/admin/v1/tools", headers=ADMIN, params={"group_name": self.group})
            row = next(r for r in page.json()["items"] if r["name"] == self.remote)
            headers = {**ADMIN, "If-Match": row["etag"], "If-Source-Match": row["source_etag"]}
            off = {"enabled": False}
            for key in ("If-Match", "If-Source-Match"):
                for condition, status in (({k: v for k, v in headers.items() if k != key}, 428),
                                          ({**headers, key: f'"{uuid4()}"'}, 412)):
                    reply = await self.client.patch(path, headers=condition, json=off)
                    self.assertEqual(reply.status_code, status, reply.text)
            stopped = await self.client.patch(path, headers=headers, json=off)
            self.assertEqual(stopped.status_code, 204)
            self.assertEqual((await self.client.patch(path, headers=headers, json=off)).status_code, 412)
            headers["If-Match"] = stopped.headers["etag"]
            denied = await self.client.patch(path, headers=headers, json={"enabled": True})
            self.assertEqual((denied.status_code, denied.json()["code"]), (422, "INVALID_CONFIG"))
            saved = await self.client.put(path, headers=headers, json=remote(self.group, self.source))
            self.assertEqual(saved.status_code, 200, saved.text)
            await self.switch(self.remote, True, saved.headers["etag"], row["source_etag"])
            self.assertEqual(await self.invoke(self.remote, {}), {"ok": True})
        self.assertEqual(self.calls, ["GET"])


class NumericConfigChecks(GatewayCase):
    async def test_yaml_exponents_and_quoted_decimals_are_distinct_at_preview_and_commit(self):
        async with self.started():
            name = self.remote + "_enum"
            tool = remote(self.group, self.source)
            self.data["tools"][name] = tool
            tool["input_schema"]["properties"] = {"value": {"enum": "RAW"}}
            template = yaml.safe_dump({"tools": {name: tool}})
            invalid = template.replace("RAW", "[1e-400]")
            rejected = await self.client.post(IMPORT_PATH, headers=YAML_HEADERS, content=invalid.encode())
            self.assertEqual((rejected.status_code, rejected.json()["code"]), (422, "INVALID_CONFIG"))
            raw = template.replace("RAW", '[1e-6, 1.00E+23, "1e-400", "1234567890.123456789"]').encode()
            preview = await self.client.post(IMPORT_PATH, headers=YAML_HEADERS, content=raw)
            self.assertEqual(preview.json()["schema_literals"], {"number": 2, "string": 2})
            self.assertNotIn("1234567890", preview.text)
            confirmed = {**YAML_HEADERS, "X-Preview-Token": preview.json()["preview_token"]}
            saved = await self.client.post(IMPORT_PATH + "?dry_run=false", headers=confirmed, content=raw)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotIn("schema_literals", saved.json())
            detail = await self.client.get(await tool_path(name), headers=ADMIN)
            schema = json.loads(detail.content, parse_float=Decimal)["config"]["input_schema"]
            self.assertEqual(schema["properties"]["value"]["enum"],
                             [Decimal("1e-6"), 10**23, "1e-400", "1234567890.123456789"])

    async def upload(self, original, *, update=False, token=None):
        name = self.remote + "_values"
        tool = remote(self.group, self.source)
        tool["input_schema"]["properties"] = {"count": {"type": "integer", "minimum": "RAW"}}
        self.data["tools"][name] = tool
        data = yaml.safe_dump({"tools": {name: tool}}, allow_unicode=True).replace("RAW", original)
        query = "?dry_run=true&update=true" if update else "?dry_run=false"
        headers = YAML_HEADERS
        if token:
            query = "?dry_run=false&update=true"
            headers = {**headers, "X-Preview-Token": token}
        return await self.client.post(IMPORT_PATH + query, headers=headers, content=data.encode())

    async def test_same_scientific_notation_is_idempotent_after_jsonb_storage(self):
        async with self.started():
            first = await self.upload("1.0e+23")
            second = await self.upload("1.0e+23")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["skipped"], 1)

    async def test_distinct_large_numbers_produce_an_update(self):
        async with self.started():
            first = await self.upload("99999999999999991611392")
            second = await self.upload("1.0e+23", update=True)
            applied = await self.upload("1.0e+23", token=second.json()["preview_token"])
            repeated = await self.upload("100000000000000000000000")
            self.assertEqual(applied.json()["updated"], 1)
            self.assertEqual(repeated.json()["skipped"], 1)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual((second.json()["updated"], second.json()["skipped"]), (1, 0))

    async def test_adjacent_decimals_have_distinct_previews_and_survive_both_discovery_apis(self):
        self.configure(TEST_API_URL="https://sample.invalid", MCP_SOURCE_REFS="TEST_API_URL")
        async with self.started():
            before, after = "1234567890.123456789000000000000001", "1234567890.123456789000000000000002"
            self.assertEqual((await self.upload(before)).status_code, 200)
            same = await self.upload(before + "000", update=True)
            changed = await self.upload(after, update=True)
            self.assertEqual((same.json()["skipped"], changed.json()["updated"]), (1, 1))
            token = changed.json()["preview_token"]
            self.assertEqual((await self.upload(before, token=token)).status_code, 412)
            self.assertEqual((await self.upload(after, token=token)).json()["updated"], 1)
            name = self.remote + "_values"
            detail = await self.client.get(await tool_path(name), headers=ADMIN)
            tag = detail.headers["etag"]
            source = detail.json()["source_etag"]
            await self.switch(name, True, tag, source)
            batch = await self.client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([name]))
            listing = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={**CALLER, "Accept": "application/json, text/event-stream", "X-MCP-Tool-Names": name})
            checked = json.loads(batch.content, parse_float=Decimal)["items"][0]
            listed = json.loads(listing.content, parse_float=Decimal)["result"]["tools"][0]
            for definition in (checked, listed):
                minimum = definition["inputSchema"]["properties"]["count"]["minimum"]
                self.assertIs(type(minimum), Decimal)
                self.assertEqual(minimum, Decimal(after))
            self.assertEqual(int(listing.headers["content-length"]), len(listing.content))


class DatabaseInputChecks(GatewayCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        schema_name = "review_" + uuid4().hex
        schema = sql.Identifier(schema_name)
        table = sql.Identifier(schema_name, "counters")
        conn = await psycopg.AsyncConnection.connect(TEST_DSN, autocommit=True)
        self.addAsyncCleanup(conn.close)
        await conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addAsyncCleanup(conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        await conn.execute(sql.SQL("CREATE TABLE {} (quantity bigint)").format(table))
        await conn.execute(sql.SQL("INSERT INTO {} VALUES (9007199254740993),(9007199254740992),(7)").format(table))
        self.key = self.source + "_db"
        self.name = self.remote + "_db"
        self.record = {"kind": "database", "endpoint_ref": "env:REVIEW_DSN"}
        info = conn.info
        settings = dict(host=info.host, user=info.user, dbname=info.dbname, port=info.port)
        if info.password:
            settings["password"] = info.password
        binding = {"endpoint_ref": "env:REVIEW_DSN", "max_rows": 2, "timeout_ms": 3000,
                   "queries": {"read_count": {"schema": schema_name, "table": "counters",
                                              "columns": ["quantity"], "filters": ["quantity"]}}}
        self.configure(REVIEW_DSN=make_conninfo(TEST_DSN, **settings),
                       MCP_DATABASE_BINDINGS=json.dumps({self.key: binding}))

    def tool(self, multiple):
        return {"kind": "database", "source_key": self.key, "group_name": self.group, "enabled": True,
                "description": "测试整数筛选", "timeout_ms": 3000, "side_effects": False,
                "input_schema": {"type": "object", "required": ["i"], "additionalProperties": False,
                                 "properties": {"i": {"type": "integer", "multipleOf": multiple}}},
                "target": {"query_id": "read_count", "params": {"quantity": "i"}, "max_rows": 2}}

    async def query(self, value, multiple):
        async with self.started():
            tag = await self.source_record(self.key, self.record)
            await self.register(self.name, self.tool(multiple), tag)
            await self.selection(self.name)
            response = await self.rpc("tools/call", {"name": self.name, "arguments": {"i": value}})
        result = response["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    async def test_integer_multiple_rejects_odd_bigint(self):
        failed, body = await self.query(9007199254740993, 2)
        self.assertEqual((failed, body.get("code")), (True, "INVALID_ARGUMENT"))

    async def test_decimal_notation_of_same_multiple_also_rejects_odd_bigint(self):
        with patch("kora_mcp.adapters.database.query.connection") as connect:
            failed, body = await self.query(9007199254740993, Decimal("2.0"))
            connect.assert_not_called()
        self.assertEqual((failed, body.get("code")), (True, "INVALID_ARGUMENT"), body)

    async def test_exact_integer_multiple_of_seven_cents_is_accepted(self):
        failed, body = await self.query(7, Decimal("0.07"))
        self.assertFalse(failed, body)
        self.assertEqual(body["rows"], [[7]])

    async def test_rejected_preview_is_not_logged_as_success(self):
        async with self.started():
            await self.source_record(self.key, self.record)
            payload = yaml.safe_dump({"tools": {self.name: self.tool(2)}})
            with patch.object(self.client._transport.app.state, "max_response", 240), self.assertLogs("kora_mcp") as logs:
                res = await self.client.post(IMPORT_PATH, headers=YAML_HEADERS, content=payload.encode())
            absent = await self.client.get(await tool_path(self.name), headers=ADMIN)
            self.assertEqual(absent.status_code, 404)
        self.assertEqual(res.status_code, 413, res.text)
        rows = [line for line in logs.output if "registration=import " in line]
        self.assertEqual(len(rows), 1)
        self.assertIn("request_id=" + res.headers["x-request-id"], rows[0])
        self.assertIn("created=0 updated=0 skipped=0 failed=1 failure=CATALOG_TOO_LARGE", rows[0])
