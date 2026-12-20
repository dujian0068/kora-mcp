"""MCP server registration, gateway visibility and discovery convergence (A01–A16)."""

import asyncio
import os
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import httpx

from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.profiles import PROFILES
from kora_mcp_server.app import create_app
from kora_mcp_store.upstreams.storage import one, transaction
from tests.support.gateway import running
from tests.support.upstreams import ITEMS, JOBS, SECRET, SERVERS, UpstreamCase, condition, path, remote


class ManagedServers(UpstreamCase):
    @running
    async def test_quote_filter_excludes_writes_and_pagination_totals_cover_all_matches(self):
        server = await self.create()
        self.pages[None]["tools"] = [
            remote("account_funds", annotations={"readOnlyHint": True}),
            remote("quote_market_snapshot", annotations={"readOnlyHint": True}),
            remote("quote_history_kline", annotations={"readOnlyHint": True}),
            remote("quote_other", annotations={"readOnlyHint": True}),
            remote("quote_modify_user_security", annotations={"readOnlyHint": False}),
            remote("quote_unknown"),
        ]
        await self.activate(server)
        params = {"server_id": server["id"], "include_total": "true", "limit": 1}
        all_items = await self.api("GET", ITEMS, params=params)
        self.assertEqual(all_items["total"], 6)
        summary = {row["remote_name"]: row for row in await self.items(server)}
        self.assertIs(summary["quote_market_snapshot"]["read_only_hint"], True)
        self.assertIs(summary["quote_modify_user_security"]["read_only_hint"], False)
        self.assertIsNone(summary["quote_unknown"]["read_only_hint"])
        self.assertNotIn("candidate", summary["quote_unknown"])
        quotes = dict(params, category="futu_quotes", status="new")
        unrelated = await self.api("GET", ITEMS, params=quotes)
        self.assertEqual(unrelated["total"], 0)
        profile = replace(PROFILES["futu"], endpoint=server["endpoint"])
        with patch.dict(PROFILES, futu=profile):
            self.assertEqual((await self.api("GET", ITEMS, params=quotes))["total"], 3)
            market = dict(quotes, category="futu_market")
            first = await self.api("GET", ITEMS, params=market)
            self.assertEqual(first["total"], 2)
            following = dict(market, cursor=first["next_cursor"])
            second = await self.api("GET", ITEMS, params=following)
            self.assertEqual(second["total"], 2)
            self.assertEqual([r["items"][0]["remote_name"] for r in (first, second)],
                             ["quote_history_kline", "quote_market_snapshot"])
            self.assertIsNone(second["next_cursor"])
            filtered = await self.api("GET", ITEMS, params=dict(quotes, q="snapshot"))
            self.assertEqual(filtered["total"], 1)
            await self.api("GET", ITEMS, params=dict(params, cursor=first["next_cursor"]), status=400)
        await self.api("GET", ITEMS, params=dict(params, category="other"), status=400)
        await self.api("GET", ITEMS, params=dict(params, include_total="yes"), status=400)
        jobs = await self.api("GET", JOBS, params=params)
        self.assertEqual(jobs["total"], 2)
        next_jobs = await self.api("GET", JOBS, params=dict(params, cursor=jobs["next_cursor"]))
        self.assertEqual(next_jobs["total"], 2)
        servers = await self.api("GET", SERVERS, params={"q": self.prefix, "include_total": "true"})
        self.assertEqual(servers["total"], 1)

    @running
    async def test_public_https_registration_discovery_and_call_without_per_host_rules(self):
        self.dns.return_value = ["8.8.8.8"]
        os.environ["MCP_UPSTREAM_TARGETS"] = '{"public_https":true}'
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        self.assertTrue((await self.resolve(tool))[0]["valid"])
        self.assertFalse((await self.call(tool, id="001"))["result"]["isError"])
        self.assertEqual(self.requests[-1][0].headers["Authorization"], "Bearer " + SECRET)
        calls = len(self.requests)
        os.environ["MCP_UPSTREAM_TARGETS"] = "[]"
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.assertIn("error", await self.call(tool))
        self.assertEqual(len(self.requests), calls)

    @running
    async def test_authenticated_servers_and_read_only_dispatch(self):
        a = await self.create(prefix="orders_")
        b = await self.create("inventory", "api_key", "different-key")
        self.assertTrue(a["credential_configured"])
        self.assertFalse(a["enabled"])
        self.assertEqual((await self.switch(a, True, 409))["code"], "TEST_REQUIRED")
        self.assertEqual((await self.enqueue(a, "discover", 409))["code"], "SERVER_DISABLED")
        for server in (a, b):
            await self.activate(server)
        x = await self.active_tool(a)
        y = await self.active_tool(b, "stock_lookup")
        calls = len(self.requests)
        with patch.object(security, "decrypt", side_effect=AssertionError("G2 decrypted a secret")):
            rows = await self.resolve(x, y)
        self.assertTrue(all(r["valid"] for r in rows))
        self.assertEqual(len(self.requests), calls)
        self.assertEqual((await self.call(dict(x, name=x["name"] + "_missing")))["error"]["data"]["code"], "TOOL_UNAVAILABLE")
        self.assertEqual(len(self.requests), calls)
        for tool, host in ((x, "orders"), (y, "inventory")):
            result = (await self.call(tool, id="001"))["result"]
            self.assertEqual(self.requests[-1][0].url.host, self.prefix + host + ".example.test")
            self.assertFalse(result["isError"], result)
            self.assertEqual(result["content"][0]["text"], self.result["content"][0]["text"])
        for request, rpc in self.requests:
            if request.url.host == self.prefix + "orders.example.test":
                self.assertEqual(request.headers["Authorization"], "Bearer " + SECRET)
                self.assertNotIn("X-API-Key", request.headers)
            else:
                self.assertEqual(request.headers["X-API-Key"], "different-key")
                self.assertNotIn("Authorization", request.headers)
            if rpc["method"] == "tools/call":
                self.assertEqual(rpc["params"], {"name": "lookup", "arguments": {"id": "001"}})
        await self.switch(a, False)
        self.assertEqual([r["valid"] for r in await self.resolve(x, y)], [False, True])
        self.assertIn("error", await self.call(x))
        self.assertTrue(await self.store.ready())

    @running
    async def test_approval_update_missing_review_and_precision(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        original, = await self.items(server)
        self.assertEqual((await self.scan(server))["changes"]["changed"], 0)
        self.assertEqual((await self.items(server))[0]["item_etag"], original["item_etag"])
        number = Decimal("9876543.123456789012345678")
        schema = {"type": "object", "properties": {"id": {"type": "number", "minimum": number}}}
        self.pages[None]["tools"] = [remote(inputSchema=schema)]
        self.assertEqual((await self.scan(server))["changes"]["changed"], 1)
        self.pages[None]["tools"][0]["description"] = "Updated again"
        self.assertEqual((await self.scan(server))["changes"]["changed"], 0)
        self.pages[None]["tools"][0]["description"] = "Find a record"
        self.assertEqual((await self.scan(server))["changes"]["changed"], 0)
        item = await self.api("GET", ITEMS + "/" + original["id"])
        self.assertEqual(item["status"], "changed")
        self.assertEqual(item["candidate"]["input_schema"], schema)
        self.assertEqual(item["changed_paths"], ["/input_schema/properties"])
        self.assertEqual(item["published"]["input_schema"], {"type": "object"})
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.assertIn("error", await self.call(tool))
        confirm = self.selection(item)
        await self.publish(server, [dict(confirm, tool_id=str(uuid4()))], 412)
        saved, = (await self.publish(server, [confirm]))["items"]
        self.assertEqual(saved["tool_id"], tool["tool_id"])
        self.assertTrue(saved["enabled"])
        self.assertEqual((await self.resolve(tool))[0]["inputSchema"], schema)
        self.pages[None]["tools"] = []
        self.assertEqual((await self.scan(server))["changes"]["missing"], 1)
        self.assertEqual((await self.items(server))[0]["status"], "missing")
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.pages[None]["tools"] = [remote(inputSchema=schema, annotations={"readOnlyHint": False})]
        self.assertEqual((await self.scan(server))["changes"]["review"], 1)
        review, = await self.items(server)
        self.assertEqual(review["status"], "review")
        self.assertEqual(review["blocked_reason"], "SIDE_EFFECTS_CONFLICT")
        denied = await self.publish(server, [self.selection(review)], 409)
        self.assertEqual((denied["code"], denied["item_index"]), ("SIDE_EFFECTS_CONFLICT", 0))
        self.pages[None]["tools"] = [remote(inputSchema=schema)]
        await self.scan(server)
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        await self.publish(server, [self.selection((await self.items(server))[0])])
        self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_read_only_hint_diff_tracks_last_approval_and_not_last_scan(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        item, = await self.items(server)
        url = ITEMS + "/" + item["id"]
        self.pages[None] = {"tools": [remote(annotations={"readOnlyHint": True})]}
        await self.scan(server)
        changed = await self.api("GET", url)
        self.assertEqual(changed["changed_paths"], ["/read_only_hint"])
        self.assertEqual(changed["blocked_reason"], "UPDATE_REQUIRED")
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        await self.scan(server)
        self.assertEqual(await self.api("GET", url), changed)
        await self.publish(server, [self.selection(changed)])
        self.assertEqual((await self.api("GET", url))["changed_paths"], [])
        self.pages[None] = {"tools": [remote(description="Changed")]}
        await self.scan(server)
        self.assertEqual((await self.api("GET", url))["changed_paths"], ["/description", "/read_only_hint"])
        self.pages[None] = {"tools": [remote(annotations={"readOnlyHint": True})]}
        await self.scan(server)
        reverted = await self.api("GET", url)
        self.assertEqual(reverted["changed_paths"], [])
        self.assertEqual(reverted["status"], "changed")
        self.assertFalse((await self.resolve(tool))[0]["valid"])

    @running
    async def test_suggested_names_exclude_occupied_names_even_when_disabled(self):
        first = await self.create(prefix=self.prefix)
        second = await self.create("second", prefix=self.prefix)
        await self.activate(first)
        await self.activate(second)
        a, = await self.items(first)
        self.assertEqual(a["suggested_name"], self.prefix + "lookup")
        await self.publish(first, [self.selection(a)])
        b, = await self.items(second)
        self.assertIsNone(b["suggested_name"])
        self.assertIsNone((await self.api("GET", ITEMS + "/" + b["id"]))["suggested_name"])
        self.assertEqual((await self.publish(second, [self.selection(b)], 409))["code"], "NAME_CONFLICT")

    @running
    async def test_incomplete_pages_never_replace_a_catalog(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        original = await self.items(server)
        self.pages[None] = {"tools": [remote("other")], "nextCursor": "next"}
        for page, failure in (
            ({"tools": [remote("other")]}, "DUPLICATE_REMOTE_NAME"),
            ({"tools": [], "nextCursor": "next"}, "INVALID_CURSOR"),
            ({"tools": [remote(description="a" * 65536)]}, "INVALID_SCHEMA"),
            ({"tools": [remote(inputSchema={"type": "object", "$ref": "#missing"})]}, "INVALID_SCHEMA"),
            ({"tools": [remote(description=SECRET)]}, "SECRET_ECHO"),
            (httpx.ReadTimeout("private exception"), "TIMEOUT"),
            (httpx.ReadError("private exception"), "UNREACHABLE"),
        ):
            with self.subTest(failure=failure):
                self.pages["next"] = page
                result = await self.scan(server, "failed")
                self.assertEqual(result["error_code"], failure)
                if failure == "UNREACHABLE":
                    self.assertEqual((await self.api("GET", path(server)))["health"], "unreachable")
                self.assertIsNone(result["changes"])
                self.assertEqual(await self.items(server), original)
                self.assertTrue((await self.resolve(tool))[0]["valid"])
                async with transaction(self.store) as db:
                    self.assertIsNone(await one(db, "SELECT 1 FROM mcp_scan_stage WHERE job_id=%s", (result["id"],)))
        self.pages["next"] = {"tools": [remote()]}
        result = await self.scan(server)
        self.assertEqual((result["tool_count"], result["page_count"]), (2, 2))
        self.pages = {None: {"tools": []}}
        await self.scan(server)
        missing, = await self.items(server)
        self.assertEqual((missing["status"], missing["published"]["tool_id"]), ("missing", tool["tool_id"]))

    @running
    async def test_auth_block_requires_full_scan_and_no_business_retry(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        for status, failure in ((401, "AUTH_FAILED"), (403, "FORBIDDEN")):
            self.responses["tools/list"] = httpx.Response(status, text=SECRET)
            result = await self.scan(server, "failed")
            self.assertEqual(result["error_code"], failure)
            self.responses.clear()
            await self.scan(server, kind="probe")
            self.assertFalse((await self.resolve(tool))[0]["valid"])
            self.assertEqual((await self.items(server))[0]["blocked_reason"], "AUTH_BLOCKED")
            await self.scan(server)
            self.assertTrue((await self.resolve(tool))[0]["valid"])
        self.responses["tools/call"] = httpx.Response(403)
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.assertTrue((await self.resolve(tool))[0]["valid"])
        self.responses.clear()
        self.result = {"content": [{"type": "text", "text": SECRET}]}
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.responses["initialize"] = httpx.Response(401)
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 2)

    @running
    async def test_initialized_notification_denial_blocks_until_full_discovery(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        self.requests.clear()
        self.responses["notifications/initialized"] = httpx.Response(403, text=SECRET)
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.assertEqual([rpc["method"] for _, rpc in self.requests], ["initialize", "notifications/initialized"])
        current = await self.api("GET", path(server))
        self.assertTrue(current["auth_blocked"])
        self.assertEqual(current["health"], "forbidden")
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.responses.clear()
        await self.scan(server, kind="probe")
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        await self.scan(server)
        self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_dispatch_rechecks_after_handshake_and_handles_deadlines(self):
        server = await self.create(timeout_ms=1000)
        await self.activate(server)
        tool = await self.active_tool(server)

        async def timeout(method):
            if method == "tools/call":
                await asyncio.sleep(5)

        self.before = timeout
        response = await self.call(tool)
        self.assertIn("TIMEOUT", str(response))
        row, = (await self.api("GET", "/admin/v1/tool-failures"))["items"]
        self.assertEqual((row["stage"], row["cause"], row["timeout_ms"]), ("call", "TIMEOUT", 1000))
        self.assertTrue(row["dispatched"])
        self.assertIsNone(row["upstream_http"])
        self.assertIn("可能已执行", row["message"])
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 1)

        async def stop(method):
            if method == "initialize":
                await self.switch(server, False)

        self.before = stop
        response = await self.call(tool)
        self.assertIn("TOOL_UNAVAILABLE", str(response))
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 1)

    @running
    async def test_activation_without_tools_and_conditional_management(self):
        self.pages = {None: {"tools": []}}
        server = await self.create()
        sid = path(server)
        self.assertEqual((await self.api("GET", sid))["etag"], server["etag"])
        await self.api("PATCH", sid, {"timeout_ms": 2000}, status=428)
        await self.api("PATCH", sid, {"secret": SECRET}, condition(server), 400)
        await self.api("PATCH", sid, {"enabled": True}, condition(server), 400)
        await self.api("PATCH", sid, {"auto_discover": "false"}, condition(server), 400)
        previous = condition(server)
        updated = await self.api("PATCH", sid, {"name": self.prefix + "updated"}, previous)
        self.assertEqual(server["id"], updated["id"])
        await self.api("PATCH", sid, {"name": self.prefix}, previous, 412)
        await self.scan(updated, kind="probe")
        self.assertEqual(await self.items(updated), [])
        self.assertFalse((await self.api("GET", sid))["catalog_ready"])
        await self.switch(updated, True)
        self.assertFalse((await self.api("GET", sid))["catalog_ready"])
        job = await self.finish()
        self.assertEqual((job["kind"], job["trigger_kind"], job["tool_count"]), ("discover", "enable", 0))
        self.assertTrue((await self.api("GET", sid))["catalog_ready"])
        self.assertEqual((await self.switch(updated, True))["job_id"], None)
        self.assertFalse(any(r["method"] == "tools/call" for _, r in self.requests))

    @running
    async def test_publication_is_atomic_and_concurrent_registration_has_one_winner(self):
        self.pages = {None: {"tools": [remote("a"), remote("b")]}}
        server = await self.create()
        await self.activate(server)
        a, b = await self.items(server)
        create = self.selection(a)
        same_name = self.selection(b)
        result = await self.publish(server, [create, same_name], 409)
        self.assertEqual((result["code"], result["item_index"]), ("NAME_CONFLICT", 1))
        self.assertEqual(len(await self.items(server, status="new")), 2)
        await self.publish(server, [create, create], 400)
        await self.publish(server, [create] * 51, 413)
        await self.publish(server, [dict(create, item_etag="*")], 400)
        await self.publish(server, [{k: v for k, v in create.items() if k != "item_etag"}], 428)
        results = await asyncio.gather(*(
            self.client.post(path(server, "/publications"), json={"items": [create]},
                             headers={"If-Source-Match": server["etag"]}) for _ in range(2)))
        self.assertEqual(sorted(r.status_code for r in results), [200, 412])
        write = await self.active_tool(server, "write", True, b)
        self.assertTrue((await self.resolve(write))[0]["sideEffects"])
        self.assertIn("error", await self.call(write))
        self.assertFalse(any(r["method"] == "tools/call" for _, r in self.requests))

    @running
    async def test_limit_boundaries_are_atomic_and_do_not_truncate(self):
        server = await self.create()
        await self.activate(server)
        prior = await self.items(server)
        self.pages = {None: {"tools": [remote("first")], "nextCursor": "next"},
                      "next": {"tools": [remote("last")]}}
        for key in ("MAX_PAGES", "MAX_ITEMS", "MAX_BYTES"):
            with self.subTest(key=key), patch("kora_mcp.adapters.mcp.client." + key, 1):
                self.assertEqual((await self.scan(server, "failed"))["error_code"], "SCAN_LIMIT")
                self.assertEqual(await self.items(server), prior)
        with patch("kora_mcp.adapters.mcp.client.MAX_PAGES", 2), patch("kora_mcp.adapters.mcp.client.MAX_ITEMS", 2):
            job = await self.scan(server)
        self.assertEqual((job["page_count"], job["tool_count"]), (2, 2))
        self.assertEqual([i["remote_name"] for i in await self.items(server)], ["first", "last"])

    @running
    async def test_mcp_listing_stale_publisher_and_tool_switch(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        listing = {"id": 2, "jsonrpc": "2.0", "method": "tools/list"}
        headers = {"Accept": "application/json, text/event-stream", "X-MCP-Tool-Names": tool["name"]}
        response = await self.api("POST", "/mcp", listing, headers)
        self.assertEqual(response["result"]["tools"][0]["name"], tool["name"])
        self.assertNotIn(tool["tool_id"], str(response))
        self.pages[None]["tools"] = [remote(description="changed")]
        await self.scan(server)
        self.assertFalse((await self.api("POST", "/mcp", listing, headers))["result"]["tools"])
        item, = await self.items(server)
        previous = self.selection(item)
        await self.api("PATCH", "/admin/v1/tools/" + tool["tool_id"], {"enabled": False},
                       {"If-Match": previous["tool_etag"], "If-Source-Match": server["etag"]})
        await self.publish(server, [previous], 412)
        latest, = await self.items(server)
        confirmed, = (await self.publish(server, [self.selection(latest)]))["items"]
        self.assertFalse(confirmed["enabled"])
        self.assertFalse((await self.resolve(tool))[0]["valid"])

    @running
    async def test_client_token_requires_id_and_keeps_operator_routes_private(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        with patch.dict(os.environ, MCP_ADMIN_TOKEN="test-admin-only"):
            app = create_app("127.0.0.1", "entry-token")
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
            ) as client:
                self.assertEqual((await client.get(path(server))).status_code, 401)
                self.assertEqual((await client.get(path(server), headers={
                    "Authorization": "Bearer entry-token"})).status_code, 404)
                self.assertEqual((await client.get(path(server), headers={
                    "Authorization": "Bearer test-admin-only"})).status_code, 200)
                response = await client.post("/mcp", headers={"Authorization": "Bearer entry-token",
                    "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "method": "tools/call",
                    "id": 1, "params": {"name": tool["name"] + "_missing", "arguments": {"id": "001"}}})
                self.assertEqual(response.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
                business = {"Authorization": "Bearer entry-token", "Accept": "application/json, text/event-stream"}
                info = await client.get("/admin/v1/tools/" + tool["tool_id"], headers=business)
                self.assertEqual(info.status_code, 200)
                self.assertNotIn(server["endpoint"], info.text)
                call = {"name": tool["name"], "arguments": {"id": "001"}}
                response = await client.post("/mcp", headers=business, json={
                    "jsonrpc": "2.0", "method": "tools/call", "id": 2, "params": call})
                self.assertFalse(response.json()["result"]["isError"])
                self.assertEqual(self.requests[-1][0].headers["authorization"], "Bearer " + SECRET)
