"""Local tool identity is stable across management, moves and publication."""

import yaml

from kora_mcp.local import discover
from tests.support.management import ADMIN, IMPORT_PATH, YAML_HEADERS, ManagementCase, gateway, tool_path


class LocalBindingTests(ManagementCase):
    async def test_existing_alias_keeps_its_handler_even_when_disabled_or_moved(self):
        async with gateway() as client:
            await self.publish(client)
            for name in (self.active, self.disabled):
                path = await tool_path(name)
                original = await client.get(path, headers=ADMIN)
                headers = {**ADMIN, "If-Match": original.headers["etag"]}
                # Use a real installed handler and its matching input schema.
                clock = dict(discover()["tools"]["get_current_time"], group_name=self.group)
                changed = await client.put(path, json=clock, headers=headers)
                move = await client.post(path + "/move-preview", headers=headers,
                                         json=dict(clock, group_name=self.other))
                for response in (changed, move):
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn("绑定已固定", response.text)
                current = await client.get(path, headers=ADMIN)
                self.assertEqual(current.headers["etag"], original.headers["etag"])
                self.assertEqual(current.json(), original.json())

                config = dict(original.json()["config"], description="计算器别名", timeout_ms=1750)
                saved = await client.put(path, json=config, headers=headers)
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json()["config"], config)
                stale = await client.put(path, json=clock, headers=headers)
                self.assertEqual(stale.status_code, 412, stale.text)

    async def test_changing_tool_type_cannot_replace_a_local_binding(self):
        async with gateway() as client:
            await self.publish(client)
            for before, after in ((self.active, self.remote), (self.remote, self.active)):
                path = await tool_path(before)
                original = await client.get(path, headers=ADMIN)
                headers = {**ADMIN, "If-Match": original.headers["etag"]}
                if after == self.remote:
                    source = await client.get(f"/admin/v1/sources/{self.source}", headers=ADMIN)
                    headers["If-Source-Match"] = source.headers["etag"]
                rejected = await client.put(path, headers=headers, json=self.data["tools"][after])
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertIn("绑定已固定", rejected.text)
                current = await client.get(path, headers=ADMIN)
                self.assertEqual(current.headers["etag"], original.headers["etag"])

    async def test_update_import_rejects_rebinding_without_applying_other_changes(self):
        async with gateway() as client:
            await self.publish(client)
            path = IMPORT_PATH + "?update=true"
            tools = {
                self.active: dict(self.data["tools"][self.active], description="仅改说明"),
                self.disabled: dict(discover()["tools"]["get_current_time"], group_name=self.group),
            }
            body = yaml.safe_dump({"tools": tools}, allow_unicode=True).encode()
            paths = [await tool_path(key) for key in tools]
            originals = [await client.get(url, headers=ADMIN) for url in paths]
            preview = await client.post(path, headers=YAML_HEADERS, content=body)
            submit = await client.post(path + "&dry_run=false", content=body,
                                       headers={**YAML_HEADERS, "X-Preview-Token": "0" * 64})
            for response in (preview, submit):
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("绑定已固定", response.text)
            for url, original in zip(paths, originals):
                current = await client.get(url, headers=ADMIN)
                self.assertEqual(current.headers["etag"], original.headers["etag"])
                self.assertEqual(current.json(), original.json())
