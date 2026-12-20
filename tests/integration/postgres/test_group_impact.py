"""Single-group activation must bind exactly the membership the operator saw."""

import os
from unittest.mock import patch

import psycopg
import yaml
from jsonschema import Draft202012Validator

from tests.support import PROJECT_ROOT
from tests.support.integrations import IntegrationCase, running_gateway
from tests.support.management import ADMIN, TEST_DSN, tool_path


class GroupImpactTests(IntegrationCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.data["tools"][self.remote]["side_effects"] = True
        self.document = yaml.safe_dump(self.data).encode()

    async def preview(self):
        result = await self.client.get(self.group_path + "?impact=true", headers=ADMIN)
        self.assertEqual(result.status_code, 200, result.text[:300])
        return result.json()["affected_tools"], {
            **ADMIN, "If-Match": result.headers["etag"], "X-Impact-Token": result.json()["impact_token"],
        }

    async def restore(self, headers, status):
        result = await self.client.put(self.group_path, headers=headers, json={"enabled": True})
        self.assertEqual(result.status_code, status, result.text)
        if status != 200:
            current = await self.client.get(self.group_path, headers=ADMIN)
            self.assertFalse(current.json()["config"]["enabled"])
            self.assertEqual(current.headers["etag"], headers["If-Match"])
        return result

    @running_gateway
    async def test_confirmation_binds_etag_member_revision_and_shared_source(self):
        await self.disable_group(self.client)
        path = await tool_path(self.remote)
        tool = await self.client.get(path, headers=ADMIN)
        source_tag = tool.json()["source_etag"]
        config = dict(tool.json()["config"], enabled=True, side_effects=True,
                      target={"method": "POST", "path": "/orders"})
        headers = {**ADMIN, "If-Match": tool.headers["etag"], "If-Source-Match": source_tag}
        registered = await self.client.put(path, headers=headers, json=config)
        self.assertEqual(registered.status_code, 200)
        members, first = await self.preview()
        self.assertEqual(members, [
            {"name": self.active, "source_key": None, "side_effects": False},
            {"name": self.remote, "source_key": self.source, "side_effects": True},
        ])
        self.assertEqual(await self.selection(self.active, self.remote), {})
        missing = await self.restore({**ADMIN, "If-Match": first["If-Match"]}, 428)
        self.assertEqual(missing.json()["code"], "IMPACT_REQUIRED")
        source = "/admin/v1/sources/" + self.source
        foreign = await self.client.get(source + "?impact=true", headers=ADMIN)
        await self.restore({**first, "X-Impact-Token": foreign.json()["impact_token"]}, 412)

        # A same-name retarget leaves all three displayed fields unchanged.
        config["target"]["path"] = "/reservations"
        headers["If-Match"] = registered.headers["etag"]
        changed = await self.client.put(path, headers=headers, json=config)
        self.assertEqual(changed.status_code, 200)
        await self.restore(first, 412)
        same, second = await self.preview()
        self.assertEqual(same, members)
        self.assertNotEqual(first["X-Impact-Token"], second["X-Impact-Token"])

        source_detail = await self.client.get(source + "?impact=true", headers=ADMIN)
        saved = await self.client.put(source, json={"kind": "http", "endpoint_ref": "env:UPDATED"},
            headers={**ADMIN, "If-Match": source_tag, "X-Impact-Token": source_detail.json()["impact_token"]})
        self.assertEqual(saved.status_code, 200)
        await self.restore(second, 412)
        _, fresh = await self.preview()
        with patch.dict(os.environ, UPDATED="https://changed.example.invalid"):
            await self.restore(fresh, 412)
            same, moved = await self.preview()
            self.assertEqual(same, members)
            self.assertNotEqual(moved["X-Impact-Token"], fresh["X-Impact-Token"])
        await self.restore(fresh, 200)
        self.assertIn(self.active, await self.selection(self.active))
        next_tag = await self.disable_group(self.client)
        await self.restore({**fresh, "If-Match": next_tag}, 412)

    @running_gateway
    async def test_empty_confirmation_expires_in_both_directions(self):
        self.group_path = "/admin/v1/groups/" + self.other
        tag = await self.disable_group(self.client)
        members, empty = await self.preview()
        self.assertEqual(members, [])
        tool = await self.client.get(await tool_path(self.other_remote), headers=ADMIN)
        source_tag = tool.json()["source_etag"]
        tool_tag = await self.switch(self.other_remote, True, tool.headers["etag"], source_tag)
        await self.restore(empty, 412)
        _, nonempty = await self.preview()
        await self.switch(self.other_remote, False, tool_tag, source_tag)
        await self.restore(nonempty, 412)
        await self.restore({**ADMIN, "If-Match": tag}, 200)

    @running_gateway
    async def test_locked_member_prevents_racing_activation(self):
        await self.disable_group(self.client)
        _, conditions = await self.preview()
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute("SELECT name FROM kora_mcp.tool WHERE name = %s FOR UPDATE", (self.active,))
            await self.restore(conditions, 412)
        await self.restore(conditions, 200)

    @running_gateway
    async def test_bounded_impact_never_blocks_emergency_stop_or_unchanged_enabled_state(self):
        # One enabled fixture plus 4095 additional tools fits. One more must
        # reject the whole preview, never issue a token for a truncated list.
        prefix = self.active + "_"
        self.data["tools"].update({prefix + str(i): {} for i in range(1, 4097)})
        query = """
            INSERT INTO kora_mcp.tool (name, group_name, kind, description, enabled, timeout_ms, side_effects,
                                       input_schema, target)
            SELECT %s || n::text, group_name, kind, description, enabled, timeout_ms, side_effects,
                   input_schema, target FROM kora_mcp.tool
            CROSS JOIN generate_series(%s::int, %s::int) n WHERE name = %s
        """
        async with await psycopg.AsyncConnection.connect(TEST_DSN, autocommit=True) as conn:
            await conn.execute(query, (prefix, 1, 4095, self.active))
            members, preview = await self.preview()
            self.assertEqual(len(members), 4096)
            await conn.execute(query, (prefix, 4096, 4096, self.active))
        rejected = await self.client.get(self.group_path + "?impact=true", headers=ADMIN)
        self.assertEqual(rejected.status_code, 413)
        self.assertNotIn("impact_token", rejected.json())
        await self.restore({**ADMIN, "If-Match": preview["If-Match"]}, 200)
        tag = await self.disable_group(self.client)
        await self.restore({**preview, "If-Match": tag}, 413)

    @running_gateway
    async def test_impact_is_opt_in_and_matches_documented_group_detail(self):
        contract = yaml.safe_load((PROJECT_ROOT / "docs/api/admin.openapi.yaml").read_text(encoding="utf-8"))
        schema = contract["paths"]["/groups/{group_name}"]["get"]["responses"]["200"]["content"]["application/json"]
        validator = Draft202012Validator({"components": contract["components"], **schema["schema"]})
        for query in ("", "?impact=false", "?impact=true"):
            result = await self.client.get(self.group_path + query, headers=ADMIN)
            self.assertEqual(result.status_code, 200)
            validator.validate(result.json())
            for field in ("impact_token", "affected_tools"):
                self.assertEqual(field in result.json(), query == "?impact=true")
        for query in ("?impact=1", "?impact=false&impact=true", "?other=true"):
            result = await self.client.get(self.group_path + query, headers=ADMIN)
            self.assertEqual(result.status_code, 400)
        with patch.object(self.client._transport.app.state, "max_response", 160):
            limited = await self.client.get(self.group_path + "?impact=true", headers=ADMIN)
            self.assertEqual(limited.status_code, 413)
            self.assertNotIn("impact_token", limited.json())
        with patch("kora_mcp_store.records.read_budget", return_value=1):
            limited = await self.client.get(self.group_path + "?impact=true", headers=ADMIN)
            self.assertEqual(limited.status_code, 413)
            await self.disable_group(self.client)
