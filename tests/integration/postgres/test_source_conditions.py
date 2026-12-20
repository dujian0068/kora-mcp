"""Conditional edits and publication after a shared source changes."""

import json
import os
from unittest.mock import patch
from uuid import uuid4

import yaml

from kora_mcp import adapters
from kora_mcp.core.errors import GatewayError
from kora_mcp_store.store import Store
from tests.support import PROJECT_ROOT
from tests.support.integrations import IntegrationCase, running_gateway
from tests.support.management import ADMIN, IMPORT_PATH, TEST_DSN, YAML_HEADERS, remote, tool_path


class SourceConditionTests(IntegrationCase):
    @running_gateway
    async def test_same_endpoint_reference_changed_deployment_invalidates_all_reviewed_conditions(self):
        self.configure(MCP_SOURCE_REFS="TEST_API_URL", TEST_API_URL="https://trial.invalid")
        path = await tool_path(self.remote)
        source = "/admin/v1/sources/" + self.source
        detail = await self.client.get(path, headers=ADMIN)
        old = detail.json()["source_etag"]
        original = (await self.client.get(source, headers=ADMIN)).headers["etag"]
        self.assertEqual(old, original)
        headers = {**ADMIN, "If-Match": detail.headers["etag"], "If-Source-Match": old}
        config = dict(detail.json()["config"], enabled=True, group_name=self.other)
        move = await self.client.post(path + "/move-preview", headers=headers, json=config)
        url = IMPORT_PATH + "?update=true"
        body = yaml.safe_dump({"tools": {self.remote: config}}).encode()
        preview = await self.client.post(url, content=body, headers=YAML_HEADERS)
        self.configure(TEST_API_URL="https://live.invalid")
        fresh = (await self.client.get(source, headers=ADMIN)).headers["etag"]
        self.assertNotEqual(old, fresh)
        row = await self.client.get(path, headers=ADMIN)
        self.assertNotIn("live.invalid", row.text)
        self.assertEqual(row.json()["source_etag"], fresh)
        listed = await self.client.get("/admin/v1/tools", params={"source_key": self.source}, headers=ADMIN)
        self.assertTrue(all(item["source_etag"] == fresh for item in listed.json()["items"]))
        stale = await self.client.patch(path, json={"enabled": True}, headers=headers)
        self.assertEqual(stale.status_code, 412)
        stale = await self.client.put(path, json=config, headers={
            **headers, "If-Source-Match": fresh, "X-Move-Token": move.json()["move_token"]})
        self.assertEqual(stale.status_code, 412)
        stale = await self.client.post(url + "&dry_run=false", content=body,
            headers={**YAML_HEADERS, "X-Preview-Token": preview.json()["preview_token"]})
        self.assertEqual(stale.status_code, 412)
        self.assertFalse((await self.client.get(path, headers=ADMIN)).json()["config"]["enabled"])
        await self.switch(self.remote, True, detail.headers["etag"], fresh)

    @running_gateway
    async def test_mcp_preview_binds_address_but_not_bearer_value(self):
        key = self.source + "_mcp"
        record = {"kind": "mcp", "endpoint_ref": "env:REMOTE_URL", "secret_ref": "env:REMOTE_TOKEN"}
        self.configure(MCP_SOURCE_BINDINGS=json.dumps({key: record}),
                       REMOTE_URL="https://trial.invalid/mcp", REMOTE_TOKEN="one")
        tag = await self.source_record(key, record)
        source = "/admin/v1/sources/" + key
        self.configure(REMOTE_TOKEN="two")
        self.assertEqual((await self.client.get(source, headers=ADMIN)).headers["etag"], tag)
        self.configure(REMOTE_URL="https://live.invalid/mcp")
        with patch.object(adapters, "discovery_session") as upstream:
            stale = await self.client.post(source + "/discover", json={"group_name": self.group},
                                           headers={**ADMIN, "If-Source-Match": tag})
            self.assertEqual(stale.status_code, 412)
            upstream.assert_not_called()

    @running_gateway
    async def test_http_detail_creation_full_edit_and_enable_require_reviewed_source(self):
        path = await tool_path(self.remote)
        endpoint = "/admin/v1/sources/" + self.source
        old = await self.client.get(path, headers=ADMIN)
        source_tag = old.json()["source_etag"]
        self.assertEqual(old.json()["source_endpoint_ref"], "env:TEST_API_URL")
        config = dict(old.json()["config"], enabled=True, target={"method": "GET", "path": "/orders"})
        headers = {**ADMIN, "If-Match": old.headers["etag"]}
        new = self.remote + "_new"
        requests = (
            ("PUT", path, headers, config),
            ("POST", "/admin/v1/tools", ADMIN, {"name": new, "config": config}),
        )
        self.data["tools"][self.remote + "_new"] = config
        for method, route, conditions, body in requests:
            missing = await self.client.request(method, route, headers=conditions, json=body)
            self.assertEqual(missing.status_code, 428, missing.text)
        missing = await self.client.patch(path, headers=headers, json={"enabled": True})
        self.assertEqual(missing.status_code, 428)
        saved = await self.client.put(endpoint, headers={**ADMIN, "If-Match": source_tag},
                                      json={"kind": "http", "endpoint_ref": "env:LIVE"})
        self.assertEqual(saved.status_code, 200)
        for method, route, conditions, body in requests:
            stale = await self.client.request(method, route, headers={**conditions, "If-Source-Match": source_tag}, json=body)
            self.assertEqual(stale.status_code, 412, stale.text)
        current = await self.client.get(path, headers=ADMIN)
        self.assertEqual(current.headers["etag"], old.headers["etag"])
        self.assertEqual(current.json()["source_etag"], saved.headers["etag"])
        self.assertEqual(current.json()["source_endpoint_ref"], "env:LIVE")
        self.assertFalse(current.json()["config"]["enabled"])
        self.assertEqual((await self.client.get(await tool_path(new), headers=ADMIN)).status_code, 404)

    @running_gateway
    async def test_impact_invalidated_by_same_name_retarget_before_or_during_write(self):
        path = await tool_path(self.remote)
        endpoint = "/admin/v1/sources/" + self.source
        old = await self.client.get(path, headers=ADMIN)
        source_tag = old.json()["source_etag"]
        tool_tag = await self.switch(self.remote, True, old.headers["etag"], source_tag)
        preview = await self.client.get(endpoint + "?impact=true", headers=ADMIN)
        self.assertEqual(preview.json()["affected_tools"], [self.remote])
        store = Store(TEST_DSN)
        await store.open()
        self.addAsyncCleanup(store.close)
        before = await store.source_impact(self.source)
        config = dict(old.json()["config"], enabled=True, target={"method": "GET", "path": "/orders"})
        change = await self.client.put(path, headers={**ADMIN, "If-Match": tool_tag, "If-Source-Match": source_tag},
                                       json=config)
        self.assertEqual(change.status_code, 200)
        new_source = {"kind": "http", "endpoint_ref": "env:LIVE"}
        headers = {**ADMIN, "If-Match": source_tag, "X-Impact-Token": preview.json()["impact_token"]}
        # The API verifies the signature. The transaction independently compares
        # the locked rows, even if the tool changed just after signature validation.
        result = await self.client.put(endpoint, headers=headers, json=new_source)
        self.assertEqual(result.status_code, 412)
        with self.assertRaises(GatewayError) as stale:
            await store.put("sources", self.source, new_source, source_tag.strip('"'), confirmed_tools=before)
        self.assertEqual(stale.exception.status, 412)
        fresh = await self.client.get(endpoint + "?impact=true", headers=ADMIN)
        self.assertEqual(fresh.headers["etag"], source_tag)
        self.assertNotEqual(fresh.json()["impact_token"], headers["X-Impact-Token"])
        self.assertEqual(fresh.json()["affected_tools"], [self.remote])
        headers["X-Impact-Token"] = fresh.json()["impact_token"]
        self.assertEqual((await self.client.put(endpoint, headers=headers, json=new_source)).status_code, 200)

    @running_gateway
    async def test_initial_and_renamed_previews_bind_visible_source_before_remote_io(self):
        spec = (PROJECT_ROOT / "examples/orders.openapi.json").read_text()
        source = "/admin/v1/sources/" + self.source
        listed = (await self.client.get("/admin/v1/sources", headers=ADMIN)).json()["items"]
        item = next(row for row in listed if row["source_key"] == self.source)
        self.assertEqual(item["config"]["endpoint_ref"], "env:TEST_API_URL")
        tag = item["etag"]
        path = "/admin/v1/openapi/preview"
        headers = {**ADMIN, "If-Source-Match": tag}
        base = {"source_key": self.source, "document": spec}
        request = dict(base, group_name=self.group)
        first = await self.client.post(path, json=request, headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["source_etag"], tag)
        saved = await self.client.put(source, headers={**ADMIN, "If-Match": tag},
                                      json={"kind": "http", "endpoint_ref": "env:UPDATED"})
        self.assertEqual(saved.status_code, 200)
        selected = dict(base, operations=[{"method": "GET", "path": "/orders/{order_id}",
                                          "name": "changed", "group_name": self.group}])
        for body in (request, selected):
            result = await self.client.post(path, json=body, headers=headers)
            self.assertEqual(result.status_code, 412)
        for value in ("*", "not-a-tag"):
            invalid = await self.client.post(path, json=request, headers={**ADMIN, "If-Source-Match": value})
            self.assertEqual(invalid.status_code, 400)
        key = self.source + "_mcp"
        await self.source_record(key, {"kind": "mcp", "endpoint_ref": "env:UPSTREAM"})
        with patch.object(adapters, "discovery_session") as upstream:
            result = await self.client.post("/admin/v1/sources/" + key + "/discover", headers=headers,
                                            json={"group_name": self.group})
            self.assertEqual(result.status_code, 412)
            upstream.assert_not_called()

    @running_gateway
    async def test_group_only_import_expires_when_an_enabled_member_changes_source_endpoint(self):
        path = await tool_path(self.remote)
        source = "/admin/v1/sources/" + self.source
        old = await self.client.get(path, headers=ADMIN)
        await self.switch(self.remote, True, old.headers["etag"], old.json()["source_etag"])
        await self.disable_group(self.client)
        content = yaml.safe_dump({"groups": {self.group: {"enabled": True}}}).encode()
        url = IMPORT_PATH + "?update=true"
        preview = await self.client.post(url, headers=YAML_HEADERS, content=content)
        self.assertEqual(preview.json()["will_enable"], [self.active, self.remote])
        impact = await self.client.get(source + "?impact=true", headers=ADMIN)
        changed = await self.client.put(source, json={"kind": "http", "endpoint_ref": "env:LIVE"},
            headers={**ADMIN, "If-Match": impact.headers["etag"], "X-Impact-Token": impact.json()["impact_token"]})
        self.assertEqual(changed.status_code, 200)
        result = await self.client.post(url + "&dry_run=false", content=content,
            headers={**YAML_HEADERS, "X-Preview-Token": preview.json()["preview_token"]})
        self.assertEqual(result.status_code, 412)
        group = await self.client.get(self.group_path, headers=ADMIN)
        self.assertFalse(group.json()["config"]["enabled"])

    @running_gateway
    async def test_revoked_credentials_block_writes_and_bootstrap_but_not_a_stop(self):
        store = Store(TEST_DSN)
        await store.open()
        self.addAsyncCleanup(store.close)
        for kind in ("http", "mcp"):
            key = self.source + "_" + kind
            source = {"kind": kind, "endpoint_ref": "env:ORDERS_URL", "secret_ref": "env:ORDERS_KEY"}
            config = dict(remote(self.group, key), kind=kind)
            if kind == "mcp":
                config["target"] = {"remote_name": "lookup"}
            name = self.remote + "_" + kind
            with self.subTest(kind=kind), patch.dict(os.environ, ORDERS_URL="https://example.invalid",
                    ORDERS_KEY="private-placeholder", MCP_SOURCE_BINDINGS=json.dumps({key: source})):
                source_tag = await self.source_record(key, source)
                tag = await self.register(name, dict(config, enabled=True), source_tag)
                path = await tool_path(name)
                keep = name + "_keep"
                await self.register(keep, dict(config, enabled=True), source_tag)
                self.assertEqual(set(await self.selection(name, keep)), {name, keep})
                headers = {**ADMIN, "If-Match": tag, "If-Source-Match": source_tag}
                with patch.dict(os.environ, MCP_SOURCE_BINDINGS="{}"):
                    self.assertEqual(await self.selection(name, keep), {})
                    new = name + "_new"
                    self.data["tools"][new] = config
                    create = {**ADMIN, "If-Source-Match": source_tag}
                    for enabled in (False, True):
                        result = await self.client.post("/admin/v1/tools",
                                                       json={"name": new, "config": dict(config, enabled=enabled)},
                                                       headers=create)
                        self.assertEqual(result.status_code, 422, result.text)
                    result = await self.client.put(path, json=dict(config, description="changed"), headers=headers)
                    self.assertEqual(result.status_code, 422)
                    move = await self.client.post(path + "/move-preview", json=dict(config, group_name=self.other),
                                                  headers=headers)
                    self.assertEqual(move.status_code, 422)
                    disabled = await self.switch(name, False, tag, source_tag)
                    result = await self.client.patch(path, json={"enabled": True}, headers={**headers, "If-Match": disabled})
                    self.assertEqual(result.status_code, 422)
                    group = "extra_" + uuid4().hex
                    self.data["groups"][group] = {"enabled": True}
                    batch = {"groups": {group: {"enabled": True}}, "tools": {new: config}}
                    for dry in ("true", "false"):
                        result = await self.client.post(IMPORT_PATH + "?dry_run=" + dry, headers=YAML_HEADERS,
                                                        content=yaml.safe_dump(batch).encode())
                        self.assertEqual(result.status_code, 422, result.text)
                    with self.assertRaises(GatewayError) as bootstrap:
                        await store.import_config(batch, skip_existing=True)
                    self.assertEqual(bootstrap.exception.status, 422)
                    self.assertEqual((await self.client.get("/admin/v1/groups/" + group, headers=ADMIN)).status_code, 404)
                    self.assertEqual((await self.client.get(await tool_path(new), headers=ADMIN)).status_code, 404)
                self.assertEqual(set(await self.selection(name, keep)), {keep})
                group_tag = await self.disable_group(self.client)
                restore_group = {**ADMIN, "If-Match": group_tag}
                with patch.dict(os.environ, MCP_SOURCE_BINDINGS="{}"):
                    preview = await self.client.get(self.group_path + "?impact=true", headers=ADMIN)
                    restore_group["X-Impact-Token"] = preview.json()["impact_token"]
                    result = await self.client.put(self.group_path, headers=restore_group, json={"enabled": True})
                    self.assertEqual(result.status_code, 422)
                    change = yaml.safe_dump({"groups": {self.group: {"enabled": True}}}).encode()
                    result = await self.client.post(IMPORT_PATH + "?update=true", headers=YAML_HEADERS, content=change)
                    self.assertEqual(result.status_code, 422)
                self.assertEqual(await self.selection(name, keep), {})
                preview = await self.client.get(self.group_path + "?impact=true", headers=ADMIN)
                restore_group["X-Impact-Token"] = preview.json()["impact_token"]
                result = await self.client.put(self.group_path, headers=restore_group, json={"enabled": True})
                self.assertEqual(result.status_code, 200, result.text)
                await self.switch(keep, False, (await self.client.get(await tool_path(keep), headers=ADMIN)).headers["etag"],
                                  source_tag)
