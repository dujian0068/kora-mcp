"""Migration readiness, key rollover and runtime grants."""

import argparse
import base64
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from psycopg.conninfo import make_conninfo

from kora_mcp.adapters.mcp import security
from kora_mcp.core.errors import GatewayError
from kora_mcp_cli.main import run
from kora_mcp_server.app import create_app
from kora_mcp_store.deployment import ROLE, provision_runtime
from kora_mcp_store.upstreams import authorization, jobs, servers
from kora_mcp_store.upstreams.storage import one, secret_row, transaction
from tests.support import legacy
from tests.support.gateway import running
from tests.support.upstreams import SECRET, SERVERS, SOURCES, TOOLS, UpstreamCase, condition, path, remote, setting


class OperatorTests(UpstreamCase):
    @running
    async def test_audit_and_bounded_rekey_do_not_print_secrets(self):
        await legacy.seed(self.prefix, {"endpoint_ref": "env:OLD_URL"})
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        args = argparse.Namespace(command="audit-mcp", limit=200, after="")
        report = await run(args)
        old, = [r for r in report["items"] if r["source_key"] == self.prefix]
        self.assertIn("AUTH_REQUIRED", old["issues"])
        self.assertNotIn(server["source_key"], json.dumps(report))
        async with transaction(self.store) as db:
            before = await secret_row(db, server["id"])
        self.assertNotIn(SECRET.encode(), before["ciphertext"])
        keys = json.loads(os.environ["MCP_UPSTREAM_KEYS"])
        keys["v2"] = base64.b64encode(os.urandom(32)).decode()
        os.environ.update(MCP_UPSTREAM_KEYS=json.dumps(keys), MCP_UPSTREAM_KEY_ID="v2")
        args = argparse.Namespace(command="rekey-mcp", limit=1)
        self.assertEqual(await run(args), {"updated": 1, "remaining": 0})
        self.assertEqual(await run(args), {"updated": 0, "remaining": 0})
        del keys["v1"]
        os.environ["MCP_UPSTREAM_KEYS"] = json.dumps(keys)
        async with transaction(self.store) as db:
            after = await secret_row(db, server["id"])
        self.assertNotEqual(before["nonce"], after["nonce"])
        self.assertEqual(before["write_token"], after["write_token"])
        self.assertEqual(security.decrypt(after), SECRET)
        self.assertFalse((await self.call(tool))["result"]["isError"])

    @running
    async def test_legacy_audit_and_impact_reject_endpoint_already_managed(self):
        server = await self.create()
        source = {"kind": "mcp", "endpoint_ref": "env:OLD_URL", "secret_ref": "env:OLD_KEY"}
        await legacy.seed(self.prefix, source)
        with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps({self.prefix: source}),
                        OLD_URL=server["endpoint"], OLD_KEY=SECRET):
            report = await run(argparse.Namespace(command="audit-mcp", limit=200, after=""))
        row, = [r for r in report["items"] if r["source_key"] == self.prefix]
        self.assertIn("ENDPOINT_CONFLICT", row["issues"])
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertNotIn(server["endpoint"], json.dumps(report))
        url = SOURCES + "/" + self.prefix
        headers = {"If-Source-Match": (await self.client.get(url)).headers["etag"]}
        dest = {k: server[k] for k in ("endpoint", "auth_type")}
        result = await self.api("POST", url + "/adoption-impact", dest, headers, 409)
        self.assertEqual(result["code"], "ENDPOINT_CONFLICT")

    @running
    async def test_legacy_audit_detects_canonical_duplicates_across_pages_without_extra_dns(self):
        a, b, c = (self.prefix + suffix for suffix in ("a", "b", "c"))
        sources = {key: {"kind": "mcp", "endpoint_ref": "env:OLD_" + suffix, "secret_ref": "env:OLD_KEY"}
                   for key, suffix in zip((a, b, c), ("A", "B", "C"))}
        with patch.dict(os.environ, MCP_SOURCE_BINDINGS=json.dumps(sources), OLD_KEY=SECRET,
                        OLD_A="https://Old.example.test/mcp", OLD_B="https://old.example.test:443/mcp",
                        OLD_C="https://old.example.test/other"):
            try:
                for key, source in sources.items():
                    await legacy.seed(key, source)
                args = argparse.Namespace(command="audit-mcp", limit=1, after=self.prefix)
                for key in (a, b, c):
                    self.dns.reset_mock()
                    report = await run(args)
                    self.dns.assert_awaited_once()
                    row, = report["items"]
                    self.assertEqual(row["source_key"], key)
                    self.assertEqual(row["issues"], ["ENDPOINT_CONFLICT"] if key in (a, b) else [])
                    self.assertNotIn(SECRET, json.dumps(report))
                    self.assertNotIn("example.test", json.dumps(report))
                    args.after = report["next_after"]
                args.limit, args.after = 3, self.prefix
                rows = (await run(args))["items"]
                self.assertEqual([r["issues"] for r in rows], [["ENDPOINT_CONFLICT"], ["ENDPOINT_CONFLICT"], []])
                self.dns.side_effect = GatewayError(503, "TIMEOUT", "DNS timeout")
                rows = (await run(args))["items"]
                self.assertEqual([r["issues"] for r in rows], [["TIMEOUT", "ENDPOINT_CONFLICT"],
                                                             ["TIMEOUT", "ENDPOINT_CONFLICT"], ["TIMEOUT"]])
            finally:
                async with transaction(self.store) as db:
                    await db.execute("DELETE FROM tool_source WHERE source_key=ANY(%s::text[])", (list(sources),))

    @running
    async def test_plaintext_cannot_be_copied_into_public_server_settings(self):
        conn = setting(self.prefix)
        for extra in ({"name": "name-" + SECRET}, {"prefix": SECRET},
                      {"connection": {**conn, "endpoint": conn["endpoint"] + "/" + SECRET}}):
            result = await self.api("POST", SERVERS, {"name": self.prefix, "connection": conn, **extra}, status=422)
            self.assertEqual(result["code"], "INVALID_CONFIG")
        self.dns.assert_not_awaited()
        server = await self.create()
        for field in ("name", "prefix"):
            await self.api("PATCH", path(server), {field: SECRET}, condition(server), status=422)
        with patch.dict(os.environ, MCP_UPSTREAM_KEYS="{}"):
            await self.api("PATCH", path(server), {"timeout_ms": 2000}, condition(server), 503)
        dest = {k: server[k] for k in ("endpoint", "auth_type")}
        preview = await self.api("POST", path(server, "/impact"), {"action": "connection", **dest}, condition(server))
        headers = {**condition(server), "X-Impact-Token": preview["impact_token"]}
        for new in ({"secret": server["name"]}, {"secret": SECRET, "endpoint": dest["endpoint"] + "/" + SECRET}):
            await self.api("PUT", path(server, "/connection"), {**dest, **new}, headers, 422)
        self.assertEqual((await self.api("GET", path(server)))["etag"], server["etag"])
        await self.activate(server)
        self.assertTrue(all(r.headers.get("authorization") == "Bearer " + SECRET for r, _ in self.requests))

    @running
    async def test_new_endpoint_rejects_reused_credential_and_keeps_old_connection(self):
        server = await self.create()
        await self.scan(server, kind="probe")
        before = await self.api("GET", path(server))
        for auth in ("bearer", "api_key"):
            with self.subTest(auth=auth):
                dest = setting(self.prefix + "other", auth)
                target = {k: dest[k] for k in ("endpoint", "auth_type")}
                preview = await self.api("POST", path(server, "/impact"), {"action": "connection", **target},
                                         condition(server))
                headers = {**condition(server), "X-Impact-Token": preview["impact_token"]}
                self.requests.clear()
                problem = await self.api("PUT", path(server, "/connection"), dest, headers, 422)
                self.assertEqual(problem["code"], "INVALID_CONFIG")
                self.assertEqual(await self.api("GET", path(server)), before)
                self.assertFalse(self.requests)
        await self.scan(server, kind="probe")
        self.assertTrue(all(str(r.url) == server["endpoint"] and r.headers["Authorization"] == "Bearer " + SECRET
                            for r, _ in self.requests))

    @running
    async def test_credential_in_public_name_rolls_back_batch_and_rotation_checks_published_names(self):
        self.pages[None] = {"tools": [remote("a"), remote("b")]}
        server = await self.create(auth="api_key")
        await self.activate(server)
        first, second = await self.items(server)
        for field in ("name", "group_name"):
            with self.subTest(field=field):
                choice = {**self.selection(second, "b"), field: "prefix_" + SECRET}
                problem = await self.publish(server, [self.selection(first, "a"), choice], 422)
                self.assertEqual((problem["code"], problem["item_index"]), ("INVALID_CONFIG", 1))
                self.assertEqual(await self.items(server), [first, second])
        tool = await self.active_tool(server, "a", item=first)
        self.assertTrue((await self.resolve(tool))[0]["valid"])
        await self.switch(server, False)
        target = {k: server[k] for k in ("endpoint", "auth_type")}
        preview = await self.api("POST", path(server, "/impact"), {"action": "connection", **target}, condition(server))
        headers = {**condition(server), "X-Impact-Token": preview["impact_token"]}
        result = await self.api("PUT", path(server, "/connection"), {**target, "secret": tool["name"]}, headers, 422)
        self.assertEqual(result["code"], "INVALID_CONFIG")
        self.assertEqual((await self.api("GET", path(server)))["etag"], server["etag"])

    @running
    async def test_move_checks_current_credential_on_preview_and_commit_and_keeps_stops_available(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        url = TOOLS + "/" + tool["tool_id"]
        before = await self.client.get(url)
        headers = {"If-Match": before.headers["etag"], "If-Source-Match": server["etag"]}
        bad, good = self.prefix + "_" + SECRET, self.prefix + "_safe"
        await self.store.import_config({"groups": {name: {"enabled": True} for name in (bad, good)}})
        try:
            config = {**before.json()["config"], "group_name": good}
            preview = await self.api("POST", url + "/move-preview", config, headers)
            confirm = {**headers, "X-Move-Token": preview["move_token"]}
            unsafe = {**config, "group_name": bad}
            for method, target, conditions in (("POST", url + "/move-preview", headers), ("PUT", url, confirm)):
                error = await self.api(method, target, unsafe, conditions, 422)
                self.assertEqual(error["code"], "INVALID_CONFIG")
            with patch.dict(os.environ, MCP_UPSTREAM_KEYS="{}"):
                error = await self.api("PUT", url, config, confirm, 503)
                self.assertEqual(error["code"], "KEY_UNAVAILABLE")
            unchanged = await self.client.get(url)
            self.assertEqual(unchanged.headers["etag"], before.headers["etag"])
            self.assertEqual(unchanged.json(), before.json())
            with patch.object(security, "decrypt", side_effect=AssertionError("resolve should not decrypt")):
                self.assertEqual((await self.resolve(tool))[0]["group"], self.group)
            await self.api("PUT", url, config, confirm)
            self.assertEqual((await self.resolve(tool))[0]["group"], good)
            headers["If-Match"] = (await self.client.get(url)).headers["etag"]
            with patch.dict(os.environ, MCP_UPSTREAM_KEYS="{}"):
                await self.api("PATCH", url, {"enabled": False}, headers)
            self.assertFalse((await self.resolve(tool))[0]["valid"])
        finally:
            async with transaction(self.store) as db:
                await db.execute("UPDATE tool SET group_name=%s WHERE id=%s", (self.group, tool["tool_id"]))
                await db.execute("DELETE FROM tool_group WHERE group_name IN (%s,%s)", (bad, good))

    @running
    async def test_denied_connections_redirect_and_damaged_secret_fail_closed(self):
        connection = setting(self.prefix)
        for fields, status in (({"secret": ""}, 400), ({"auth_type": "basic"}, 400),
                               ({"secret": "bad\nheader"}, 400), ({"endpoint": "http://bad.test"}, 422),
                               ({"endpoint": "https://bad.test"}, 422),
                               ({"endpoint": connection["endpoint"] + "?token=bad"}, 422)):
            await self.api("POST", SERVERS, {"name": self.prefix, "connection": {**connection, **fields}},
                           status=status)
        server = await self.create()
        duplicate = {"name": self.prefix + "other", "connection": {**connection, "endpoint":
                     server["endpoint"].replace("/mcp", ":443/mcp")}}
        self.assertEqual((await self.api("POST", SERVERS, duplicate, status=409))["code"], "ENDPOINT_CONFLICT")
        self.responses["initialize"] = httpx.Response(307, headers={"location": "https://elsewhere.example.test"})
        with self.assertLogs("kora_mcp", level="INFO") as logs:
            result = await self.scan(server, "failed", "probe")
        self.assertNotIn(SECRET, str(logs.output))
        self.assertNotIn(server["endpoint"], str(logs.output))
        self.assertEqual(result["error_code"], "TARGET_DENIED")
        self.assertEqual(len(self.requests), 1)
        self.responses.clear()
        await self.activate(server)
        tool = await self.active_tool(server)
        async with transaction(self.store) as db:
            await db.execute("UPDATE mcp_server_secret SET ciphertext=%s WHERE server_id=%s",
                             (os.urandom(48), server["id"]))
        self.requests.clear()
        self.assertIn("error", await self.call(tool))
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.assertEqual((await self.items(server))[0]["blocked_reason"], "KEY_UNAVAILABLE")
        self.assertEqual((await self.scan(server, "failed"))["error_code"], "KEY_UNAVAILABLE")
        self.assertFalse(self.requests)
        await self.switch(server, False)

    @running
    async def test_retention_drains_full_batches_and_only_cleans_finished_stages(self):
        server = await self.create()
        recent = await self.scan(server, kind="probe")
        await self.enqueue(server, "probe")
        active = await jobs.claim(self.store)
        async with transaction(self.store) as db:
            await db.execute("""INSERT INTO mcp_job(server_id,server_token,kind,trigger_kind,status,created_at,
                                                      started_at,finished_at)
                SELECT id,write_token,'probe','timer','succeeded',now()-interval '32 days',
                       now()-interval '32 days',now()-interval '31 days'
                FROM mcp_server CROSS JOIN generate_series(1,501) WHERE id=%s""", (server["id"],))
            for jid in (recent["id"], active["id"]):
                await db.execute("INSERT INTO mcp_scan_stage VALUES (%s,'lookup','{}')", (jid,))
        self.assertTrue(await jobs.cleanup(self.store))
        self.assertFalse(await jobs.cleanup(self.store))
        async with transaction(self.store) as db:
            count = await one(db, "SELECT count(*) AS n FROM mcp_job WHERE server_id=%s", (server["id"],))
            self.assertEqual(count["n"], 2)
            self.assertIsNone(await one(db, "SELECT 1 FROM mcp_scan_stage WHERE job_id=%s", (recent["id"],)))
            self.assertTrue(await one(db, "SELECT 1 FROM mcp_scan_stage WHERE job_id=%s", (active["id"],)))
        await self.switch(server, False)

    @running
    async def test_probe_age_job_cleanup_and_api_validation(self):
        server = await self.create()
        job = await self.scan(server, kind="probe")
        async with transaction(self.store) as db:
            await db.execute("UPDATE mcp_server_state SET last_checked_at=now()-interval '6 minutes' WHERE server_id=%s",
                             (server["id"],))
            await db.execute("""UPDATE mcp_job SET created_at=now()-interval '32 days',
                started_at=now()-interval '32 days', finished_at=now()-interval '31 days' WHERE id=%s""",
                (job["id"],))
        await self.switch(server, True, 409)
        queued = await self.enqueue(server, "probe")
        async with transaction(self.store) as db:
            self.assertEqual((await one(db, "SELECT purge_mcp_jobs() AS n"))["n"], 1)
            self.assertIsNotNone(await one(db, "SELECT id FROM mcp_job WHERE id=%s", (queued["id"],)))
        await self.switch(server, False)
        await self.api("GET", SERVERS + "?enabled=0", status=400)
        await self.api("GET", SERVERS + "/bad", status=400)
        await self.api("GET", SERVERS + "/" + str(uuid4()), status=404)
        await self.api("PATCH", path(server), {"timeout_ms": 0}, condition(server), 400)
        await self.api("PATCH", path(server), {"prefix": "x"}, {"If-Match": "*"}, 400)
        res = await self.client.patch(path(server), content=b'{"name":"x","name":"y"}',
                                      headers={"Content-Type": "application/json", **condition(server)})
        self.assertEqual(res.status_code, 400)


@unittest.skipUnless(os.getenv("MCP_TEST_PROVISION_DSN"), "Provisioning requires a disposable cluster")
class RuntimePrivileges(UpstreamCase):
    owner = os.getenv("MCP_TEST_PROVISION_DSN")

    async def runtime_dsn(self):
        password = uuid4().hex
        with patch.dict(os.environ, MCP_RUNTIME_PASSWORD=password):
            await provision_runtime(self.owner)
        return make_conninfo(self.owner, user=ROLE, password=password)

    @running
    async def test_readyz_checks_effective_grants_for_each_instance_and_identity_protection(self):
        with patch.dict(os.environ, MCP_UPSTREAM_WORKERS="1"):
            worker = create_app("127.0.0.1")
        async with (worker.router.lifespan_context(worker),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=worker), base_url="http://127.0.0.1") as client,
                    await psycopg.AsyncConnection.connect(self.owner, autocommit=True) as owner):
            async def check(worker_status=200, api_status=200):
                self.assertEqual((await client.get("/readyz")).status_code, worker_status)
                self.assertEqual((await self.client.get("/readyz")).status_code, api_status)
                self.assertEqual((await client.get("/healthz")).status_code, 200)

            await check()
            for grant, api_status in (
                # Cancelling from the management API also clears both lease fields.
                ("UPDATE(lease_id,lease_until) ON kora_mcp.mcp_job", 503),
                ("UPDATE(enabled) ON kora_mcp.tool", 503),
                ("INSERT(inherit_timeout) ON kora_mcp.tool", 503),
                ("UPDATE(inherit_timeout) ON kora_mcp.tool", 503),
                ("INSERT(server_id) ON kora_mcp.tool_source", 503),
                ("DELETE ON kora_mcp.mcp_scan_stage", 503),
                ("DELETE ON kora_mcp.mcp_oauth_flow", 503),
                ("INSERT(ciphertext) ON kora_mcp.mcp_oauth_flow", 503),
                ("UPDATE(refresh_id,refresh_until) ON kora_mcp.mcp_server_secret", 503),
                ("INSERT(definition) ON kora_mcp.mcp_scan_stage", 200),
                ("UPDATE(page_count) ON kora_mcp.mcp_job", 200),
                ("EXECUTE ON FUNCTION kora_mcp.purge_mcp_jobs()", 200),
            ):
                with self.subTest(grant=grant):
                    await owner.execute(f"REVOKE {grant} FROM kora_mcp_runtime")
                    try:
                        await check(503, api_status)
                    finally:
                        await owner.execute(f"GRANT {grant} TO kora_mcp_runtime")
                    await check()
            await owner.execute("ALTER TABLE kora_mcp.tool DISABLE TRIGGER tool_keep_identity")
            try:
                await check(503, 503)
            finally:
                await owner.execute("ALTER TABLE kora_mcp.tool ENABLE TRIGGER tool_keep_identity")
            await check()

    @running
    async def test_runtime_can_exchange_and_refresh_with_limited_grants(self):
        server = await self.create()
        values = {"state": "temporary", "issuer": "https://login.example.test"}
        attempt = await authorization.save_flow(self.store, server["endpoint"], values)
        consumed = await authorization.consume_flow(
            self.store, server["endpoint"], attempt["flow_id"], values["state"])
        self.assertEqual(consumed, values)
        async with transaction(self.store) as db:
            await db.execute("UPDATE mcp_server SET auth_type='oauth2' WHERE id=%s", (server["id"],))
            await servers.save_secret(db, {**server, "auth_type": "oauth2"}, {"access_token": "first"})
            permissions = await one(db, """SELECT
                has_column_privilege('mcp_oauth_flow','expires_at','UPDATE,INSERT') OR
                has_column_privilege('mcp_oauth_flow','ciphertext','UPDATE') AS excess""")
            self.assertFalse(permissions["excess"])
        current = await self.store.load_upstream(server["id"])
        lease = await authorization.claim_refresh(self.store, current)
        self.assertIsNotNone(lease)
        self.assertTrue(await authorization.finish_refresh(self.store, current, lease, {"access_token": "rotated"}))
        updated = await self.store.load_upstream(server["id"])
        self.assertEqual(security.credential(updated), {"access_token": "rotated"})

    @running
    async def test_runtime_withdraws_one_tool_without_table_delete_or_rebinding(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        item, = await self.items(server)
        phantom = self.selection(item)
        path = TOOLS + "/" + tool["tool_id"]
        headers = {"If-Match": phantom["tool_etag"], "If-Source-Match": server["etag"]}
        async with transaction(self.store) as db:
            grants = await one(db, """SELECT has_table_privilege('tool','DELETE') AS raw,
                has_function_privilege('kora_mcp.withdraw_tool(uuid,uuid)','EXECUTE') AS checked""")
            self.assertEqual(grants, {"raw": False, "checked": True})
            for sql in ("DELETE FROM mcp_item WHERE tool_id=%s",
                        "UPDATE mcp_item SET tool_id=NULL,status='new' WHERE tool_id=%s"):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    async with db.transaction():
                        await db.execute(sql, (tool["tool_id"],))
        recorded = len(self.requests)
        response = await self.client.delete(path, headers=headers)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(response.content, b"")
        self.assertFalse((await self.resolve(tool))[0]["valid"])
        self.assertIn("error", await self.call(tool))
        self.assertEqual(len(self.requests), recorded)
        fresh, = await self.items(server)
        self.assertEqual(fresh["id"], item["id"])
        self.assertEqual(fresh["status"], "new")
        self.assertIsNone(fresh["published"])
        self.assertNotEqual(fresh["item_etag"], item["item_etag"])
        await self.publish(server, [phantom], status=412)
        new_tool = await self.active_tool(server)
        self.assertNotEqual(tool["tool_id"], new_tool["tool_id"])
        self.assertEqual((await self.client.delete(path, headers=headers)).status_code, 412)
        self.assertFalse((await self.call(new_tool))["result"]["isError"])
        self.pages[None]["tools"] = []
        await self.scan(server)
        removed, = await self.items(server)
        self.assertEqual(removed["status"], "missing")
        headers["If-Match"] = removed["published"]["tool_etag"]
        response = await self.client.delete(TOOLS + "/" + new_tool["tool_id"], headers=headers)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(await self.items(server), [])
        self.assertTrue(await self.store.ready())

    @running
    async def test_runtime_timeout_propagation_and_override_with_column_grants(self):
        server = await self.create(timeout_ms=17000)
        await self.activate(server)
        tool = await self.active_tool(server)
        url = TOOLS + "/" + tool["tool_id"]
        server.update(await self.api("PATCH", path(server), {"timeout_ms": 30000}, condition(server)))
        detail = await self.client.get(url)
        self.assertEqual(detail.json()["config"]["timeout_ms"], 30000)
        self.assertTrue(detail.json()["inherit_timeout"])
        headers = {"If-Match": detail.headers["etag"], "If-Source-Match": server["etag"]}
        await self.api("PUT", url, {**detail.json()["config"], "timeout_ms": 60000, "inherit_timeout": False}, headers)
        server.update(await self.api("PATCH", path(server), {"timeout_ms": 31000}, condition(server)))
        updated = await self.api("GET", url)
        self.assertFalse(updated["inherit_timeout"])
        self.assertEqual(updated["config"]["timeout_ms"], 60000)
        self.assertTrue(await self.store.ready())

    @running
    async def test_runtime_can_publish_but_cannot_reassign_identifiers(self):
        server = await self.create()
        await self.activate(server)
        self.assertFalse(await jobs.cleanup(self.store))
        tool = await self.active_tool(server)
        self.assertFalse((await self.call(tool))["result"]["isError"])
        async with transaction(self.store) as db:
            row = await one(db, """SELECT current_user AS role,
                has_table_privilege('mcp_server','DELETE') OR has_table_privilege('mcp_job','DELETE') OR
                has_column_privilege('mcp_item','id','UPDATE,INSERT') OR
                has_column_privilege('mcp_server','write_token','INSERT,UPDATE') AS excess,
                purge_mcp_jobs() AS deleted""")
            self.assertEqual(row["role"], ROLE)
            self.assertFalse(row["excess"])
        await self.switch(server, False)
