"""UUID administration and name-based calls through PostgreSQL and the MCP SDK."""

import asyncio
import json
import os
from functools import wraps
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import psycopg
import yaml
from jsonschema import Draft202012Validator, ValidationError
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from kora_mcp import adapters
from kora_mcp_server.app import create_app
from tests.support import PROJECT_ROOT, legacy
from tests.support.gateway import gateway_admin
from tests.support.management import IMPORT_PATH, TEST_DSN, ManagementCase

TOOLS = "/admin/v1/tools"
RESOLVE = "/agent/v1/tools/resolve"
RPC = {"Accept": "application/json, text/event-stream"}


def published(test):
    @wraps(test)
    async def run(self):
        self.enterContext(patch.dict(os.environ, MCP_DATABASE_URL=TEST_DSN, MCP_ADMIN_TOKEN="deployer",
                                    MCP_SOURCE_REFS="TEST_API_URL", TEST_API_URL="https://example.org"))
        self.app = create_app("127.0.0.1")
        self.store = self.app.state.store
        async with self.app.router.lifespan_context(self.app), httpx.AsyncClient(
            event_hooks={"request": [gateway_admin]},
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765"
        ) as self.client:
            await self.store.import_config(self.data)
            self.rows = {row["name"]: row for row in await self.search(q=self.active[:-1])}
            self.id = self.rows[self.active]["id"]
            self.path = TOOLS + "/" + self.id
            await test(self)
    return run


