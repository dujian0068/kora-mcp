"""Gateway protocol and deployment behavior, with no database or network required."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch

import httpx

from kora_mcp import adapters, local
from kora_mcp.adapters import dispatch
from kora_mcp.local import discover
from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.app import create_app
from tests.support.documents import docx
from tests.support.gateway import (
    ADMIN,
    CLIENT,
    RPC,
    SELECT,
    fixture_id,
    mock_registry,
    offline_environment,
    running,
    selected_ids,
)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        self.app = create_app("127.0.0.1", "agent")
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765",
        ))
        self.store = self.app.state.store
        self.local = discover()["tools"]

    def enable_lookup(self):
        mock_registry(self.store, self.local)

    async def rpc(self, method="tools/list", params=None, headers=None, path="/mcp"):
        msg = {"id": 7, "jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        return await self.client.post(path, json=msg, headers=RPC | (headers or {}))

    @running
    async def test_invalid_registration_has_one_redacted_count_per_attempt(self):
        with self.assertLogs("kora_mcp") as logs:
            invalid = await self.client.post("/admin/v1/import", content=b"tools: {private: [",
                                             headers={**ADMIN, "Content-Type": "application/yaml"})
            missing = await self.client.put("/admin/v1/groups/private", headers=ADMIN, json={"enabled": True})
        self.assertEqual((invalid.status_code, missing.status_code), (422, 428))
        entries = [entry for entry in logs.output if "registration=" in entry]
        self.assertEqual(len(entries), 2)
        for entry, response, unit in zip(entries, (invalid, missing), ("batch", "record")):
            self.assertIn("request_id=" + response.headers["x-request-id"], entry)
            self.assertIn(f"unit={unit} created=0 updated=0 skipped=0 failed=1", entry)
            self.assertIn("failure=" + response.json()["code"], entry)
            self.assertNotIn("private", entry)

    @running
    async def test_diagnostic_only(self):
        self.assertEqual((await self.client.get("/healthz")).status_code, 200)
        self.assertEqual((await self.client.get("/readyz")).status_code, 503)
        response = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(["calculator"]))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        response = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(["any"]))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["request_id"], response.headers["X-Request-ID"])

    @running
    async def test_input_boundaries_and_separate_auth(self):
        for body, status in (({}, 400), ({"names": []}, 400), ({"names": ["x", "x"]}, 400),
                             ({"names": ["x"], "args": {}}, 400), ({"names": ["bad.*"]}, 400),
                             ({"ids": [str(i) for i in range(51)]}, 413)):
            response = await self.client.post(RESOLVE, json=body, headers=CLIENT)
            self.assertEqual(response.status_code, status)
        for path in (RESOLVE + "?group=", RESOLVE + "?group=x&group=y"):
            response = await self.client.post(path, json=selected_ids(["server_status"]), headers=CLIENT)
            self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.client.post(RESOLVE, json={}, headers=ADMIN)).status_code, 401)
        self.assertEqual((await self.client.get("/admin/v1/groups", headers=CLIENT)).status_code, 404)
        self.assertEqual((await self.client.get("/admin/")).status_code, 200)
        for value in ("", "x,x", "a,,b", "*", "bad.name"):
            self.assertEqual((await self.rpc(headers={SELECT: value})).status_code, 400)
        response = await self.client.post(RESOLVE, content=b"a" * 1048577, headers=CLIENT)
        self.assertEqual(response.status_code, 413)
        with self.assertRaises(ValueError):
            create_app("127.0.0.1", "deployer")

    @running
    async def test_invalid_mcp_group_stops_before_lookup(self):
        self.enable_lookup()
        for query in ("group=", "group=math&group=math", "group=math&group=time", "group=bad.name"):
            with self.subTest(query=query):
                response = await self.rpc("tools/call", {"name": "get_current_time"}, path="/mcp?" + query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["code"], "INVALID_GROUP")
        self.store.resolve.assert_not_awaited()

    @running
    async def test_selection_limit_across_header_lines_before_lookup(self):
        self.enable_lookup()
        names = ",".join(f"t{i}" for i in range(50))
        headers = [*RPC.items(), (SELECT, names), (SELECT, "calculator")]
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        response = await self.client.post("/mcp", headers=headers, json=msg)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["code"], "TOO_MANY_NAMES")
        self.store.resolve.assert_not_awaited()

    @running
    async def test_batch_one_lookup_input_order_and_public_fields(self):
        self.enable_lookup()
        names = ["date_calculate", "no_tool", "calculator", "server_status"]
        with patch.object(adapters, "execute", new_callable=AsyncMock) as run:
            result = await self.client.post(RESOLVE, json=selected_ids(names), headers=CLIENT | {SELECT: "x"})
            run.assert_not_awaited()
        self.store.resolve_ids.assert_awaited_once_with(selected_ids(names)["ids"])
        data = result.json()
        self.assertFalse(data["all_valid"])
        self.assertEqual([row["id"] for row in data["items"]], selected_ids(names)["ids"])
        self.assertEqual(data["items"][1], {"valid": False, "id": fixture_id("no_tool"), "code": "TOOL_UNAVAILABLE"})
        calculator = data["items"][2]
        self.assertEqual(set(calculator), {"name", "description", "inputSchema", "outputSchema",
                                           "valid", "id", "group", "sideEffects"})
        listed, = (await self.rpc(headers={SELECT: "calculator"})).json()["result"]["tools"]
        for field in ("inputSchema", "outputSchema"):
            self.assertEqual(calculator[field], listed[field])
        self.assertIn("表达式", calculator["inputSchema"]["properties"]["expression"]["description"])
        self.assertEqual(calculator["outputSchema"]["properties"]["value"]["type"], "string")
        self.assertIn("十进制", calculator["outputSchema"]["properties"]["value"]["description"])

    @running
    async def test_name_only_call_needs_no_discovery_or_arguments_and_respects_group(self):
        self.enable_lookup()
        params = {"name": "get_current_time"}
        ok = await self.rpc("tools/call", params, path="/mcp?group=time")
        self.assertFalse(ok.json()["result"]["isError"])
        self.store.resolve.assert_awaited_once_with(["get_current_time"], "time", execution=True)
        denied = await self.rpc("tools/call", params, path="/mcp?group=math")
        self.assertEqual(denied.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
        self.store.resolve_ids.assert_not_awaited()

    @running
    async def test_missing_name_cannot_be_replaced_by_metadata_or_arguments(self):
        self.enable_lookup()
        params = {"_meta": {"kora/toolId": fixture_id("calculator")},
                  "arguments": {"name": "calculator", "expression": "2+2"}}
        response = await self.rpc("tools/call", params)
        self.assertEqual(response.json()["error"]["code"], -32602)
        self.store.resolve.assert_not_awaited()
        self.store.resolve_ids.assert_not_awaited()

    @running
    async def test_concurrent_selections_and_direct_call(self):
        self.enable_lookup()
        requests = [
            self.rpc(), self.rpc(headers={SELECT: "get_current_time,missing"}),
            self.rpc(headers={SELECT: "calculator,get_current_time"}, path="/mcp?group=math"),
        ]
        results = await asyncio.gather(*requests)
        observed = [[t["name"] for t in response.json()["result"]["tools"]] for response in results]
        self.assertEqual(observed, [[], ["get_current_time"], ["calculator"]])
        args = {"name": "calculator", "arguments": {"expression": "2+2", "precision": 0}}
        ok = await self.rpc("tools/call", args)
        self.assertEqual(ok.json()["result"]["structuredContent"]["value"], "4")
        denied = await self.rpc("tools/call", args, {SELECT: "server_status"})
        self.assertEqual(denied.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
        self.assertEqual(denied.json()["error"]["data"]["request_id"], denied.headers["x-request-id"])

    @running
    async def test_research_tools_precheck_discovery_and_opaque_continuation(self):
        self.enable_lookup()
        names = ["web_fetch", "parse_document"]
        headers = {SELECT: ",".join(names)}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        docx(root / "report.docx")
        self.enterContext(patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="",
                                     MCP_DOCUMENT_ROOT=""))
        missing = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(names))
        self.assertEqual([v["valid"] for v in missing.json()["items"]], [False] * len(names))
        self.assertEqual((await self.rpc(headers=headers)).json()["result"]["tools"], [])
        for name in names:
            unavailable = await self.rpc("tools/call", {"name": name})
            self.assertEqual(unavailable.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")

        self.enterContext(patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="news.example",
                                     MCP_DOCUMENT_ROOT=str(root)))
        url = "https://news.example/report"
        html = "<title>公告</title><nav>导航栏</nav><main>收入为123</main>".encode()
        download = self.enterContext(patch("kora_mcp.tools.web.fetch._download",
                                           return_value=(url, html, "text/html")))
        with patch("kora_mcp.tools.documents.parse._open_document") as open_document:
            batch = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(names))
            self.assertTrue(batch.json()["all_valid"])
            listed = await self.rpc(headers=headers)
            self.assertEqual([x["name"] for x in listed.json()["result"]["tools"]], names)
            self.assertNotIn(str(root), batch.text + listed.text)
            open_document.assert_not_called()
            download.assert_not_called()

        async def call(name, **arguments):
            result = (await self.rpc("tools/call", {"name": name, "arguments": arguments}, headers)).json()["result"]
            self.assertFalse(result["isError"], result)
            return result["structuredContent"]

        with self.assertLogs(level="DEBUG") as logs:
            page = await call("web_fetch", url=url, max_chars=3)
            self.assertTrue(page["truncated"])
            self.assertEqual(page["final_url"], url)
            rest = await call("web_fetch", url=url, max_chars=3, cursor=page["next_cursor"])
            self.assertEqual(page["content"] + rest["content"], "收入为123")
            self.assertIsNone(rest["next_cursor"])
            with patch("os.path.isdir", wraps=os.path.isdir) as isdir:
                document = await call("parse_document", document_ref="report.docx", section="财务")
            self.assertEqual(sum(c.args == (str(root),) for c in isdir.call_args_list), 1)
            self.assertIn("收入 123", document["blocks"][0]["text"])
        for private in (url, str(root), "收入 123"):
            self.assertNotIn(private, str(logs.output))

    @running
    async def test_continuation_is_bound_to_each_public_alias(self):
        self.enable_lookup()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        docx(root / "report.docx")
        self.enterContext(patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="news.example", MCP_DOCUMENT_ROOT=str(root)))
        url = "https://news.example/report"
        self.enterContext(patch("kora_mcp.tools.web.fetch._download", return_value=(url, b"abcdef", "text/plain")))

        async def invoke(name, **arguments):
            response = await self.rpc("tools/call", {"name": name, "arguments": arguments}, {SELECT: name})
            return response.json()["result"]

        for tool, args in (("web_fetch", {"url": url}), ("parse_document", {"document_ref": "report.docx"})):
            left, right = tool + "_a", tool + "_b"
            self.local[left] = self.local[right] = self.local[tool]
            args["max_chars"] = 3
            first, second = await asyncio.gather(invoke(left, **args), invoke(right, **args))
            cursor = first["structuredContent"]["next_cursor"]
            self.assertTrue(cursor)
            self.assertNotEqual(cursor, second["structuredContent"]["next_cursor"])
            denied = await invoke(right, cursor=cursor, **args)
            self.assertTrue(denied["isError"])
            self.assertEqual(json.loads(denied["content"][0]["text"])["code"], "INVALID_CURSOR")
            continued = await invoke(left, cursor=cursor, **args)
            self.assertFalse(continued["isError"])

    @running
    async def test_document_check_uses_execution_deadline_and_never_dispatches_late(self):
        self.enable_lookup()
        self.local["parse_document"]["timeout_ms"] = 100
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, MCP_DOCUMENT_ROOT=root))
        entered, release, finished = Event(), Event(), Event()
        isdir = os.path.isdir

        def slow_directory(path):
            if path == root:
                entered.set()
                release.wait(3)
                finished.set()
            return isdir(path)

        with (
            patch("os.path.isdir", side_effect=slow_directory),
            patch("kora_mcp.tools.documents.parse._open_document") as opened,
        ):
            try:
                with self.assertLogs("kora_mcp") as logs:
                    response = await self.rpc("tools/call", {
                        "name": "parse_document", "arguments": {"document_ref": "report.docx"},
                    })
                self.assertTrue(entered.is_set())
                result = response.json()["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"])["code"], "TIMEOUT")
                self.assertIn("outcome=timeout failure=TIMEOUT", str(logs.output))
                status = await self.rpc("ping")
                self.assertEqual(status.json()["result"], {})
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                await asyncio.to_thread(finished.wait, 1)
            opened.assert_not_called()

    @running
    async def test_preflight_bounds_slow_checks_and_shares_one_check_per_handler(self):
        self.enable_lookup()
        self.local["other_document"] = self.local["parse_document"]
        names = ["parse_document", "calculator", "other_document", "web_fetch"]
        release = Event()
        calls = []

        def check(handler):
            calls.append(handler)
            if handler == "documents.parse":
                release.wait(3)
            return True

        with patch.object(dispatch, "_PREFLIGHT_SECONDS", 0.1), patch.object(local, "configured", check):
            try:
                checked = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(names))
                self.assertEqual(checked.status_code, 503)
                self.assertEqual(checked.json()["code"], "CHECK_UNAVAILABLE")
                listed = await self.rpc(headers={SELECT: ",".join(names)})
                self.assertEqual([t["name"] for t in listed.json()["result"]["tools"]], ["calculator", "web_fetch"])
                self.assertCountEqual(calls, ["documents.parse", "web.fetch"] * 2)
            finally:
                release.set()
            recovered = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(names))
            self.assertTrue(recovered.json()["all_valid"])
            self.assertEqual(calls.count("documents.parse"), 3)

    @running
    async def test_envelope_errors_do_not_reach_handlers(self):
        self.enable_lookup()
        for invalid in ({"name": "calculator", "arguments": None}, {"name": 5}, {},
                        {"name": "calculator", "arguments": []}):
            error = await self.rpc("tools/call", invalid)
            self.assertEqual(error.json()["error"]["code"], -32602)
        self.store.resolve.assert_not_awaited()
        self.store.resolve_ids.assert_not_awaited()
        tool = await self.rpc("tools/call", {"name": "calculator"})
        result = tool.json()["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["code"], "INVALID_ARGUMENT")

    @running
    async def test_catalog_size_limit(self):
        self.enable_lookup()
        self.app.state.max_response = 64
        response = await self.client.post(RESOLVE, headers=CLIENT, json=selected_ids(["calculator"]))
        self.assertEqual(response.status_code, 413)
        self.assertEqual((await self.rpc(headers={SELECT: "calculator"})).json()["error"]["code"], -32001)

    @running
    async def test_timeout_and_redacted_log(self):
        self.enable_lookup()
        self.local["calculator"]["timeout_ms"] = 30

        async def slow(route, arguments):
            await asyncio.sleep(5)

        with patch.object(adapters, "execute", side_effect=slow) as execute, self.assertLogs("kora_mcp") as logs:
            response = await self.rpc("tools/call", {
                "name": "calculator", "arguments": {"private": "sensitive"},
            })
            execute.assert_awaited_once()
        outcome = json.loads(response.json()["result"]["content"][0]["text"])
        self.assertEqual(outcome["code"], "TIMEOUT")
        self.assertNotIn("sensitive", str(logs.output) + response.text)

    @running
    async def test_upstream_preview_paging_and_name_conflicts(self):
        url = "/admin/v1/sources/shipping/discover?limit=1"
        self.store.get = AsyncMock(return_value=({"kind": "mcp", "secret_ref": "env:TEST_TOKEN"}, "source-etag"))
        self.store.configs_for_tools = AsyncMock(return_value={"ship_a": {"source_key": "other"}})
        body = {"group_name": "orders", "prefix": "ship_"}
        rows = [{"name": name, "inputSchema": {"type": "object"}} for name in ["a", "b"]]
        with patch.object(adapters, "discovery_session") as session:
            preview = AsyncMock(return_value=(rows, None))
            session.return_value.__aenter__.return_value = preview
            first = (await self.client.post(url, json=body, headers=ADMIN)).json()
            self.assertEqual(first["source_etag"], '"source-etag"')
            self.assertEqual(first["items"][0]["status"], "conflict")
            url += "&cursor=" + first["next_cursor"]
            other = await self.client.post(url, json=body | {"prefix": "other_"}, headers=ADMIN)
            self.assertEqual(other.status_code, 400)
            second = (await self.client.post(url, json=body, headers=ADMIN)).json()
            self.assertEqual(second["items"][0]["name"], "ship_b")
            self.assertFalse(second["items"][0]["config"]["enabled"])
            self.assertIsNone(second["next_cursor"])
            self.assertEqual(preview.await_count, 2)
