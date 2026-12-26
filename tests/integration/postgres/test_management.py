"""End-to-end management tests. Use a disposable MCP_TEST_DATABASE_URL."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import psycopg
import yaml

from kora_mcp import adapters, local
from kora_mcp.core.errors import GatewayError
from kora_mcp.local import registry as local_registry
from kora_mcp_store import records
from tests.support import PROJECT_ROOT, legacy
from tests.support.management import (
    ADMIN,
    ADMIN_TOKEN,
    CALLER,
    IMPORT_PATH,
    RESOLVE_PATH,
    TEST_DSN,
    YAML_HEADERS,
    ManagementCase,
    gateway,
    selected_tools,
    tool_path,
)


class ManagementTests(ManagementCase):
    async def test_yaml_preview_explicit_import_and_update(self):
        async with gateway() as client:
            preview = await client.post(IMPORT_PATH, headers=YAML_HEADERS, content=self.document)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertTrue(preview.json()["dry_run"])
            self.assertEqual(preview.json()["created"], 7)
            self.assertEqual((await client.get(self.group_path, headers=ADMIN)).status_code, 404)
            await self.publish(client)
            change = yaml.safe_dump({"groups": {self.group: {"enabled": False}}}).encode()
            conflict = await client.post(f"{IMPORT_PATH}?dry_run=false", headers=YAML_HEADERS, content=change)
            self.assertEqual(conflict.status_code, 412)
            preview = await client.post(f"{IMPORT_PATH}?update=true", headers=YAML_HEADERS, content=change)
            self.assertEqual(preview.json()["updated"], 1)
            self.assertTrue((await client.get(self.group_path, headers=ADMIN)).json()["config"]["enabled"])
            headers = {**YAML_HEADERS, "X-Preview-Token": preview.json()["preview_token"]}
            saved = await client.post(f"{IMPORT_PATH}?update=true&dry_run=false", headers=headers, content=change)
            self.assertEqual(saved.json()["updated"], 1)
            self.assertFalse((await client.get(self.group_path, headers=ADMIN)).json()["config"]["enabled"])
            unchanged = await client.get(await tool_path(self.active), headers=ADMIN)
            self.assertTrue(unchanged.json()["config"]["enabled"])

    async def test_registration_counts_after_transaction_outcome(self):
        original_write = records.write

        async def fail_after_write(*args, **kwargs):
            await original_write(*args, **kwargs)
            raise GatewayError(503, "STORE_UNAVAILABLE", "模拟事务中止")

        logs = self.enterContext(self.assertLogs("kora_mcp"))
        async with gateway() as client:
            preview = await client.post(IMPORT_PATH, headers=YAML_HEADERS, content=self.document)
            with patch.object(records, "write", side_effect=fail_after_write) as write:
                failed = await client.post(f"{IMPORT_PATH}?dry_run=false", headers=YAML_HEADERS, content=self.document)
                write.assert_awaited_once()
            self.assertEqual(failed.status_code, 503)
            source = await client.get(f"/admin/v1/sources/{self.source}", headers=ADMIN)
            self.assertEqual(source.status_code, 404)
            await self.publish(client)
            await client.post(f"{IMPORT_PATH}?dry_run=false", headers=YAML_HEADERS, content=self.document)
            await self.disable_group(client)
        entries = [entry for entry in logs.output if "registration=" in entry]
        self.assertEqual(len(entries), 5)
        self.assertIn("registration=import dry_run=true unit=record created=7 updated=0 skipped=0 failed=0",
                      entries[0])
        self.assertIn("request_id=" + failed.headers["x-request-id"], entries[1])
        self.assertIn("unit=record created=0 updated=0 skipped=0 failed=7 failure=STORE_UNAVAILABLE", entries[1])
        self.assertIn("dry_run=false unit=record created=7 updated=0 skipped=0 failed=0", entries[2])
        self.assertIn("created=0 updated=0 skipped=7 failed=0", entries[3])
        self.assertIn("registration=put.groups dry_run=false unit=record created=0 updated=1 skipped=0 failed=0",
                      entries[4])
        for secret in (self.source, self.active, ADMIN_TOKEN, preview.json()["preview_token"], "TEST_API_URL"):
            self.assertNotIn(secret, str(entries))

    async def test_bootstrap_validation_failure_counts_unprocessed_entries(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "rejected.yaml"
            groups = {self.group: {"enabled": "private-value"}, self.other: {"enabled": True}}
            config.write_text(yaml.safe_dump({"groups": groups}), encoding="utf-8")
            with self.assertLogs("kora_mcp") as logs, self.assertRaises(GatewayError) as error:
                async with gateway(config):
                    self.fail("Invalid bootstrap must stop startup")
            self.assertEqual(error.exception.code, "INVALID_CONFIG")
        entries = [entry for entry in logs.output if "registration=" in entry]
        self.assertEqual(len(entries), 1)
        self.assertIn("registration=bootstrap dry_run=false unit=record", entries[0])
        self.assertIn("created=0 updated=0 skipped=0 failed=2 failure=INVALID_CONFIG", entries[0])
        for secret in (self.group, self.other, "private-value", directory):
            self.assertNotIn(secret, entries[0])

    async def test_bootstrap_only_fills_missing_records_on_restart(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "bootstrap.yaml"
            config.write_text(yaml.safe_dump({"groups": self.data["groups"]}), encoding="utf-8")
            async with gateway(config) as client:
                tag = await self.disable_group(client)
                missing = await client.get(await tool_path(self.active), headers=ADMIN)
                self.assertEqual(missing.status_code, 404)
            config.write_bytes(self.document)
            with self.assertLogs("kora_mcp") as logs, self.assertRaises(GatewayError) as conflict:
                async with gateway(config):
                    self.fail("A new tool cannot depend on a conflicting group declaration")
            self.assertEqual(conflict.exception.status, 412)
            self.assertIn(f"groups.{self.group}", conflict.exception.message)
            self.assertIn("created=0 updated=0 skipped=0 failed=7 failure=PRECONDITION_FAILED", str(logs.output))
            self.assertNotIn(self.group, str(logs.output))
            # Retrying with the actual group switch must still insert every
            # missing record. The failed attempt rolled back the entire batch.
            self.data["groups"][self.group]["enabled"] = False
            config.write_text(yaml.safe_dump(self.data), encoding="utf-8")
            with self.assertLogs("kora_mcp") as logs:
                async with gateway(config) as client:
                    group = await client.get(self.group_path, headers=ADMIN)
                    self.assertEqual(group.headers["etag"], tag)
                    self.assertFalse(group.json()["config"]["enabled"])
                    tool = await client.get(await tool_path(self.active), headers=ADMIN)
                    self.assertTrue(tool.json()["config"]["enabled"])
            self.assertIn("registration=bootstrap dry_run=false unit=record created=5 updated=0 skipped=2 failed=0",
                          str(logs.output))
            # After all tools exist the old file is only a restart, not a request
            # to validate or restore the admin's former switch.
            config.write_bytes(self.document)
            async with gateway(config) as client:
                self.assertEqual((await client.get(self.group_path, headers=ADMIN)).headers["etag"], tag)

    async def test_local_example_enable_disable_and_restart(self):
        example = PROJECT_ROOT / "examples" / "local.yaml"
        data = yaml.safe_load(example.read_text(encoding="utf-8"))
        prefix = "local_" + uuid4().hex[:16] + "_"
        self.data = {
            "groups": {prefix + name: group for name, group in data["groups"].items()},
            "tools": {prefix + name: dict(tool, group_name=prefix + tool["group_name"])
                      for name, tool in data["tools"].items()},
        }
        names = list(self.data["tools"])
        defaults = {
            "calculator", "get_current_time", "convert_timezone", "date_calculate",
            "calculate_valuation", "calculate_market_metrics", "simulate_portfolio", "calculate_performance",
        }
        all_tools = defaults | {"parse_document"}
        self.assertEqual(set(names), {prefix + name for name in all_tools})
        headers = {**CALLER, "Accept": "application/json, text/event-stream"}

        async def check_visible(client, expected):
            checked = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools(names))
            self.assertEqual(checked.status_code, 200, checked.text)
            items = checked.json()["items"]
            self.assertEqual([item["id"] for item in items], (await selected_tools(names))["ids"])
            valid = [item["name"] for item in items if item["valid"]]
            self.assertEqual(set(valid), {prefix + name for name in expected})
            self.assertEqual(checked.json()["all_valid"], len(valid) == len(names))
            for item in items:
                if not item["valid"]:
                    self.assertEqual(item["code"], "TOOL_UNAVAILABLE")
            listed = await client.post("/mcp", headers={**headers, "X-MCP-Tool-Names": ",".join(names)},
                                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual([tool["name"] for tool in listed.json()["result"]["tools"]], valid)

        async def set_enabled(client, resource, name, enabled):
            path = await tool_path(prefix + name) if resource == "tools" else f"/admin/v1/{resource}/{prefix}{name}"
            current = await client.get(path, headers=ADMIN)
            self.assertEqual(current.status_code, 200, current.text)
            config = current.json()["config"]
            self.assertEqual(config["enabled"], not enabled)
            changed = await client.put(path, headers={**ADMIN, "If-Match": current.headers["etag"]},
                                       json=dict(config, enabled=enabled))
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertNotEqual(current.headers["etag"], changed.headers["etag"])

        with TemporaryDirectory() as directory, patch.dict(
            os.environ, MCP_DOCUMENT_ROOT=directory,
        ), patch.object(local, "invoke", new_callable=AsyncMock) as invoke:
            config = Path(directory) / "local.yaml"
            config.write_text(yaml.safe_dump(self.data, allow_unicode=True), encoding="utf-8")
            async with gateway(config) as client:
                await check_visible(client, defaults)
                await set_enabled(client, "tools", "parse_document", True)
                await check_visible(client, all_tools)
                await set_enabled(client, "groups", "math", False)
                await check_visible(client, all_tools - {"calculator"})
                result = await client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": prefix + "calculator", "arguments": {"expression": "1+2"}},
                })
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
                await set_enabled(client, "tools", "parse_document", False)
                await check_visible(client, defaults - {"calculator"})
            async with gateway(config) as client:
                await check_visible(client, defaults - {"calculator"})
                group = await client.get(f"/admin/v1/groups/{prefix}math", headers=ADMIN)
                self.assertFalse(group.json()["config"]["enabled"])
            invoke.assert_not_called()

    async def test_management_and_runtime_credentials_are_separate(self):
        async with gateway() as client:
            for headers, status in (({}, 401), (CALLER, 404)):
                self.assertEqual((await client.get(self.group_path, headers=headers)).status_code, status)
                denied = await client.post(f"{IMPORT_PATH}?dry_run=false", content=self.document,
                                           headers={**headers, "Content-Type": "application/yaml"})
                self.assertEqual(denied.status_code, status)
            self.assertEqual((await client.get(self.group_path, headers=ADMIN)).status_code, 404)
            body = await selected_tools(["server_status"])
            self.assertEqual((await client.post(RESOLVE_PATH, headers=ADMIN, json=body)).status_code, 401)
            self.assertEqual((await client.post(RESOLVE_PATH, headers=CALLER, json=body)).status_code, 200)
            denied = await client.post("/mcp", headers=ADMIN, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(denied.status_code, 401)
        async with gateway(admin_token="") as client:
            self.assertEqual((await client.get(self.group_path, headers=CALLER)).status_code, 404)

    async def test_group_disable_immediately_blocks_agent_discovery_and_execution(self):
        async with gateway() as client:
            await self.publish(client)
            names = [self.active, self.disabled]
            headers = {**CALLER, "X-MCP-Tool-Names": ",".join(names), "Accept": "application/json, text/event-stream"}

            async def rpc(method, params):
                response = await client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                })
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

            call = {"name": self.active, "arguments": {"expression": "2+3", "precision": 0}}
            for enabled in (True, False):
                checked = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools(names))
                items = checked.json()["items"]
                self.assertEqual([item["id"] for item in items], (await selected_tools(names))["ids"])
                self.assertEqual([item["valid"] for item in items], [enabled, False])
                listing = (await rpc("tools/list", {}))["result"]["tools"]
                self.assertEqual([item["name"] for item in listing], [self.active] if enabled else [])
                result = await rpc("tools/call", call)
                if enabled:
                    self.assertEqual(result["result"]["structuredContent"]["value"], "5")
                    await self.disable_group(client)
                else:
                    self.assertEqual(items[0]["code"], "TOOL_UNAVAILABLE")
                    self.assertEqual(result["error"]["code"], -32602)
                    self.assertEqual(result["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    async def test_update_preview_binds_body_and_cannot_undo_emergency_disable(self):
        async with gateway() as client:
            await self.publish(client)
            tool = await tool_path(self.active)
            planned = dict(self.data["tools"][self.active], description="修改说明")
            body = yaml.safe_dump({"tools": {self.active: planned}}).encode()
            url = f"{IMPORT_PATH}?update=true"
            commit = url + "&dry_run=false"
            preview = (await client.post(url, headers=YAML_HEADERS, content=body)).json()
            self.assertEqual(preview["will_enable"], [])
            confirm = {**YAML_HEADERS, "X-Preview-Token": preview["preview_token"]}
            for headers, content, status in (
                (YAML_HEADERS, body, 428), (confirm, body + b"\n", 412),
                ({**confirm, "X-Preview-Token": "invalid"}, body, 412),
            ):
                attempt = await client.post(commit, headers=headers, content=content)
                self.assertEqual(attempt.status_code, status, attempt.text)
            original = await client.get(tool, headers=ADMIN)
            disabled = await client.put(tool, headers={**ADMIN, "If-Match": original.headers["etag"]},
                                        json=dict(original.json()["config"], enabled=False))
            self.assertEqual(disabled.status_code, 200, disabled.text)
            stale = await client.post(commit, headers=confirm, content=body)
            self.assertEqual(stale.status_code, 412, stale.text)
            current = await client.get(tool, headers=ADMIN)
            self.assertEqual(current.headers["etag"], disabled.headers["etag"])
            self.assertFalse(current.json()["config"]["enabled"])
            preview = (await client.post(url, headers=YAML_HEADERS, content=body)).json()
            self.assertEqual(preview["will_enable"], [self.active])
            confirm["X-Preview-Token"] = preview["preview_token"]
            saved = await client.post(commit, headers=confirm, content=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue((await client.get(tool, headers=ADMIN)).json()["config"]["enabled"])

    async def test_source_change_invalidates_discovery_and_requires_impact_confirmation(self):
        self.data["sources"][self.source] = await legacy.registered(self, self.source)
        for name in (self.remote, self.other_remote):
            self.data["tools"][name].update(kind="mcp", target={"remote_name": "lookup"})
        self.document = yaml.safe_dump(self.data).encode()
        source = f"/admin/v1/sources/{self.source}"
        async with gateway() as client:
            response = await client.post(IMPORT_PATH + "?dry_run=false", headers=YAML_HEADERS,
                                         content=yaml.safe_dump({"groups": self.data["groups"], "tools": self.data["tools"]}).encode())
            self.assertEqual(response.status_code, 200, response.text)
            tool = await tool_path(self.remote)
            with patch.object(adapters, "discovery_session") as session:
                session.return_value.__aenter__.return_value = AsyncMock(
                    return_value=([{"name": "lookup", "inputSchema": {"type": "object"}}], None))
                result = await client.post(source + "/discover", headers=ADMIN,
                                           json={"group_name": self.group, "public_names": {"lookup": self.remote}})
                self.assertEqual(result.status_code, 200, result.text)
                candidate = result.json()
            old = await client.get(source, headers=ADMIN)
            self.assertEqual(old.headers["etag"], candidate["source_etag"])
            changed = legacy.approve(self, self.source, "REPLACED_URL")
            saved = await client.put(source, headers={**ADMIN, "If-Match": old.headers["etag"]}, json=changed)
            self.assertEqual(saved.status_code, 200, saved.text)
            current = await client.get(tool, headers=ADMIN)
            self.assertEqual(current.json()["source_etag"], saved.headers["etag"])
            listed = await client.get("/admin/v1/tools", headers=ADMIN,
                                      params={"group_name": self.group, "source_key": self.source})
            row, = listed.json()["items"]
            self.assertEqual((row["kind"], row["etag"], row["source_etag"]),
                             ("mcp", current.headers["etag"], saved.headers["etag"]))
            payload = dict(candidate["items"][0]["config"], enabled=True)
            put = {**ADMIN, "If-Match": current.headers["etag"]}
            for tag, status in ((None, 428), (candidate["source_etag"], 412)):
                condition = {"If-Source-Match": tag} if tag else {}
                rejected = await client.patch(tool, headers={**put, **condition}, json={"enabled": True})
                self.assertEqual(rejected.status_code, status, rejected.text)
            for tag, status in ((None, 428), (candidate["source_etag"], 412), (saved.headers["etag"], 200)):
                if tag:
                    put["If-Source-Match"] = tag
                response = await client.put(tool, headers=put, json=payload)
                self.assertEqual(response.status_code, status, response.text)
            impact = await client.get(source + "?impact=true", headers=ADMIN)
            self.assertEqual(impact.json()["affected_tools"], [self.remote])
            headers = {**ADMIN, "If-Match": impact.headers["etag"]}
            revert = old.json()["config"]
            legacy.approve(self, self.source, "FIRST_URL")
            rejected = await client.put(source, headers=headers, json=revert)
            self.assertEqual(rejected.status_code, 412, rejected.text)
            headers["X-Impact-Token"] = impact.json()["impact_token"]
            legacy.approve(self, self.source, "REPLACED_URL")
            second = await tool_path(self.other_remote)
            previous = await client.get(second, headers=ADMIN)
            updated = await client.put(second, headers={**put, "If-Match": previous.headers["etag"]},
                                       json=dict(previous.json()["config"], enabled=True))
            self.assertEqual(updated.status_code, 200, updated.text)
            legacy.approve(self, self.source, "FIRST_URL")
            stale = await client.put(source, headers=headers, json=revert)
            self.assertEqual(stale.status_code, 412, stale.text)
            fresh = await client.get(source + "?impact=true", headers=ADMIN)
            self.assertEqual(fresh.json()["affected_tools"], [self.remote, self.other_remote])
            headers["X-Impact-Token"] = fresh.json()["impact_token"]
            accepted = await client.put(source, headers=headers, json=revert)
            self.assertEqual(accepted.status_code, 200, accepted.text)

    async def test_original_group_emergency_stop_invalidates_cross_group_import(self):
        async with gateway() as client:
            await self.publish(client)
            changes = {
                self.active: dict(self.data["tools"][self.active], group_name=self.other),
                self.disabled: dict(self.data["tools"][self.disabled], description="仅修改说明"),
            }
            body = yaml.safe_dump({"tools": changes}, allow_unicode=True).encode()
            url = IMPORT_PATH + "?update=true"

            async def check(visible):
                status = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.active]))
                self.assertEqual(status.json()["all_valid"], visible)
                result = await client.post("/mcp", headers={
                    **CALLER, "X-MCP-Tool-Names": self.active, "Accept": "application/json, text/event-stream"
                }, json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                    "name": self.active, "arguments": {"expression": "1+2", "precision": 0},
                }})
                if visible:
                    self.assertEqual(result.json()["result"]["structuredContent"]["value"], "3")
                else:
                    self.assertEqual(result.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")

            async def confirm(token):
                return await client.post(url + "&dry_run=false", content=body,
                                         headers={**YAML_HEADERS, "X-Preview-Token": token})

            await check(True)
            preview = (await client.post(url, headers=YAML_HEADERS, content=body)).json()
            self.assertEqual(preview["will_enable"], [])
            previous = await client.get(await tool_path(self.disabled), headers=ADMIN)
            await self.disable_group(client)
            await check(False)
            rejected = await confirm(preview["preview_token"])
            self.assertEqual(rejected.status_code, 412, rejected.text)
            unchanged = await client.get(await tool_path(self.disabled), headers=ADMIN)
            self.assertEqual(unchanged.headers["etag"], previous.headers["etag"])
            await check(False)
            fresh = (await client.post(url, headers=YAML_HEADERS, content=body)).json()
            self.assertNotEqual(fresh["preview_token"], preview["preview_token"])
            self.assertEqual(fresh["will_enable"], [self.active])
            saved = await confirm(fresh["preview_token"])
            self.assertEqual(saved.json()["updated"], 2)
            await check(True)

    async def test_retired_plugin_can_be_stopped_and_remains_off_after_restore(self):
        async with gateway() as client:
            await self.publish(client)
            path = await tool_path(self.active)
            original = await client.get(path, headers=ADMIN)
            headers = {**ADMIN, "If-Match": original.headers["etag"]}
            disabled = dict(original.json()["config"], enabled=False)
            with patch.dict(local_registry._handlers):
                local_registry._handlers.pop("math.calculate")
                illegal = await client.put(path, headers=headers, json=dict(disabled, description="另作修改"))
                self.assertEqual(illegal.status_code, 422, illegal.text)
                stopped = await client.put(path, headers=headers, json=disabled)
                self.assertEqual(stopped.status_code, 200, stopped.text)
                self.assertEqual(stopped.json()["config"], disabled)
                self.assertNotEqual(stopped.headers["etag"], headers["If-Match"])
                stale = await client.put(path, headers=headers, json=disabled)
                self.assertEqual(stale.status_code, 412)
                current = {**ADMIN, "If-Match": stopped.headers["etag"]}
                invalid = await client.put(path, headers=current, json=original.json()["config"])
                self.assertEqual(invalid.status_code, 422)
                invalid = await client.patch(path, headers=current, json={"enabled": True})
                self.assertEqual(invalid.status_code, 422)
            result = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.active]))
            self.assertFalse(result.json()["all_valid"])
            enabled = await client.put(path, headers=current, json=original.json()["config"])
            self.assertEqual(enabled.status_code, 200, enabled.text)

    async def test_projected_http_result_never_exposes_an_embedded_source_token(self):
        marker = "temporary-" + uuid4().hex
        source = self.data["sources"][self.source]
        source["secret_ref"] = "env:TEST_API_CREDENTIAL"
        self.data["tools"][self.remote].update(enabled=True, target={
            "method": "GET", "path": "/order", "response_fields": ["status"],
        })
        self.document = yaml.safe_dump(self.data).encode()
        with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps({self.source: source}),
                        TEST_API_CREDENTIAL=marker, TEST_API_URL="https://orders.invalid"):
            async with gateway() as client:
                await self.publish(client)
                replies = iter([
                    {"status": {"detail": ["Echo " + marker + " in a note"]}},
                    {"status": {"field_" + marker: 1}},
                    {"status": "ok", "excluded": marker},
                ])

                def upstream(request):
                    self.assertEqual(request.headers.get("Authorization"), "Bearer " + marker)
                    return httpx.Response(200, json=next(replies))

                def transport(**_):
                    return httpx.MockTransport(upstream)

                with patch.object(httpx, "AsyncHTTPTransport", transport), self.assertLogs(
                        "kora_mcp", level="INFO") as captured:
                    for index in range(3):
                        response = await client.post("/mcp", headers={
                            **CALLER, "Accept": "application/json, text/event-stream",
                            "X-MCP-Tool-Names": self.remote,
                        }, json={"jsonrpc": "2.0", "id": index, "method": "tools/call",
                                 "params": {"name": self.remote, "arguments": {}}})
                        self.assertNotIn(marker, response.text)
                        result = response.json()["result"]
                        if index < 2:
                            self.assertTrue(result["isError"])
                            self.assertEqual(json.loads(result["content"][0]["text"])["code"], "OUTPUT_INVALID")
                        else:
                            self.assertEqual(result["structuredContent"], {"status": "ok"})
                self.assertNotIn(marker, "\n".join(captured.output))

    async def test_unresolved_legacy_input_is_unavailable_for_check_discovery_and_call(self):
        self.data["tools"][self.remote]["enabled"] = True
        self.document = yaml.safe_dump(self.data).encode()
        with patch.dict(os.environ, MCP_SOURCE_REFS="TEST_API_URL", TEST_API_URL="https://orders.invalid"):
            async with gateway() as client:
                await self.publish(client)
                initial = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.remote]))
                self.assertTrue(initial.json()["all_valid"])
                # Simulate an old declaration saved before reference resolution was enforced.
                schema = {"type": "object", "properties": {"id": {"$ref": "#/$defs/order_id"}}}
                async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
                    await conn.execute("UPDATE kora_mcp.tool SET input_schema=%s::jsonb WHERE name=%s",
                                       (json.dumps(schema), self.remote))
                headers = {**CALLER, "Accept": "application/json, text/event-stream",
                           "X-MCP-Tool-Names": self.remote}
                with patch("kora_mcp.adapters.http.invoke", new_callable=AsyncMock) as upstream:
                    checked = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.remote]))
                    self.assertFalse(checked.json()["all_valid"])
                    listing = await client.post("/mcp", headers=headers,
                                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                    self.assertEqual(listing.json()["result"]["tools"], [])
                    result = await client.post("/mcp", headers=headers,
                                               json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                     "params": {"name": self.remote, "arguments": {}}})
                    self.assertEqual(result.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
                    upstream.assert_not_awaited()
