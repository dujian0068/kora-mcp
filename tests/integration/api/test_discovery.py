"""Read-only remote discovery with session-specific upstream pagination."""

import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from kora_mcp import adapters
from kora_mcp.adapters.mcp import legacy as mcp
from kora_mcp.core.errors import GatewayError
from kora_mcp_server.api import admin
from kora_mcp_server.app import create_app
from tests.support import legacy
from tests.support.gateway import offline_environment, running


def tool(name):
    return {"name": name, "inputSchema": {"type": "object"}}


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="admin"))
        self.app = create_app("127.0.0.1", "caller")
        self.store = self.app.state.store
        self.pages = [[tool("a"), tool("b")], [tool("c")], [tool("d")]]
        self.calls, self.etag, self.loop = [], str(uuid4()), False

        async def read(resource, key):
            if resource == "sources":
                return {"kind": "mcp", "endpoint_ref": "env:UPSTREAM", "secret_ref": "env:LEGACY_TOKEN"}, self.etag
            if key != "group":
                raise GatewayError(404, "NOT_FOUND", "分组不存在")
            return {"enabled": True}, "g"

        @asynccontextmanager
        async def session(source, *, guard):
            self.assertEqual(source["source_key"], "upstream")
            nonce = uuid4().hex
            history = []
            self.calls.append(history)

            async def fetch(cursor):
                index = len(history)
                self.assertEqual(cursor, nonce + str(index) if index else None)
                history.append(cursor)
                if self.loop and index == 2:
                    return self.pages[index], history[1]
                return self.pages[index], nonce + str(index + 1) if index + 1 < len(self.pages) else None

            yield fetch

        self.store.get = AsyncMock(side_effect=read)
        self.store.configs_for_tools = AsyncMock(return_value={})
        self.store.put = AsyncMock()
        self.enterContext(patch.object(adapters, "discovery_session", session))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://localhost",
            headers={"Authorization": "Bearer admin"}))

    async def asyncTearDown(self):
        self.store.put.assert_not_awaited()

    async def page(self, after=None, *, status=200, limit=2, **filters):
        params = {"limit": limit}
        if after:
            self.assertIsNotNone(after["next_cursor"])
            params["cursor"] = after["next_cursor"]
        result = await self.client.post("/admin/v1/sources/upstream/discover", params=params,
                                        json={"group_name": "group", **filters})
        self.assertEqual(result.status_code, status, result.text)
        return result.json()

    @running
    async def test_session_cursor_is_replayed_and_conflicts_span_slices_and_pages(self):
        names = {"a": "same", "b": "same", "c": "same"}
        first = await self.page(limit=1, public_names=names)
        self.assertEqual(first["source_etag"], f'"{self.etag}"')
        second = await self.page(first, limit=1, public_names=names)
        third = await self.page(second, limit=1, public_names=names)
        for page in (first, second, third):
            self.assertEqual(page["items"][0]["status"], "conflict")
        last = await self.page(third, limit=1, public_names=names)
        self.assertEqual(last["items"][0]["status"], "new")
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(list(map(len, self.calls)), [1, 1, 2, 3])
        self.assertNotEqual(self.calls[2][1], self.calls[3][1])

    @running
    async def test_cursor_binds_filter_source_and_page_contents(self):
        first = await self.page(limit=1)
        await self.page(first, prefix="another", status=400)
        tag = self.etag
        self.etag = str(uuid4())
        await self.page(first, status=400)
        self.etag = tag
        self.pages[0][1]["description"] = "unexpected"
        changed = await self.page(first, status=409)
        self.assertEqual(changed["code"], "PREVIEW_CHANGED")
        first = await self.page()
        self.pages[0].reverse()
        await self.page(first, status=409)

    @running
    async def test_non_adjacent_cursor_loop_is_rejected(self):
        self.loop = True
        second = await self.page(await self.page())
        result = await self.page(second, status=502)
        self.assertEqual(result["code"], "INVALID_CURSOR")

    @running
    async def test_adjacent_cursor_loop_reaches_console_as_invalid_cursor(self):
        def upstream(request):
            rpc = json.loads(request.content)
            if rpc["method"] == "notifications/initialized":
                return httpx.Response(202)
            if rpc["method"] == "initialize":
                result = {"serverInfo": {"name": "mock", "version": "1"}, "capabilities": {"tools": {}},
                          "protocolVersion": rpc["params"]["protocolVersion"]}
            else:
                self.assertEqual(rpc["method"], "tools/list")
                result = {"tools": [tool("a")], "nextCursor": "same"}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})

        with (
            patch.object(adapters, "discovery_session", mcp.discovery_session),
            patch("kora_mcp.adapters.mcp.security.UpstreamTransport",
                  side_effect=lambda **_: httpx.MockTransport(upstream)),
            offline_environment(**legacy.binding("upstream", "UPSTREAM"), UPSTREAM="https://upstream.invalid"),
        ):
            first = await self.page()
            result = await self.page(first, status=502)
            self.assertEqual(result["code"], "INVALID_CURSOR")

    @running
    async def test_existing_mapping_previews_new_declarations_without_replacing_local_settings(self):
        original = {
            "kind": "mcp", "source_key": "upstream", "target": {"remote_name": "find"},
            "enabled": True, "group_name": "shipping", "timeout_ms": 2300, "side_effects": False,
            "description": "本地描述", "input_schema": {"type": "object", "required": ["id"]},
        }
        key = str(uuid4())
        self.store.configs_for_tools.return_value = {"lookup": dict(original, id=key)}
        tag = str(uuid4())
        self.store.tool_detail = AsyncMock(return_value=(original, tag, {
            "id": key, "name": "lookup",
            "source_etag": f'"{self.etag}"', "source_endpoint_ref": "env:UPSTREAM",
        }))
        new_input = {"type": "object", "required": ["shipment_id"]}
        new_output = {"type": "object", "properties": {"status": {"type": "string"}}}
        self.pages = [[{"name": "find", "description": "新描述", "inputSchema": new_input, "outputSchema": new_output}]]
        result = await self.page(public_names={"find": "lookup"})
        self.store.tool_detail.assert_not_awaited()
        item, = result["items"]
        self.assertEqual((item["name"], item["status"]), ("lookup", "existing"))
        preview = item["config"]
        self.assertEqual(preview["target"], original["target"])
        self.assertEqual(preview["input_schema"], new_input)
        self.assertEqual(preview["output_schema"], new_output)
        self.assertEqual(preview["description"], "新描述")
        self.assertEqual(item["id"], key)
        detail = await self.client.get("/admin/v1/tools/" + key)
        self.assertEqual(detail.headers["etag"], f'"{tag}"')
        self.assertEqual(detail.json()["source_etag"], result["source_etag"])
        self.assertEqual(detail.json()["config"], original)

    @running
    async def test_bounded_scan_and_preview_body(self):
        first = await self.page()
        for attr in ("_MAX_PAGES", "_MAX_NAMES", "_MAX_SCAN_BYTES"):
            with self.subTest(attr=attr), patch.object(admin, attr, 1):
                error = await self.page(first, status=502)
                self.assertEqual(error["code"], "PREVIEW_LIMIT")
        self.app.state.max_response = 5
        self.assertEqual((await self.page(status=413))["code"], "CATALOG_TOO_LARGE")

    @running
    async def test_missing_group_never_contacts_upstream_and_filters_skip_unrelated_rows(self):
        await self.page(group_name="missing", status=404)
        self.assertEqual(self.calls, [])
        first = await self.page(names=["c"])
        self.assertEqual(first["items"], [])
        self.store.configs_for_tools.assert_not_awaited()
        second = await self.page(first, names=["c"])
        self.assertEqual(second["items"][0]["name"], "c")
        self.store.configs_for_tools.assert_awaited_once_with(["c"])
