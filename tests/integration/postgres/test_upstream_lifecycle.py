"""Scheduling, takeover and emergency stops across independent registry transactions."""

import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import patch

from kora_mcp.core.errors import GatewayError
from kora_mcp_server import workers
from kora_mcp_store.deployment import init_db
from kora_mcp_store.upstreams import jobs
from kora_mcp_store.upstreams.storage import one, transaction
from tests.support import legacy
from tests.support.gateway import running
from tests.support.management import TEST_DSN
from tests.support.upstreams import (
    ITEMS,
    JOBS,
    SERVERS,
    SOURCES,
    TARGETS,
    TOOLS,
    UpstreamCase,
    condition,
    path,
    remote,
    setting,
)


class ManagedLifecycle(UpstreamCase):
    async def discovery_time(self, server, *, make_due=False):
        async with transaction(self.store) as db:
            query = "SELECT next_discovery_at FROM mcp_server_state WHERE server_id=%s"
            if make_due:
                query = """UPDATE mcp_server_state SET next_discovery_at=now()-interval '1 minute'
                           WHERE server_id=%s RETURNING next_discovery_at"""
            return (await one(db, query, (server["id"],)))["next_discovery_at"]

    @running
    async def test_probe_and_recovery_expiry_preserve_due_discovery(self):
        server = await self.create(auto_discover=True, interval_seconds=86400)
        await self.activate(server)
        await self.enqueue(server, "probe")
        due = await self.discovery_time(server, make_due=True)
        for kind, trigger in (("probe", "manual"), ("discover", "timer")):
            for origin in (trigger, "recovery"):
                job = await jobs.claim(self.store)
                self.assertIsNotNone(job)
                self.assertEqual((job["kind"], job["trigger_kind"]), (kind, origin))
                async with transaction(self.store) as db:
                    await db.execute("UPDATE mcp_job SET lease_until=now()-interval '1 second' WHERE id=%s",
                                     (job["id"],))
                await jobs.tick(self.store)
                self.assertFalse(await jobs.finish(self.store, job, None, 1))
                expired = await self.api("GET", JOBS + "/" + str(job["id"]))
                self.assertEqual((expired["status"], expired["error_code"]), ("failed", "LEASE_EXPIRED"))
            state = await self.api("GET", path(server))
            self.assertEqual(state["last_error_code"], "LEASE_EXPIRED")
            self.assertTrue(state["catalog_ready"])
            if kind == "probe":
                self.assertEqual(await self.discovery_time(server), due)
            else:
                self.assertGreater(await self.discovery_time(server), due)
            await jobs.tick(self.store)
        self.assertIsNone(await jobs.claim(self.store))

    @running
    async def test_full_form_preserves_due_discovery_until_schedule_actually_changes(self):
        server = await self.create(auto_discover=True, interval_seconds=86400)
        await self.activate(server)
        due = await self.discovery_time(server, make_due=True)
        fields = {k: server[k] for k in ("prefix", "auto_discover", "interval_seconds", "timeout_ms")}
        fields["name"] = self.prefix + "_edited"
        server.update(await self.api("PATCH", path(server), fields, condition(server)))
        self.assertEqual(await self.discovery_time(server), due)
        await jobs.tick(self.store)
        job = await self.finish()
        self.assertEqual((job["kind"], job["trigger_kind"]), ("discover", "timer"))
        original = await self.discovery_time(server)
        server.update(await self.api("PATCH", path(server), {"interval_seconds": 60}, condition(server)))
        changed = await self.discovery_time(server)
        self.assertLess(changed, original)
        self.assertGreater(changed, due)
        server.update(await self.api("PATCH", path(server), {"auto_discover": False}, condition(server)))
        self.assertIsNone(await self.discovery_time(server))
        await self.api("PATCH", path(server), {"auto_discover": True}, condition(server))
        self.assertIsNotNone(await self.discovery_time(server))

    @running
    async def test_shorter_timeout_requires_new_probe_without_dropping_a_live_catalog(self):
        server = await self.create(timeout_ms=6000)
        await self.scan(server, kind="probe")
        for timeout in (6000, 7000, 3000):
            server.update(await self.api("PATCH", path(server), {"timeout_ms": timeout}, condition(server)))
            self.assertEqual(server["verified"], timeout >= 6000)
        self.assertEqual((await self.switch(server, True, 409))["code"], "TEST_REQUIRED")
        await self.activate(server)
        tool = await self.active_tool(server)
        state = await self.api("PATCH", path(server), {"timeout_ms": 1000}, condition(server))
        self.assertFalse(state["verified"])
        self.assertTrue(state["enabled"])
        self.assertTrue(state["catalog_ready"])
        self.assertTrue((await self.resolve(tool))[0]["valid"])
        await self.scan(state, kind="probe")
        self.assertTrue((await self.api("GET", path(server)))["verified"])

    @running
    async def test_active_job_reuse_timer_lease_and_cancel(self):
        server = await self.create(auto_discover=True, interval_seconds=60)
        await self.activate(server)
        first, second = await asyncio.gather(*(self.enqueue(server, "discover") for _ in range(2)))
        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["reused"], second["reused"])
        self.assertEqual((await self.enqueue(server, "probe", 409))["code"], "JOB_BUSY")
        busy = await self.api("PATCH", path(server), {"timeout_ms": 3000}, condition(server), 409)
        self.assertEqual(busy["code"], "JOB_BUSY")
        claims = await asyncio.gather(*(jobs.claim(self.store) for _ in range(2)))
        old, = [j for j in claims if j]
        self.assertTrue(await jobs.valid(self.store, old, renew=True))
        async with transaction(self.store) as db:
            await db.execute("UPDATE mcp_job SET lease_until=now()-interval '1 minute' WHERE id=%s", (old["id"],))
        await asyncio.gather(jobs.tick(self.store), jobs.tick(self.store))
        self.assertFalse(await jobs.finish(self.store, old, None, 1))
        expired = await self.api("GET", JOBS + "/" + first["id"])
        self.assertEqual(expired["error_code"], "LEASE_EXPIRED")
        self.assertIsInstance(expired["duration_ms"], int)
        recovered = await self.finish()
        self.assertEqual(recovered["trigger_kind"], "recovery")
        self.assertNotEqual(recovered["id"], first["id"])
        async with transaction(self.store) as db:
            await db.execute("UPDATE mcp_server_state SET next_probe_at=now(),next_discovery_at=now() WHERE server_id=%s",
                             (server["id"],))
        await jobs.tick(self.store)
        task = await jobs.claim(self.store)
        self.assertEqual((task["trigger_kind"], task["kind"]), ("timer", "discover"))
        await self.switch(server, False)
        self.assertFalse(await jobs.valid(self.store, task))
        self.assertFalse(await jobs.finish(self.store, task, None, 123))
        cancelled = await self.api("GET", JOBS + "/" + str(task["id"]))
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsInstance(cancelled["duration_ms"], int)
        await jobs.tick(self.store)
        self.assertIsNone(await jobs.claim(self.store))
        self.assertFalse((await self.api("GET", path(server)))["catalog_ready"])

    @running
    async def test_stop_waits_for_uncommitted_page_and_clears_it_before_returning(self):
        server = await self.create()
        await self.activate(server)
        await self.enqueue(server, "discover")
        job = await jobs.claim(self.store)
        definition = {"description": "Find a record", "read_only_hint": None,
                      "input_schema": {"type": "object"}, "output_schema": None}

        async with asyncio.timeout(5):
            async with transaction(self.store) as writer:
                # Delay the page commit until cancellation has begun waiting on the job row.
                @asynccontextmanager
                async def held_transaction(store):
                    yield writer

                with patch.object(jobs, "transaction", held_transaction):
                    await jobs.stage_page(self.store, job, [("lookup", definition)], 120)
                stop = asyncio.create_task(self.switch(server, False))
                while not stop.done():
                    blocked = await one(writer, """
                        SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid))
                    """)
                    if blocked:
                        break
                    await asyncio.sleep(.01)
                self.assertFalse(stop.done())
            await stop
        async with transaction(self.store) as db:
            row = await one(db, """SELECT status, (SELECT count(*) FROM mcp_scan_stage WHERE job_id=j.id) AS staged
                               FROM mcp_job j WHERE id=%s""", (job["id"],))
        self.assertEqual(row, {"status": "cancelled", "staged": 0})
        self.assertFalse(await jobs.finish(self.store, job, None, 1))

    @running
    async def test_background_worker_consumes_queue_and_stops(self):
        server = await self.create()
        ticket = await self.enqueue(server, "probe")
        async with asyncio.timeout(6), workers.running(self.store, 2):
            while True:
                job = await self.api("GET", JOBS + "/" + ticket["id"])
                if job["status"] not in ("queued", "running"):
                    break
                await asyncio.sleep(0.03)
        self.assertEqual(job["status"], "succeeded")

    @running
    async def test_rotation_requires_target_bound_preview_and_review(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        await self.switch(server, False)

        async def replace(target, *, check=False):
            dest = {k: target[k] for k in ("endpoint", "auth_type")}
            preview = await self.api("POST", path(server, "/impact"), {"action": "connection", **dest},
                                     condition(server))
            self.assertEqual(preview["items"][0]["tool_id"], tool["tool_id"])
            headers = {**condition(server), "X-Impact-Token": preview["impact_token"]}
            url = path(server, "/connection")
            if check:
                await self.api("PUT", url, setting("other"), headers, 412)
                await self.api("PUT", url, {**target, "secret": ""}, headers, 400)
                with patch.dict(os.environ, MCP_UPSTREAM_KEYS="{}"):
                    await self.api("PUT", url, target, headers, 503)
                self.assertEqual((await self.api("GET", path(server)))["etag"], server["etag"])
            server.update(await self.api("PUT", url, target, headers))
            self.assertFalse(server["verified"])
            await self.activate(server)

        self.requests.clear()
        await replace(setting(self.prefix + "orders", secret="rotated-key"), check=True)
        self.assertTrue((await self.resolve(tool))[0]["valid"])
        self.assertTrue(all(r.headers["authorization"] == "Bearer rotated-key" for r, _ in self.requests))
        await self.switch(server, False)
        self.requests.clear()
        await replace(setting(self.prefix + "other", "api_key", "new-value"))
        self.assertTrue(all(r.headers["X-API-Key"] == "new-value" for r, _ in self.requests))
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        review, = await self.items(server)
        self.assertEqual(review["status"], "review")
        updated, = (await self.publish(server, [self.selection(review)]))["items"]
        self.assertEqual((updated["tool_id"], updated["enabled"]), (tool["tool_id"], True))
        self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_management_pages_and_impact_detect_membership_change(self):
        self.pages[None]["tools"] = [remote("a"), remote("b")]
        server = await self.create()
        await self.create("other")
        await self.activate(server)
        first = await self.api("GET", SERVERS, params={"q": self.prefix, "limit": 1})
        second = await self.api("GET", SERVERS, params={"q": self.prefix, "cursor": first["next_cursor"]})
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        await self.api("GET", SERVERS, params={"cursor": first["next_cursor"]}, status=400)
        healthy = await self.api("GET", SERVERS, params={"q": self.prefix, "enabled": "true", "health": "healthy"})
        self.assertEqual([r["id"] for r in healthy["items"]], [server["id"]])
        for url in (JOBS, ITEMS):
            params = {"server_id": server["id"], "limit": 1}
            first = await self.api("GET", url, params=params)
            second = await self.api("GET", url, params={**params, "cursor": first["next_cursor"]})
            self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
            self.assertIsNone(second["next_cursor"])
        for item in await self.items(server):
            await self.active_tool(server, item["remote_name"], item=item)
        await self.switch(server, False)
        await self.scan(server, kind="probe")
        url = path(server, "/impact")
        first = await self.api("POST", url, {"action": "enable"}, condition(server), params={"limit": 1})
        second = await self.api("POST", url, {"action": "enable"}, condition(server), params={"cursor": first["next_cursor"]})
        self.assertEqual(first["affected_count"], 2)
        self.assertEqual(first["impact_token"], second["impact_token"])
        item, _ = await self.items(server)
        ref = item["published"]
        await self.api("PATCH", TOOLS + "/" + ref["tool_id"], {"enabled": False},
                       {"If-Match": ref["tool_etag"], "If-Source-Match": server["etag"]})
        await self.api("PATCH", path(server, "/enabled"), {"enabled": True},
                       {**condition(server), "X-Impact-Token": first["impact_token"]}, 412)
        await self.api("POST", url, {"action": "enable"}, condition(server), 412, params={"cursor": first["next_cursor"]})

    @running
    async def test_old_registration_routes_cannot_replace_a_managed_binding(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        url = TOOLS + "/" + tool["tool_id"]
        source = SOURCES + "/" + server["source_key"]
        summary = await self.api("GET", source)
        self.assertEqual(summary["server_id"], server["id"])
        self.assertEqual(summary["source_etag"], server["etag"])
        self.assertIn(summary, (await self.api("GET", SOURCES, params={"limit": 200}))["items"])
        await self.api("POST", source + "/discover", {"group_name": self.group}, status=409)
        body = {"kind": "mcp", "endpoint_ref": "env:OLD_URL"}
        await self.api("PUT", source, body, condition(server), 409)
        await self.api("PUT", SOURCES + "/" + self.prefix, body, {"If-None-Match": "*"}, 409)
        response = await self.client.get(url)
        detail = response.json()
        self.assertEqual(detail["discovery_status"], "current")
        self.assertNotIn("source_endpoint_ref", detail)
        self.assertEqual(detail["source_etag"], server["etag"])
        headers = {"If-Source-Match": server["etag"], "If-Match": response.headers["etag"]}
        config = detail["config"]
        await self.api("POST", TOOLS, {"name": self.prefix + "extra", "config": config},
                       {"If-Source-Match": server["etag"]}, 409)
        for change in ({"description": "bad"}, {"target": {"remote_name": "other"}}, {"side_effects": True}):
            await self.api("PUT", url, {**config, **change}, headers, 409)
        for doc in ({"tools": {self.prefix + "extra": config}}, {"sources": {self.prefix: body}}):
            for options in ({}, {"skip_existing": True}, {"dry_run": True, "update": True, "preview_key": b"x"}):
                with self.assertRaises(GatewayError) as caught:
                    await self.store.import_config(doc, **options)
                self.assertEqual(caught.exception.code, "MANAGED_SOURCE")
        await self.api("PUT", url, {**config, "timeout_ms": 2300}, headers)
        with patch.dict(os.environ, MCP_UPSTREAM_KEYS="{}"):
            self.assertFalse((await self.resolve(tool))[0]["valid"])
            self.assertEqual((await self.api("GET", url))["blocked_reason"], "KEY_UNAVAILABLE")
            await self.switch(server, False)
        self.assertEqual((await self.api("GET", url))["blocked_reason"], "SERVER_DISABLED")

    @running
    async def test_adoption_cannot_convert_client_bindings_to_shared(self):
        await legacy.seed(self.prefix, {"endpoint_ref": "env:OLD_URL"})
        async with transaction(self.store) as db:
            await db.execute("""UPDATE tool_source SET options='{"binding_mode":"client"}'
                                WHERE source_key=%s""", (self.prefix,))
        source = SOURCES + "/" + self.prefix
        headers = {"If-Source-Match": (await self.client.get(source)).headers["etag"]}
        dest = setting(self.prefix)
        preview = {key: dest[key] for key in ("endpoint", "auth_type")}
        conflict = await self.api("POST", source + "/adoption-impact", preview, headers, 409)
        self.assertEqual(conflict["code"], "BINDING_CONFLICT")
        create = {"name": self.prefix, "adopt_source_key": self.prefix, "connection": dest}
        headers["X-Impact-Token"] = "invalid"
        self.assertEqual((await self.api("POST", SERVERS, create, headers, 409))["code"], "BINDING_CONFLICT")

    @running
    async def test_anonymous_legacy_conflicts_and_takeover_preserve_uuids(self):
        await legacy.seed(self.prefix, {"endpoint_ref": "env:OLD_URL"})
        async with transaction(self.store) as db:
            await db.execute("INSERT INTO tool_group(group_name,enabled) VALUES (%s,true)", (self.group,))
            ids = []
            for letter in ("a", "b"):
                obj = await one(db, """INSERT INTO tool(name,group_name,source_key,kind,description,enabled,
                    timeout_ms,side_effects,input_schema,target) VALUES (%s,%s,%s,'mcp','old',true,10000,false,
                    '{"type":"object"}','{"remote_name":"lookup"}') RETURNING id::text""",
                    (self.prefix + letter, self.group, self.prefix))
                ids.append(obj["id"])
        self.assertEqual(await self.store.resolve_ids(ids), {})
        source = SOURCES + "/" + self.prefix
        await self.api("POST", source + "/discover", {"group_name": self.group}, status=422)
        self.assertFalse(self.requests)
        await init_db(TEST_DSN)
        await init_db(TEST_DSN)
        tag = (await self.client.get(source)).headers["etag"]
        headers = {"If-Source-Match": tag}
        dest = setting(self.prefix)
        preview = {k: v for k, v in dest.items() if k != "secret"}
        impact = await self.api("POST", source + "/adoption-impact", preview, headers)
        self.assertIsNone(impact["impact_token"])
        self.assertEqual(set(impact["conflicts"][0]["tool_ids"]), set(ids))
        async with transaction(self.store) as db:
            await db.execute("""UPDATE tool SET target='{"remote_name":"other"}' WHERE id=%s""", (ids[1],))
        impact = await self.api("POST", source + "/adoption-impact", preview, headers)
        headers.update({"X-Impact-Token": impact["impact_token"]})
        create = {"name": self.prefix + "_private", "adopt_source_key": self.prefix, "connection": dest}
        row = await self.api("POST", SERVERS, create, headers, 201)
        self.servers.append(row["id"])
        self.assertEqual(row["source_key"], self.prefix)
        self.assertEqual(row["registered_count"], 2)
        await self.api("POST", SERVERS, create, headers, 412)
        await self.activate(row)
        self.assertEqual(await self.store.resolve_ids(ids), {})
        review, = await self.items(row, status="review")
        saved, = (await self.publish(row, [self.selection(review)]))["items"]
        self.assertEqual(saved["tool_id"], ids[0])
        self.assertEqual(list(await self.store.resolve_ids(ids)), ids[:1])

    @running
    async def test_late_scan_page_during_disable_and_recovery_cannot_publish(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        self.pages = {None: {"tools": [remote("staged")], "nextCursor": "more"},
                      "more": {"tools": [remote("late")]}}
        count = 0

        async def stop(method):
            nonlocal count
            if method == "tools/list":
                count += 1
                if count == 2:
                    await self.switch(server, False)

        self.before = stop
        job = await self.scan(server, "cancelled")
        self.assertEqual(job["page_count"], 1)
        current, = await self.items(server)
        self.assertEqual(current["published"]["tool_id"], tool["tool_id"])
        self.assertEqual(current["status"], "current")
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        async with transaction(self.store) as db:
            self.assertIsNone(await one(db, "SELECT 1 FROM mcp_scan_stage WHERE job_id=%s", (job["id"],)))

    @running
    async def test_takeover_during_legacy_handshake_stops_pending_business_call(self):
        source = await legacy.registered(self, self.prefix)
        target = setting(self.prefix)
        os.environ["FIRST_URL"] = target["endpoint"]
        os.environ["MCP_UPSTREAM_TARGETS"] = TARGETS
        name = self.prefix + "_existing"
        await self.store.import_config({
            "groups": {self.group: {"enabled": True}},
            "tools": {name: {"group_name": self.group, "enabled": True, "kind": "mcp", "side_effects": False,
                             "source_key": self.prefix, "description": "existing", "input_schema": {"type": "object"},
                             "target": {"remote_name": "lookup"}}},
        })
        url = SOURCES + "/" + self.prefix
        current = await self.client.get(url)
        self.assertEqual(current.json()["config"]["secret_ref"], source["secret_ref"])
        headers = {"If-Source-Match": current.headers["etag"]}
        impact = await self.api("POST", url + "/adoption-impact",
                                {k: v for k, v in target.items() if k != "secret"}, headers)
        headers["X-Impact-Token"] = impact["impact_token"]
        tool, = impact["items"]

        async def takeover(method):
            if method == "initialize":
                server = await self.api("POST", SERVERS,
                                        {"name": name, "connection": target, "adopt_source_key": self.prefix},
                                        headers, 201)
                self.servers.append(server["id"])

        self.before = takeover
        self.assertIn("TOOL_UNAVAILABLE", str(await self.call(tool)))
        self.assertEqual(len(self.servers), 1)
        self.assertEqual([rpc["method"] for _, rpc in self.requests], ["initialize"])
