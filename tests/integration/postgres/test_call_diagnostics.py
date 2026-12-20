"""Failure evidence survives the SDK and public redaction, in the operator scope only."""

import asyncio

import httpx

from kora_mcp.core import numbers
from tests.support.gateway import running
from tests.support.upstreams import SECRET, TOOLS, UpstreamCase, remote

HISTORY = "/admin/v1/tool-failures"


def tool_error(text, **fields):
    return {"content": [{"type": "text", "text": text}], "isError": True, **fields}


class CallDiagnostics(UpstreamCase):
    async def setup_tool(self):
        server = await self.create(timeout_ms=30000)
        await self.activate(server)
        self.tool = await self.active_tool(server)
        self.requests.clear()
        return server

    async def history(self):
        return (await self.api("GET", HISTORY))["items"]

    @running
    async def test_calls_preserve_error_phase_not_credentials_or_public_detail(self):
        await self.setup_tool()
        self.assertEqual(await self.history(), [])
        for status, cause in ((403, "FORBIDDEN"), (429, "RATE_LIMITED"), (503, "UPSTREAM_5XX")):
            self.responses["tools/call"] = httpx.Response(status, text=SECRET)
            with self.assertLogs("kora_mcp", "INFO") as output:
                result = await self.call(self.tool, symbol="userinput")
            error = numbers.loads(result["result"]["content"][0]["text"])
            self.assertEqual(error["code"], "UPSTREAM_ERROR")
            self.assertNotIn(cause, str(result))
            row = (await self.history())[0]
            self.assertEqual(row["request_id"], error["request_id"])
            self.assertEqual(row["tool"], self.tool["name"])
            self.assertEqual((row["stage"], row["cause"]), ("call", cause))
            self.assertTrue(row["dispatched"])
            self.assertEqual((row["status"], row["upstream_http"], row["timeout_ms"]), (200, status, 30000))
            self.assertIsNone(row["summary"])
            log = "\n".join(output.output)
            for key in ("request_id", "time", "failure", "status", "stage", "cause", "upstream_http", "timeout_ms"):
                self.assertIn(f"{key}={row[key]}", log)
            for sensitive in ("userinput", SECRET, ".example.test"):
                self.assertNotIn(sensitive, log + str(row) + str(result))
        self.responses.clear()
        await self.call(self.tool)
        self.assertEqual(len(await self.history()), 3)
        self.assertEqual(sum(msg["method"] == "tools/call" for _, msg in self.requests), 4)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="http://127.0.0.1:8765") as anonymous:
            res = await anonymous.get(HISTORY)
            self.assertEqual(res.status_code, 404)
            self.assertNotIn(self.tool["name"], res.text)

    @running
    async def test_initialize_rejected_before_dispatch(self):
        await self.setup_tool()
        self.responses["initialize"] = httpx.Response(401, text="private")
        await self.call(self.tool)
        row, = await self.history()
        self.assertEqual((row["stage"], row["cause"], row["upstream_http"]), ("initialize", "AUTH_FAILED", 401))
        self.assertFalse(row["dispatched"])
        self.assertEqual([msg["method"] for _, msg in self.requests], ["initialize"])

    @running
    async def test_output_checks_and_credential_echo_keep_distinct_private_reasons(self):
        self.pages[None] = {"tools": [remote(outputSchema={"type": "object", "required": ["value"],
                                                          "properties": {"value": {"type": "string"}}})]}
        server = await self.setup_tool()
        for value, reason in (({"other": "value"}, "OUTPUT_SCHEMA_MISMATCH"),
                              ({"value": server["name"]}, "PROVIDER_IN_OUTPUT")):
            self.result = {"content": [{"type": "text", "text": numbers.dumps(value)}]}
            result = await self.call(self.tool)
            error = numbers.loads(result["result"]["content"][0]["text"])
            self.assertEqual(error["code"], "OUTPUT_INVALID")
            self.assertNotIn(reason, str(result))
            row = (await self.history())[0]
            self.assertEqual((row["stage"], row["cause"]), ("output", reason))
        self.result = tool_error("Permission denied")
        self.result["content"].append({"type": "text", "text": SECRET})
        await self.call(self.tool)
        row = (await self.history())[0]
        self.assertEqual(row["cause"], "SECRET_ECHO")
        self.assertIsNone(row["summary"])

    @running
    async def test_history_is_bounded_and_smaller_replies_keep_the_newest_calls(self):
        with self.assertLogs("kora_mcp", "WARNING"):
            for n in range(201):
                await self.call({"name": self.prefix + str(n)})
        rows = await self.history()
        self.assertEqual(len(rows), 200)
        self.assertEqual((rows[0]["tool"], rows[-1]["tool"]), (self.prefix + "200", self.prefix + "1"))
        self.assertEqual((rows[0]["stage"], rows[0]["cause"]), ("resolve", "TOOL_UNAVAILABLE"))
        self.app.state.max_response = 1024
        newest = await self.history()
        self.assertTrue(0 < len(newest) < 200)
        self.assertEqual(newest, rows[:len(newest)])

    @running
    async def test_peer_reported_error_and_console_only_summary(self):
        await self.setup_tool()
        sentence = "Market data permission denied"
        self.result = tool_error(numbers.dumps({"code": -305, "message": sentence}))
        with self.assertLogs("kora_mcp", "INFO") as output:
            result = await self.call(self.tool)
        self.assertNotIn(sentence, str(result) + str(output.output))
        self.assertNotIn("FORBIDDEN", str(result))
        row, = await self.history()
        self.assertEqual((row["stage"], row["cause"], row["upstream_http"]), ("call", "FORBIDDEN", 200))
        self.assertEqual((row["upstream_code"], row["summary"]), (-305, sentence))
        url = TOOLS + "/" + self.tool["tool_id"]
        detail = await self.client.get(url)
        headers = {"If-Match": detail.headers["etag"], "If-Source-Match": detail.json()["source_etag"]}
        test = await self.api("POST", url + "/test", {"arguments": {}}, headers)
        self.assertTrue(test["result"]["isError"])
        self.assertNotIn(sentence, str(test["result"]))
        self.assertEqual(test["diagnostic"]["summary"], sentence)
        newest, older = await self.history()
        self.assertEqual(newest["request_id"], test["request_id"])
        self.assertEqual(newest["method"], "tools/test")
        self.assertEqual(older, row)

    @running
    async def test_unsafe_error_text_and_arguments_are_never_retained(self):
        await self.setup_tool()
        for unsafe in (SECRET, "Invalid argument UserInput", "token 4567", "https://user.example.test/a",
                       "Account unavailable", "bad\nmultiline", "x" * 170, "<img src=x>", "10.20.0.1",
                       "Connection failed 10.20.0.1", "Invalid key for ::1", "Unknown business data"):
            self.result = tool_error(unsafe)
            await self.call(self.tool, params={"user": ["userinput"]})
            row = (await self.history())[0]
            self.assertIsNone(row["summary"], unsafe)
            self.assertNotIn(unsafe, str(row))

    @running
    async def test_concurrent_rpc_and_tool_errors_are_correlated(self):
        await self.setup_tool()
        respond = self.peer
        started = asyncio.Event()

        async def peer(request):
            rpc = numbers.loads(request.content)
            if rpc["method"] != "tools/call":
                return await respond(request)
            if rpc["params"]["arguments"]["nth"] == 1:
                await asyncio.wait_for(started.wait(), 1)
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"],
                                                "error": {"code": -32602, "message": "Invalid arguments"}})
            started.set()
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": tool_error(
                "", structuredContent={"error": {"message": "请求过于频繁", "code": "203"}})})

        self.peer = peer
        calls = await asyncio.gather(self.call(self.tool, nth=1), self.call(self.tool, nth=2))
        rows = {row["request_id"]: row for row in await self.history()}
        first, second = [rows[numbers.loads(reply["result"]["content"][0]["text"])["request_id"]] for reply in calls]
        self.assertEqual((first["cause"], first["rpc_code"]), ("INVALID_ARGUMENT", -32602))
        self.assertEqual(second["cause"], "RATE_LIMITED")
        self.assertEqual(second["upstream_code"], 203)
        self.assertIsNone(second["rpc_code"])
        self.assertIsNone(first["upstream_code"])
        self.assertNotEqual(first["request_id"], second["request_id"])
