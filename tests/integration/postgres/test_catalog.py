"""Tool summaries, write preconditions and schema fidelity on PostgreSQL."""

import json
from decimal import Decimal
from uuid import uuid4

import yaml
from jsonschema import Draft202012Validator

from tests.support import PROJECT_ROOT
from tests.support.management import ADMIN, CALLER, RESOLVE_PATH, ManagementCase, gateway, selected_tools, tool_path


class CatalogTests(ManagementCase):
    async def test_filtered_pagination_and_cursor_integrity(self):
        async with gateway() as client:
            await self.publish(client)
            path = "/admin/v1/tools"
            params = {"limit": 2, "group_name": self.group}
            first = (await client.get(path, headers=ADMIN, params=params)).json()
            self.assertEqual([item["name"] for item in first["items"]], [self.active, self.disabled])
            self.assertFalse(first["items"][1]["enabled"])
            self.assertEqual(set(first["items"][0]), {"id", "name", "group_name", "side_effects", "description", "enabled", "kind", "etag"})
            self.assertEqual(first["items"][0]["kind"], "local")
            detail = await client.get(path + "/" + first["items"][0]["id"], headers=ADMIN)
            self.assertEqual(first["items"][0]["etag"], detail.headers["etag"])
            cursor = first["next_cursor"]
            page = {**params, "cursor": cursor}
            second = (await client.get(path, headers=ADMIN, params=page)).json()
            self.assertEqual([item["name"] for item in second["items"]], [self.remote])
            self.assertIsNone(second["next_cursor"])
            tampered = ("A" if cursor[0] != "A" else "B") + cursor[1:]
            for change in ({"cursor": tampered}, {"group_name": self.other}, {"source_key": self.source}):
                invalid = await client.get(path, headers=ADMIN, params={**page, **change})
                self.assertEqual(invalid.status_code, 400)
            exact = await client.get(path, headers=ADMIN, params={**params, "source_key": self.source})
            self.assertEqual([item["name"] for item in exact.json()["items"]], [self.remote])

    async def test_switch_is_bound_to_listed_mapping_and_source(self):
        source = f"/admin/v1/sources/{self.source}"
        async with gateway() as client:
            await self.publish(client)
            path = await tool_path(self.remote)

            async def list_conditions():
                response = await client.get("/admin/v1/tools", headers=ADMIN,
                                            params={"group_name": self.group, "source_key": self.source})
                row, = response.json()["items"]
                self.assertEqual((row["name"], row["kind"], row["enabled"]), (self.remote, "http", False))
                return {**ADMIN, "If-Match": row["etag"], "If-Source-Match": row["source_etag"]}

            original = await list_conditions()
            # Change the target only. Even an identical visible summary is stale.
            config = dict(self.data["tools"][self.remote], target={"method": "GET", "path": "/orders"})
            saved = await client.put(path, headers=original, json=config)
            self.assertEqual(saved.status_code, 200, saved.text)
            denied = await client.patch(path, headers=original, json={"enabled": True})
            self.assertEqual(denied.status_code, 412, denied.text)
            after_mapping = await list_conditions()
            self.assertEqual(after_mapping["If-Match"], saved.headers["etag"])
            changed = await client.put(source, headers={**ADMIN, "If-Match": after_mapping["If-Source-Match"]},
                                       json={"kind": "http", "endpoint_ref": "env:NEW_API_URL"})
            self.assertEqual(changed.status_code, 200, changed.text)
            denied = await client.patch(path, headers=after_mapping, json={"enabled": True})
            self.assertEqual(denied.status_code, 412, denied.text)
            reviewed = await list_conditions()
            self.assertEqual(reviewed["If-Source-Match"], changed.headers["etag"])
            self.assertEqual(reviewed["If-Match"], after_mapping["If-Match"])
            enabled = await client.patch(path, headers=reviewed, json={"enabled": True})
            self.assertEqual(enabled.status_code, 200, enabled.text)

    async def test_unknown_put_parameters_never_write_or_rotate_etag(self):
        async with gateway() as client:
            await self.publish(client)
            for path in (self.group_path, f"/admin/v1/sources/{self.source}", await tool_path(self.active)):
                original = await client.get(path, headers=ADMIN)
                headers = {**ADMIN, "If-Match": original.headers["etag"]}
                config = original.json()["config"]
                change = {"enabled": False} if "enabled" in config else {"endpoint_ref": "env:NEW_API_URL"}
                for query in ("dry_run=true", "update=true", "unexpected", "dry_run=false&dry_run=true"):
                    result = await client.put(path + "?" + query, headers=headers, json=config | change)
                    self.assertEqual(result.status_code, 400, result.text)
                current = await client.get(path, headers=ADMIN)
                self.assertEqual(current.headers["etag"], original.headers["etag"])
                self.assertEqual(current.json()["config"], config)

    async def test_etags_block_duplicate_create_and_stale_update(self):
        async with gateway() as client:
            body = {"enabled": True}
            headers = {**ADMIN, "If-None-Match": "*"}
            missing = await client.put(self.group_path, headers=ADMIN, json=body)
            self.assertEqual(missing.status_code, 428)
            created = await client.put(self.group_path, headers=headers, json=body)
            self.assertEqual(created.status_code, 201)
            duplicate = await client.put(self.group_path, headers=headers, json=body)
            self.assertEqual(duplicate.status_code, 412)
            current = await self.disable_group(client)
            stale = await client.put(self.group_path, json=body,
                                     headers={**ADMIN, "If-Match": created.headers["etag"]})
            self.assertEqual(stale.status_code, 412)
            saved = await client.get(self.group_path, headers=ADMIN)
            self.assertEqual(saved.headers["etag"], current)
            self.assertFalse(saved.json()["config"]["enabled"])

    async def test_move_requires_confirmation_bound_to_both_groups_and_contents(self):
        target = f"/admin/v1/groups/{self.other}"
        async with gateway() as client:
            await self.publish(client)
            path = await tool_path(self.active)
            original = await client.get(path, headers=ADMIN)
            headers = {**ADMIN, "If-Match": original.headers["etag"]}
            change = dict(original.json()["config"], group_name=self.other)

            async def preview(from_enabled, to_enabled):
                reply = await client.post(path + "/move-preview", headers=headers, json=change)
                self.assertEqual(reply.status_code, 200, reply.text)
                result = reply.json()
                token = result.pop("move_token")
                self.assertEqual(result, {
                    "name": self.active, "from_group": self.group, "to_group": self.other,
                    "from_enabled": from_enabled, "to_enabled": to_enabled,
                    "will_enable": [self.active] if to_enabled and not from_enabled else [],
                })
                return {**headers, "X-Move-Token": token}

            before = await preview(True, True)
            await self.disable_group(client)
            rejected = await client.put(path, headers=headers, json=change)
            self.assertEqual(rejected.status_code, 428, rejected.text)
            self.assertEqual(rejected.json()["code"], "MOVE_PREVIEW_REQUIRED")
            self.assertEqual((await client.put(path, headers=before, json=change)).status_code, 412)

            approved = await preview(False, True)
            for enabled in (False, True):
                current = await client.get(target, headers=ADMIN)
                saved = await client.put(target, headers={**ADMIN, "If-Match": current.headers["etag"]},
                                         json={"enabled": enabled})
                self.assertEqual(saved.status_code, 200, saved.text)
                if not enabled:
                    await preview(False, False)
            self.assertEqual((await client.put(path, headers=approved, json=change)).status_code, 412)
            approved = await preview(False, True)
            modified = await client.put(path, headers=approved, json=dict(change, enabled=False))
            self.assertEqual(modified.status_code, 412)
            check = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.active]))
            self.assertFalse(check.json()["all_valid"])
            saved = await client.put(path, headers=approved, json=change)
            self.assertEqual(saved.status_code, 200, saved.text)
            check = await client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools([self.active]))
            self.assertTrue(check.json()["all_valid"])
            self.assertEqual((await client.put(path, headers=approved, json=change)).status_code, 412)

    async def test_move_preview_checks_remote_source_and_rejects_its_later_change(self):
        async with gateway() as client:
            await self.publish(client)
            path = await tool_path(self.remote)
            original = await client.get(path, headers=ADMIN)
            headers = {**ADMIN, "If-Match": original.headers["etag"], "If-Source-Match": original.json()["source_etag"]}
            change = dict(original.json()["config"], group_name=self.other, enabled=True)
            bad = dict(change, source_key="missing_" + uuid4().hex)
            response = await client.post(path + "/move-preview", headers=headers, json=bad)
            self.assertEqual(response.status_code, 412, response.text)
            source_path = f"/admin/v1/sources/{self.source}"
            source = await client.get(source_path, headers=ADMIN)
            source_tag = source.headers["etag"]
            bad = dict(change, kind="mcp", target={"remote_name": "lookup"})
            response = await client.post(path + "/move-preview", json=bad,
                                         headers={**headers, "If-Source-Match": source_tag})
            self.assertEqual(response.status_code, 422, response.text)
            with self.assertLogs("kora_mcp") as logs:
                preview = await client.post(path + "/move-preview", headers=headers, json=change)
            self.assertEqual(preview.status_code, 200, preview.text)
            entries = [line for line in logs.output if "registration=" in line]
            self.assertEqual(len(entries), 1)
            self.assertIn("dry_run=true unit=record created=0 updated=1", entries[0])
            self.assertNotIn(preview.json()["move_token"], entries[0])
            changed = dict(source.json()["config"], endpoint_ref="env:UPDATED_URL")
            saved = await client.put(source_path, headers={**ADMIN, "If-Match": source_tag}, json=changed)
            self.assertEqual(saved.status_code, 200, saved.text)
            headers["X-Move-Token"] = preview.json()["move_token"]
            stale = await client.put(path, headers=headers, json=change)
            self.assertEqual(stale.status_code, 412, stale.text)

    async def test_patch_only_changes_switch_even_with_large_schema_integers(self):
        schema = {"type": "object", "properties": {"id": {"type": "integer", "const": 9007199254740993}}}
        self.data["tools"][self.remote]["output_schema"] = schema
        self.document = yaml.safe_dump(self.data).encode()
        async with gateway() as client:
            await self.publish(client)
            path = await tool_path(self.remote)
            original = await client.get(path, headers=ADMIN)
            config = original.json()["config"]
            self.assertEqual(config["output_schema"], schema)
            headers = {**ADMIN, "If-Match": original.headers["etag"], "If-Source-Match": original.json()["source_etag"]}
            bad = await client.patch(path, headers={**ADMIN, "If-None-Match": "*"}, json={"enabled": True})
            self.assertEqual(bad.status_code, 400, bad.text)
            for body in ({"enabled": 1}, {"enabled": True, "output_schema": {}}, {}):
                bad = await client.patch(path, headers=headers, json=body)
                self.assertEqual(bad.status_code, 400, bad.text)
            for enabled in (True, False):
                changed = await client.patch(path, headers=headers, json={"enabled": enabled})
                self.assertEqual(changed.status_code, 200, changed.text)
                fresh = await client.get(path, headers=ADMIN)
                self.assertEqual(fresh.json()["config"], dict(config, enabled=enabled))
                self.assertEqual(changed.json(), {"id": fresh.json()["id"], "name": self.remote, "config": fresh.json()["config"]})
                stale = await client.patch(path, headers=headers, json={"enabled": not enabled})
                self.assertEqual(stale.status_code, 412)
                headers["If-Match"] = changed.headers["etag"]

    async def test_schema_decimal_rejection_is_atomic_and_normal_numbers_round_trip(self):
        async with gateway() as client:
            await self.publish(client)
            path = await tool_path(self.remote)
            original = await client.get(path, headers=ADMIN)
            config = original.json()["config"]
            config["input_schema"]["properties"] = {
                "amount": {"type": "number", "maximum": "raw_decimal"},
                "order_id": {"type": "integer", "const": 9007199254740993},
            }
            headers = {**ADMIN, "Content-Type": "application/json", "If-Match": original.headers["etag"],
                       "If-Source-Match": original.json()["source_etag"]}

            async def write(value):
                body = json.dumps(config).replace('"raw_decimal"', value)
                return await client.put(path, headers=headers, content=body)

            rejected = await write("1e-400")
            self.assertEqual(rejected.status_code, 422)
            self.assertEqual(rejected.json()["code"], "INVALID_CONFIG")
            current = await client.get(path, headers=ADMIN)
            self.assertEqual(current.headers["etag"], original.headers["etag"])
            self.assertEqual(current.json(), original.json())
            for raw in ("12345.67", "1234567890.123456789", "1.000000000000000000000000000001"):
                stored = await write(raw)
                self.assertEqual(stored.status_code, 200, stored.text)
                headers["If-Match"] = stored.headers["etag"]
                for response in (stored, await client.get(path, headers=ADMIN)):
                    fields = json.loads(response.content, parse_float=Decimal)["config"]["input_schema"]["properties"]
                    self.assertEqual(fields["amount"]["maximum"], Decimal(raw))
                    self.assertEqual(fields["order_id"]["const"], 9007199254740993)

    async def test_catalog_matches_documented_row_conditions(self):
        contract = yaml.safe_load((PROJECT_ROOT / "docs/api/admin.openapi.yaml").read_text(encoding="utf-8"))
        validator = Draft202012Validator({
            "components": contract["components"], "$ref": "#/components/schemas/ToolList",
        })
        async with gateway() as client:
            await self.publish(client)
            result = await client.get("/admin/v1/tools", headers=ADMIN, params={"group_name": self.group})
            self.assertEqual(result.status_code, 200)
            page = result.json()
            self.assertEqual({row["kind"] for row in page["items"]}, {"local", "http"})
            validator.validate(page)