class ToolIdentityTests(ManagementCase):
    async def search(self, **params):
        response = await self.client.get(TOOLS, params=params)
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.json()["items"]

    async def resolve(self, ids, status=200):
        response = await self.client.post(RESOLVE, json={"ids": ids})
        self.assertEqual(response.status_code, status, response.text[:300])
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    async def call(self, name, *, arguments=None, headers=None, meta=None):
        params = {"name": name, "arguments": {"expression": "0.1+0.2"} if arguments is None else arguments}
        if meta is not None:
            params["_meta"] = meta
        response = await self.client.post("/mcp", headers=RPC | (headers or {}), json={
            "jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": params,
        })
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.json()

    async def replace_tool(self):
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute("DELETE FROM kora_mcp.tool WHERE id=%s", (self.id,))
        response = await self.client.post(TOOLS, json={"name": self.active, "config": self.data["tools"][self.active]})
        self.assertEqual(response.status_code, 201, response.text)
        key = response.json()["id"]
        self.assertNotEqual(key, self.id)
        return key

    @published
    async def test_gateway_admin_uuid_crud_search_and_conditions(self):
        self.assertEqual(len(self.rows), 4)
        self.assertEqual(len({UUID(r["id"]) for r in self.rows.values()}), 4)
        response = await self.client.get(self.path)
        self.assertEqual(response.json()["id"], self.id)
        self.assertEqual(response.json()["name"], self.active)
        headers = {"If-Match": self.rows[self.active]["etag"]}
        self.assertEqual(headers["If-Match"], response.headers["etag"])
        config = response.json()["config"] | {"description": "Exact%_测试"}
        for method, body in [("GET", None), ("PUT", config), ("PATCH", {"enabled": False})]:
            invalid = await self.client.request(method, TOOLS + "/" + self.active, json=body, headers=headers)
            self.assertEqual(invalid.status_code, 400)
        for body, expected in [({"enabled": False}, 428), ({"enabled": 1}, 400),
                               ({"enabled": False, "id": self.id}, 400)]:
            result = await self.client.patch(self.path, headers={} if expected == 428 else headers, json=body)
            self.assertEqual(result.status_code, expected)
        wrong = self.rows[self.disabled]["etag"]
        stale = await self.client.patch(self.path, headers={"If-Match": wrong}, json={"enabled": False})
        self.assertEqual(stale.status_code, 412)
        saved = await self.client.put(self.path, headers=headers, json=config)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["id"], self.id)
        self.assertEqual((await self.client.put(self.path, headers=headers, json=config)).status_code, 412)
        row, = await self.search(q="exact%_", group_name=self.group)
        self.assertEqual(row["id"], self.id)
        self.assertFalse(await self.search(q="EXACT%X", group_name=self.group))
        params = {"q": self.active[:-1].upper(), "limit": 1}
        page = (await self.client.get(TOOLS, params=params)).json()
        self.assertEqual(page["items"][0]["id"], self.id)
        params["cursor"] = page["next_cursor"]
        self.assertEqual((await self.search(**params))[0]["name"], self.disabled)
        params["q"] = "other"
        self.assertEqual((await self.client.get(TOOLS, params=params)).status_code, 400)

    @published
    async def test_create_and_move_cannot_rebind_or_overwrite(self):
        name = self.active + "_write"
        config = self.data["tools"][self.active] | {"side_effects": True}
        self.data["tools"][name] = config
        body = {"name": name, "config": config}
        for wrong in [body | {"id": self.id}, body | {"config": config | {"id": self.id}}]:
            self.assertIn((await self.client.post(TOOLS, json=wrong)).status_code, (400, 422))
        results = await asyncio.gather(*(self.client.post(TOOLS, json=body) for _ in range(2)))
        self.assertEqual(sorted(r.status_code for r in results), [201, 409], [r.text[:300] for r in results])
        saved = next(r for r in results if r.status_code == 201)
        key = saved.json()["id"]
        path = TOOLS + "/" + key
        headers = {"If-Match": saved.headers["etag"]}
        flip = await self.client.put(path, headers=headers, json=config | {"side_effects": False})
        self.assertEqual(flip.status_code, 422)
        moved = config | {"group_name": self.other}
        duplicate = await self.client.post(TOOLS, json={"name": name, "config": moved})
        self.assertEqual(duplicate.status_code, 409)
        plan = await self.client.post(path + "/move-preview", headers=headers, json=moved)
        self.assertEqual(plan.status_code, 200, plan.text)
        headers["X-Move-Token"] = plan.json()["move_token"]
        result = await self.client.put(path, headers=headers, json=moved)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["id"], key)
        item, = (await self.resolve([key]))["items"]
        self.assertEqual((item["group"], item["sideEffects"]), (self.other, True))

    @published
    async def test_filtered_totals_ignore_cursor_and_bind_status(self):
        params = {"include_total": "true", "limit": 1, "q": self.active[:-1], "group_name": self.group}
        first = (await self.client.get(TOOLS, params=params)).json()
        self.assertEqual(first["total"], 3)
        self.assertIsNotNone(first["next_cursor"])
        page = dict(params, cursor=first["next_cursor"])
        second = (await self.client.get(TOOLS, params=page)).json()
        self.assertEqual(second["total"], 3)
        self.assertNotEqual(first["items"], second["items"])
        self.assertEqual((await self.client.get(TOOLS, params=dict(page, enabled="true"))).status_code, 400)
        for state in (True, False):
            query = dict(params, enabled=str(state).lower(), limit=50)
            result = (await self.client.get(TOOLS, params=query)).json()
            expected = {name for name, t in self.rows.items() if t["group_name"] == self.group and t["enabled"] is state}
            self.assertEqual({r["name"] for r in result["items"]}, expected)
            self.assertEqual(result["total"], len(expected))
        for value in ("enabled=1", "enabled=", "enabled=true&enabled=false", "include_total=1"):
            self.assertEqual((await self.client.get(TOOLS + "?" + value)).status_code, 400)
        empty = (await self.client.get(TOOLS, params=dict(params, q=self.active + "_absent"))).json()
        self.assertEqual(empty, {"items": [], "total": 0, "next_cursor": None})
        self.assertNotIn("total", (await self.client.get(TOOLS)).json())

    @published
    async def test_only_operator_can_delete_by_current_id_and_etag(self):
        headers = {"If-Match": self.rows[self.active]["etag"]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://127.0.0.1:8765") as public:
            self.assertEqual((await public.delete(self.path, headers=headers)).status_code, 404)
        for target, conditions, code in (
            (self.path, {}, 428), (self.path, {"If-Match": "*"}, 400),
            (self.path, {"If-Match": self.rows[self.disabled]["etag"]}, 412),
            (self.path, {**headers, "If-Source-Match": headers["If-Match"]}, 412),
            (TOOLS + "/" + self.active, headers, 400), (self.path + "?force=true", headers, 400),
        ):
            self.assertEqual((await self.client.delete(target, headers=conditions)).status_code, code)
        body = await self.client.request("DELETE", self.path, headers=headers, json={"id": self.id})
        self.assertEqual(body.status_code, 400)
        self.assertTrue((await self.resolve([self.id]))["all_valid"])
        results = await asyncio.gather(*(self.client.delete(self.path, headers=headers) for _ in range(2)))
        self.assertEqual(sorted(r.status_code for r in results), [204, 412])
        self.assertFalse((await self.resolve([self.id]))["all_valid"])
        self.assertEqual((await self.call(self.active))["error"]["data"]["code"], "TOOL_UNAVAILABLE")
        recreated = await self.client.post(TOOLS, json={"name": self.active, "config": self.data["tools"][self.active]})
        self.assertEqual(recreated.status_code, 201)
        self.assertNotEqual(recreated.json()["id"], self.id)
        self.assertEqual((await self.client.delete(self.path, headers=headers)).status_code, 412)
        self.assertTrue((await self.resolve([recreated.json()["id"]]))["all_valid"])

    @published
    async def test_remote_delete_checks_source_condition_and_preserves_source(self):
        row = self.rows[self.remote]
        path = TOOLS + "/" + row["id"]
        headers = {"If-Match": row["etag"]}
        self.assertEqual((await self.client.delete(path, headers=headers)).status_code, 428)
        headers["If-Source-Match"] = row["etag"]
        self.assertEqual((await self.client.delete(path, headers=headers)).status_code, 412)
        headers["If-Source-Match"] = row["source_etag"]
        self.assertEqual((await self.client.delete(path, headers=headers)).status_code, 204)
        self.assertEqual((await self.client.get(path)).status_code, 404)
        self.assertEqual((await self.client.get("/admin/v1/sources/" + self.source)).status_code, 200)

    @published
    async def test_sdk_discovers_and_calls_by_name_without_tool_metadata(self):
        self.client.headers["X-MCP-Tool-Names"] = self.active
        async with (
            streamable_http_client("http://127.0.0.1:8765/mcp", http_client=self.client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            self.assertEqual([tool.name for tool in tools.tools], [self.active])
            result = await session.call_tool(self.active, arguments={"expression": "0.1+0.2", "precision": 2})
            self.assertFalse(result.isError)
            self.assertEqual(json.loads(result.content[0].text)["value"], "0.30")

    @published
    async def test_preflight_uses_ids_and_parallel_calls_select_by_name(self):
        other = self.rows[self.disabled]["id"]
        missing = str(uuid4())
        with (
            patch.object(adapters, "execute", wraps=adapters.execute) as execute,
            patch.object(self.store, "resolve", wraps=self.store.resolve) as by_name,
            patch.object(self.store, "resolve_ids", wraps=self.store.resolve_ids) as by_id,
        ):
            data = await self.resolve([other, self.id, missing])
            self.assertFalse(data["all_valid"])
            before, active, after = data["items"]
            for row, key in ((before, other), (after, missing)):
                self.assertEqual(row, {"valid": False, "id": key, "code": "TOOL_UNAVAILABLE"})
            self.assertEqual(active["name"], self.active)
            self.assertEqual(active["inputSchema"], self.data["tools"][self.active]["input_schema"])
            self.assertEqual(active["group"], self.group)
            self.assertEqual(active["id"], self.id)
            self.assertNotIn("target", active)
            self.assertNotIn("math.calculate", json.dumps(active))
            execute.assert_not_called()
            by_name.assert_not_awaited()
            by_id.assert_awaited_once_with([other, self.id, missing])
            ok, *denied = await asyncio.gather(
                self.call(self.active),
                self.call(self.disabled),
                self.call(self.active.upper()),
                self.call(self.active + "_absent"),
                self.call(self.id),
                self.call(self.active, headers={"X-MCP-Tool-Names": self.disabled}),
            )
            for item in denied:
                self.assertEqual(item["error"]["data"]["code"], "TOOL_UNAVAILABLE", item)
            self.assertFalse(ok["result"]["isError"])
            self.assertEqual(json.loads(ok["result"]["content"][0]["text"])["value"], "0.300000")
            execute.assert_awaited_once()
            self.assertEqual(execute.await_args.args[1], {"expression": "0.1+0.2"})
            self.assertEqual(by_name.await_count, 5)
            by_name.assert_any_await([self.active], None, execution=True)
            by_id.assert_awaited_once()
            invalid = await self.call(self.active, arguments=[])
            self.assertEqual(invalid["error"]["code"], -32602)
            execute.assert_awaited_once()

    @published
    async def test_batch_limits_and_unreliable_preflight(self):
        for invalid in [[], [self.id, self.id], ["A" + self.id[1:]], ["bad"], [None], {}, self.id]:
            await self.resolve(invalid, 400)
        ids = [str(uuid4()) for _ in range(50)]
        self.assertEqual([r["id"] for r in (await self.resolve(ids))["items"]], ids)
        await self.resolve(ids + [self.id], 413)
        with patch.object(self.app.state, "max_response", 32):
            await self.resolve([self.id], 413)
        with patch("kora_mcp.adapters.dispatch.local.needs_check", return_value=True), \
                patch("kora_mcp.adapters.dispatch._configured", return_value=None):
            await self.resolve([self.id], 503)
        self.assertTrue((await self.resolve([self.id]))["all_valid"])

    @published
    async def test_disable_restore_and_group_visibility(self):
        tag = self.rows[self.active]["etag"]
        for enabled in [False, True]:
            response = await self.client.patch(self.path, headers={"If-Match": tag}, json={"enabled": enabled})
            self.assertIn(response.status_code, (200, 204))
            tag = response.headers["etag"]
            self.assertEqual((await self.resolve([self.id]))["all_valid"], enabled)
            reply = await self.call(self.active)
            self.assertEqual("result" in reply, enabled)
            self.assertEqual((await self.client.get(self.path)).json()["id"], self.id)
        group = await self.client.get(self.group_path)
        stopped = await self.client.put(self.group_path, headers={"If-Match": group.headers["etag"]},
                                        json={"enabled": False})
        self.assertEqual(stopped.status_code, 200)
        self.assertFalse((await self.resolve([self.id]))["all_valid"])
        self.assertEqual((await self.call(self.active))["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    @published
    async def test_same_name_recreation_rejects_old_bindings_but_calls_the_current_route(self):
        self.assertTrue((await self.resolve([self.id]))["all_valid"])
        headers = {"If-Match": self.rows[self.active]["etag"]}
        key = await self.replace_tool()
        self.assertEqual((await self.client.get(self.path)).status_code, 404)
        config = self.data["tools"][self.active]
        for method, suffix, body in (("PUT", "", config), ("PATCH", "", {"enabled": False}),
                                     ("POST", "/move-preview", config | {"group_name": self.other})):
            saved = await self.client.request(method, self.path + suffix, headers=headers, json=body)
            self.assertEqual(saved.status_code, 412, saved.text)
        old, new = (await self.resolve([self.id, key]))["items"]
        self.assertFalse(old["valid"])
        self.assertTrue(new["valid"])
        result = await self.call(self.active)
        self.assertEqual(result["result"]["structuredContent"]["value"], "0.300000")

    @published
    async def test_remote_conditions_and_emergency_stop_of_unreadable_row(self):
        row = self.rows[self.remote]
        path = TOOLS + "/" + row["id"]
        headers = {"If-Match": row["etag"]}
        for tag, status in [(None, 428), (row["etag"], 412), (row["source_etag"], 200)]:
            if tag:
                headers["If-Source-Match"] = tag
            changed = await self.client.patch(path, headers=headers, json={"enabled": True})
            self.assertEqual(changed.status_code, status, changed.text)
        with patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport", side_effect=AssertionError("I/O")):
            item, = (await self.resolve([row["id"]]))["items"]
            self.assertTrue(item["valid"])
            self.assertNotIn("example.org", str(item))
            self.assertNotIn("env:", str(item))

        # Run the real HTTP adapter against a local transport. Its execution
        # projection must include the read-only flag just like the G2 row.
        calls = []

        def upstream(request):
            calls.append((request.method, request.url.path))
            return httpx.Response(200, json={"ok": True})

        with patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport",
                   side_effect=lambda **_: httpx.MockTransport(upstream)):
            reply = await self.call(self.remote, arguments={})
        self.assertEqual(calls, [("GET", "/example")])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"]), {"ok": True})

        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute("""UPDATE kora_mcp.tool SET input_schema=
                '{"type":"object","properties":{"p":{"type":"number","minimum":1e-400}}}'::jsonb
                WHERE id=%s""", (row["id"],))
        self.assertEqual((await self.client.get(path)).status_code, 422)
        broken, = await self.search(q=self.remote)
        self.assertEqual(broken["id"], row["id"])
        self.assertIs(broken["side_effects"], False)
        headers["If-Match"] = broken["etag"]
        stopped = await self.client.patch(path, headers=headers, json={"enabled": False})
        self.assertEqual(stopped.status_code, 204, stopped.text)
        headers["If-Match"] = stopped.headers["etag"]
        denied = await self.client.patch(path, headers=headers, json={"enabled": True})
        self.assertEqual(denied.status_code, 422)
        self.assertFalse((await self.search(q=self.remote))[0]["enabled"])

    @published
    async def test_yaml_preview_binds_uuid_and_immutable_fields(self):
        async def upload(changes, token=None):
            config = self.data["tools"][self.active] | changes
            headers = {"Content-Type": "application/yaml"}
            if token:
                headers["X-Preview-Token"] = token
            return await self.client.post(
                IMPORT_PATH, params={"dry_run": token is None, "update": True}, headers=headers,
                content=yaml.safe_dump({"tools": {self.active: config}}).encode(),
            )

        for changes in [{"id": self.id}, {"side_effects": True}, {"target": {"handler": "time.convert"}}]:
            self.assertEqual((await upload(changes)).status_code, 422)
        change = {"description": "new"}
        preview = await upload(change)
        self.assertEqual(preview.json()["tool_ids"], {self.active: self.id})
        result = await upload(change, preview.json()["preview_token"])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.client.get(self.path)).json()["config"]["description"], "new")
        change = {"description": "stale"}
        preview = await upload(change)
        new_id = await self.replace_tool()
        result = await upload(change, preview.json()["preview_token"])
        self.assertEqual(result.status_code, 412, result.text)
        row, = await self.search(q=self.active)
        self.assertEqual(row["id"], new_id)
        self.assertNotEqual(row["description"], "stale")

    @published
    async def test_discovery_and_openapi_refresh_reference_current_id(self):
        source = self.source + "_mcp"
        name = self.remote + "_mcp"
        self.data["sources"][source] = await legacy.registered(self, source)
        self.data["tools"][name] = self.data["tools"][self.remote] | {
            "source_key": source, "kind": "mcp", "target": {"remote_name": "lookup"},
        }
        await self.store.import_config({"tools": {name: self.data["tools"][name]}})
        remote, = await self.search(q=name)
        with patch.object(adapters, "discovery_session") as session:
            session.return_value.__aenter__.return_value = AsyncMock(
                return_value=([{"name": "lookup", "inputSchema": {"type": "object"}}], None))
            response = await self.client.post("/admin/v1/sources/" + source + "/discover", json={
                "group_name": self.group, "public_names": {"lookup": name},
            })
        self.assertEqual(response.status_code, 200, response.text)
        item, = response.json()["items"]
        self.assertFalse(item["config"]["side_effects"])
        self.assertEqual((item["status"], item["id"]), ("existing", remote["id"]))
        result = await self.client.post("/admin/v1/openapi/preview", json={
            "source_key": self.source, "group_name": self.group, "document": {
                "openapi": "3.1.0", "paths": {"/example": {"get": {
                    "operationId": self.remote, "responses": {"200": {"description": "OK"}},
                }}},
            },
        })
        self.assertEqual(result.status_code, 200, result.text)
        item, = result.json()["items"]
        self.assertEqual((item["status"], item["id"]), ("existing", self.rows[self.remote]["id"]))
        self.assertEqual(item["etag"], self.rows[self.remote]["etag"])

    @published
    async def test_identity_cannot_be_changed_or_overridden(self):
        for clause in ["id=gen_random_uuid()", "side_effects=NOT side_effects"]:
            with self.assertRaises(psycopg.errors.CheckViolation):
                async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
                    await conn.execute(f"UPDATE kora_mcp.tool SET {clause} WHERE id=%s", (self.id,))
        for url in ("/admin/", "/admin/index.html"):
            page = await self.client.get(url)
            self.assertNotIn('data-mode=', page.text)
            self.assertIn('<main id="login">', page.text)
        self.assertEqual((await self.client.post("/agent/v1/tools/batch-check", json={"names": [self.active]}))
                         .status_code, 404)

    @published
    async def test_client_auth_changes_only_authentication_on_the_same_registry(self):
        """Anonymous loopback and authenticated listeners use the same UUID and public projection."""
        with patch.dict(os.environ, MCP_TOKEN="client"):
            secured = create_app("0.0.0.0")
        async with (
            secured.router.lifespan_context(secured),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=secured), base_url="http://127.0.0.1:8765",
                              headers={"Authorization": "Bearer client"}) as auth,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765") as local,
        ):
            for client in (auth, local):
                detail = await client.get(self.path + "?include_schema=true")
                self.assertEqual(detail.status_code, 200)
                self.assertEqual(detail.json()["id"], self.id)
                self.assertIn("input_schema", detail.json()["config"])
                self.assertNotIn("target", detail.json()["config"])
                self.assertEqual((await client.get("/admin/v1/mcp-servers")).status_code, 404)
                self.assertEqual((await client.post(RESOLVE, json={"names": [self.active]})).status_code, 400)
                resolved = await client.post(RESOLVE, json={"ids": [self.id]})
                self.assertEqual(resolved.json()["items"][0]["name"], self.active)
                listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                empty = await client.post("/mcp", headers=RPC, json=listing)
                self.assertEqual(empty.json()["result"]["tools"], [])
                call = dict(listing, method="tools/call", params={
                    "name": self.active, "arguments": {"expression": "0.1+0.2", "precision": 2},
                })
                result = await client.post("/mcp", headers=RPC, json=call)
                self.assertEqual(result.json()["result"]["structuredContent"]["value"], "0.30")
            switched = await auth.patch(self.path, headers={"If-Match": detail.headers["etag"]},
                                        json={"enabled": False})
            self.assertEqual(switched.status_code, 204)
            self.assertFalse((await self.resolve([self.id]))["all_valid"])

    @published
    async def test_http_payloads_match_published_143_contracts(self):
        folder = PROJECT_ROOT / "docs/api"
        shared = folder / "admin.openapi.yaml"
        registry = Registry().with_resource(
            shared.as_uri(), DRAFT202012.create_resource(yaml.safe_load(shared.read_text(encoding="utf-8")))
        )

        def validate(file, route, method, payload):
            spec = folder / file
            doc = yaml.safe_load(spec.read_text(encoding="utf-8"))
            response = doc["paths"][route][method]["responses"]["200"]
            schema = response["content"]["application/json"]["schema"]
            Draft202012Validator(
                {"$id": spec.as_uri(), "components": doc["components"], **schema}, registry=registry
            ).validate(payload)

        page = (await self.client.get(TOOLS, params={"q": self.active[:-1]})).json()
        validate("admin.tools.openapi.yaml", "/tools", "get", page)
        for invalid in ({}, {"side_effects": 0}, {"side_effects": "false"}, {"side_effects": None}):
            row = {k: v for k, v in page["items"][0].items() if k != "side_effects"}
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                validate("admin.tools.openapi.yaml", "/tools", "get", {**page, "items": [row | invalid]})
        for name in (self.active, self.remote):
            detail = await self.client.get(TOOLS + "/" + self.rows[name]["id"])
            validate("admin.tools.openapi.yaml", "/tools/{id}", "get", detail.json())
        for ids in ([self.id], [self.id, self.rows[self.disabled]["id"]]):
            validate("resolve.openapi.yaml", "/tools/resolve", "post", await self.resolve(ids))

    @published
    async def test_selected_tool_name_is_independent_of_metadata_and_arguments(self):
        headers = {"X-MCP-Tool-Names": self.active}
        request = {"jsonrpc": "2.0", "id": 33, "method": "tools/list", "params": {}}
        response = await self.client.post("/mcp", headers=RPC | headers, json=request)
        item, = response.json()["result"]["tools"]
        self.assertEqual(item["name"], self.active)
        self.assertNotIn(self.id, response.text)
        args = {"id": self.rows[self.disabled]["id"], "name": self.remote, "_meta": {"kora/toolId": "other"}}
        with patch.object(adapters, "execute", return_value="{}") as execute:
            for meta in (None, {"progressToken": "job-7"}, {"kora/toolId": args["id"]}, {"kora/toolId": "bad"}):
                with self.subTest(meta=meta):
                    execute.reset_mock()
                    success = await self.call(self.active, arguments=args, headers=headers, meta=meta)
                    self.assertEqual(success["result"]["content"][0]["text"], "{}")
                    self.assertFalse(success["result"]["isError"])
                    execute.assert_awaited_once()
                    route, received = execute.await_args.args
                    self.assertEqual(route["name"], self.active)
                    self.assertEqual(received, args)

            execute.reset_mock()
            for name in (self.disabled, self.active + "_absent"):
                denied = await self.call(name, meta={"kora/toolId": self.id})
                self.assertEqual(denied["error"]["data"]["code"], "TOOL_UNAVAILABLE")
            execute.assert_not_called()

    @published
    async def test_management_flags_survive_switches_and_invalid_routes(self):
        name = self.active + "_writer"
        config = self.data["tools"][self.remote] | {
            "enabled": True, "side_effects": True, "target": {"method": "POST", "path": "/orders"},
        }
        self.data["tools"][name] = config
        await self.store.import_config({"tools": {name: config}})
        row, = await self.search(q=name)
        path = TOOLS + "/" + row["id"]
        self.assertIs(self.rows[self.disabled]["side_effects"], False)
        for enabled in (False, True):
            self.assertIs(row["side_effects"], True)
            self.assertIs(row["enabled"], not enabled)
            headers = {"If-Match": row["etag"], "If-Source-Match": row["source_etag"]}
            saved = await self.client.patch(path, headers=headers, json={"enabled": enabled})
            self.assertEqual(saved.status_code, 200, saved.text)
            row, = await self.search(q=name)
            self.assertEqual(row["id"], saved.json()["id"])
            self.assertIs(row["side_effects"], saved.json()["config"]["side_effects"])
            self.assertIs(row["enabled"], enabled)
            self.assertEqual((await self.resolve([row["id"]]))["all_valid"], enabled)

        with patch.dict(os.environ, TEST_API_URL=""):
            self.assertFalse((await self.resolve([row["id"]]))["all_valid"])
            self.assertIs((await self.search(q=name))[0]["side_effects"], True)
        group = await self.client.get(self.group_path)
        response = await self.client.put(self.group_path, headers={"If-Match": group.headers["etag"]},
                                         json={"enabled": False})
        self.assertEqual(response.status_code, 200)
        disabled = await self.resolve([self.id, row["id"]])
        self.assertFalse(any(item["valid"] for item in disabled["items"]))
        with patch.object(self.store, "resolve_ids", side_effect=AssertionError("list depends on preflight")):
            items = {r["name"]: r for r in await self.search(group_name=self.group)}
        for key, flag in ((name, True), (self.active, False)):
            self.assertIs(items[key]["enabled"], True)
            self.assertIs(items[key]["side_effects"], flag)

    @published
    async def test_only_read_only_routes_are_advertised_and_dispatched(self):
        source = self.source + "_mcp"
        self.data["sources"][source] = await legacy.registered(self, source)
        definitions = {
            "local": self.data["tools"][self.active],
            "http": self.data["tools"][self.remote],
            "mcp": self.data["tools"][self.remote] | {
                "kind": "mcp", "source_key": source, "target": {"remote_name": "lookup"},
            },
        }
        tools = {
            f"{self.active}_{kind}_{mode}": config | {"enabled": True, "side_effects": mode == "write"}
            for kind, config in definitions.items() for mode in ("read", "write")
        }
        self.data["tools"].update(tools)
        await self.store.import_config({"tools": tools})
        ids = {r["name"]: r["id"] for r in await self.search(q=self.active + "_")}
        self.assertEqual(ids.keys(), tools.keys())
        data = await self.resolve(list(ids.values()))
        self.assertTrue(data["all_valid"])
        for item in data["items"]:
            self.assertIs(item["sideEffects"], tools[item["name"]]["side_effects"])

        selected = {"X-MCP-Tool-Names": ",".join(ids)}
        allowed = [name for name in ids if not tools[name]["side_effects"]]
        with patch.object(adapters, "execute", return_value="{}") as execute:
            for name in ids:
                if tools[name]["side_effects"]:
                    for headers in ({}, selected):
                        result = await self.call(name, arguments={"side_effects": False}, headers=headers)
                        self.assertEqual(result["error"]["data"]["code"], "TOOL_UNAVAILABLE")
            execute.assert_not_called()
            for name in allowed:
                response = await self.call(name, arguments={}, headers=selected)
                self.assertFalse(response["result"]["isError"])
            self.assertEqual([call.args[0]["name"] for call in execute.await_args_list], allowed)

        listing = await self.client.post("/mcp", headers=RPC | selected, json={
            "jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {},
        })
        self.assertEqual([t["name"] for t in listing.json()["result"]["tools"]], allowed)
