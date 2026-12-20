"""Check bytes on both sides of real SDK sessions. Never build samples via float."""

import json
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx

from kora_mcp import local
from kora_mcp.local import registry
from kora_mcp_server.app import create_app
from tests.support import legacy
from tests.support.gateway import ADMIN, RPC, mock_registry, offline_environment, running

_VALUES = '[1234567890.123456789,1234567890.1234567,1e-400,0.0,9007199254740993,"1e-400",0.29]'
_EXPECTED = json.loads(_VALUES, parse_float=Decimal)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        for i in range(0, len(self.payload), 11):
            yield self.payload[i:i + 11]


class WireNumbers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(**legacy.binding("provider", "TEST_URL"), MCP_ADMIN_TOKEN="deployer", MCP_SOURCE_REFS="TEST_URL",
                                              TEST_URL="https://example.invalid"))
        self.app = create_app("127.0.0.1", "agent")
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765"))
        self.source = {"kind": "mcp", "endpoint_ref": "env:TEST_URL", "secret_ref": "env:LEGACY_TOKEN"}
        self.route = {"side_effects": False, "kind": "mcp", "source_key": "provider", "source": self.source,
                      "target": {"remote_name": "upstream"}, "timeout_ms": 5000}
        mock_registry(self.app.state.store, {"sample": self.route})
        self.enterContext(patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport",
                                side_effect=lambda **_: httpx.MockTransport(self.dispatch)))
        self.enterContext(patch("kora_mcp.adapters.mcp.security.UpstreamTransport",
                                side_effect=lambda: httpx.MockTransport(self.dispatch)))
        self.received = []
        self.response = '{"original":' + _VALUES + '}'
        self.sse = False

    def dispatch(self, request):
        rpc = json.loads(request.content, parse_float=Decimal)
        if self.route["kind"] == "http":
            self.received.append((request, rpc))
            return httpx.Response(200, content=self.response, headers={"content-type": "application/json"})
        if rpc["method"] == "notifications/initialized":
            return httpx.Response(202)
        if rpc["method"] == "initialize":
            result = {"serverInfo": {"name": "demo", "version": "1"}, "capabilities": {"tools": {}},
                      "protocolVersion": rpc["params"]["protocolVersion"]}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})
        if rpc["method"] == "tools/list":
            data = self.response
        else:
            self.assertEqual(rpc["params"]["name"], "upstream")
            self.received.append((request, rpc["params"]["arguments"]))
            data = '{"content":[],"structuredContent":' + self.response + '}'
        payload = ('{"jsonrpc":"2.0","id":' + json.dumps(rpc["id"]) + ',"result":' + data + '}').encode()
        if self.sse:
            notice = (b'data: {"jsonrpc":"2.0","method":"notifications/message","params":'
                      b'{"level":"info","data":{"elapsed":1234567890.123456789}}}\r\n\r\n')
            payload = (b': keepalive\r\n\r\n' + notice + b'event: message\r\ndata: ' + payload + b'\r\n\r\n')
        mime = "text/event-stream" if self.sse else "application/json"
        return httpx.Response(200, headers={"content-type": mime}, stream=Chunks(payload))

    async def call(self):
        body = ('{"jsonrpc":"2.0","id":123,"method":"tools/call","params":{"name":"sample",'
                '"arguments":{"items":' + _VALUES + ',"n":1e-400}}}')
        response = await self.client.post("/mcp", content=body, headers={**RPC, "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(int(response.headers["content-length"]), len(response.content))
        result = json.loads(response.content, parse_float=Decimal)["result"]
        text = json.loads(result["content"][0]["text"], parse_float=Decimal)
        if not result["isError"]:
            self.assertEqual(result["structuredContent"], text)
        return text

    def use_http(self):
        self.route["source_key"] = "plain"
        self.source.pop("secret_ref", None)
        self.route["kind"] = self.source["kind"] = "http"
        self.route["target"] = {"method": "POST", "path": "/order/{n}", "path_params": {"n": "n"},
                                "body": {"items": "items"}, "query": {"amount": "n"}, "headers": {"X-Amount": "n"}}

    @running
    async def test_http_body_path_query_header_and_both_output_blocks(self):
        self.use_http()
        self.assertEqual(await self.call(), {"original": _EXPECTED})
        (request, body), = self.received
        self.assertEqual(body, {"items": _EXPECTED})
        for value in (request.url.path.split("/")[-1], request.url.params["amount"], request.headers["X-Amount"]):
            self.assertEqual(Decimal(value), Decimal("1e-400"))

    @running
    async def test_mcp_arguments_and_both_output_blocks_for_json_and_sse(self):
        for self.sse in (False, True):
            self.assertEqual(await self.call(), {"original": _EXPECTED})
            self.assertEqual(self.received[-1][1], {"items": _EXPECTED, "n": Decimal("1e-400")})
        self.assertEqual(len(self.received), 2)

    @running
    async def test_remote_schema_cannot_silently_round_in_discovery(self):
        self.app.state.store.get = AsyncMock(return_value=(self.source, "tag"))
        self.app.state.store.configs_for_tools = AsyncMock(return_value={})
        for self.sse in (False, True):
            for token in ("1234567890.123456789", "1e-400", "0.01"):
                self.response = ('{"tools":[{"name":"price","inputSchema":{"type":"object",'
                                 '"properties":{"n":{"type":"number","minimum":' + token + '}}}},'
                                 '{"name":"ok","inputSchema":{"type":"object"},"_meta":{"elapsed":1e-400}}]}')
                res = await self.client.post("/admin/v1/sources/provider/discover", headers=ADMIN,
                                             json={"group_name": "orders"})
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["items"][-1]["name"], "ok")
                if token != "1e-400":
                    self.assertFalse(res.json()["issues"])
                    page = json.loads(res.content, parse_float=Decimal)
                    field = page["items"][0]["config"]["input_schema"]["properties"]["n"]
                    self.assertIsInstance(field["minimum"], Decimal)
                    self.assertEqual(field["minimum"], Decimal(token))
                else:
                    self.assertEqual(len(res.json()["items"]), 1)
                    self.assertEqual(res.json()["issues"][0]["code"], "INVALID_CONFIG")
                    self.assertIn("精度", res.json()["issues"][0]["message"])

    @running
    async def test_http_and_mcp_accept_exact_string_contract_without_coercing_numbers(self):
        self.route["output_schema"] = {"type": "object", "required": ["amount"],
                                       "properties": {"amount": {"type": "string"}}}
        for kind in ("mcp", "http"):
            if kind == "http":
                self.use_http()
            self.response = '{"amount":"123456789.12345678900","quantity":2}'
            self.assertEqual(await self.call(), {"amount": "123456789.12345678900", "quantity": 2})
            self.response = '{"amount":123456789.12345678900,"quantity":2}'
            self.assertEqual((await self.call())["code"], "OUTPUT_INVALID")

    @running
    async def test_decimal_schema_validation_is_exact_at_both_sides_of_the_boundary(self):
        self.use_http()
        self.route["output_schema"] = {"type": "object", "properties": {"amount": {
            "type": "number", "multipleOf": Decimal("0.01"), "minimum": 0, "maximum": Decimal("0.29")}}}
        for amount in ("0.29", "0", "0.01", "0.291", "0.289", "0.2900000000000000000000000001", "1e-400"):
            self.response = '{"amount":' + amount + '}'
            result = await self.call()
            if amount in ("0.29", "0", "0.01"):
                self.assertEqual(result, {"amount": Decimal(amount)})
            else:
                self.assertEqual(result["code"], "OUTPUT_INVALID")

    @running
    async def test_final_size_includes_exact_structured_content_and_escaped_text(self):
        self.use_http()
        self.response = '{"n":1e-400,"label":' + json.dumps('x"y' * 100) + '}'
        self.app.state.max_response = 850
        self.assertEqual((await self.call())["code"], "OUTPUT_INVALID")
        self.app.state.max_response = 2000
        self.assertEqual(await self.call(), {"n": Decimal("1e-400"), "label": 'x"y' * 100})

    @running
    async def test_decimal_plugin_receives_all_numbers_exactly(self):
        self.enterContext(patch.dict(registry._handlers))

        @local.tool(handler="numbers.sample", name="sample", group="test", description="精度测试",
                    side_effects=False)
        def sample(amounts: list[Decimal]) -> str:
            self.received.append(amounts)
            return local.json_result({"value": amounts[0]})

        route = local.discover()["tools"]["sample"]
        mock_registry(self.app.state.store, {"sample": route})
        tokens = ("0.25", "0.1", "1e-400", "1234567890.123456789", "9007199254740993")
        for token in tokens:
            body = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"sample",'
                    '"arguments":{"amounts":[' + token + ']}}}')
            res = await self.client.post("/mcp", content=body, headers={**RPC, "Content-Type": "application/json"})
            result = json.loads(res.content)["result"]
            self.assertFalse(result["isError"], result)
            expected = {"value": str(Decimal(token))}
            self.assertEqual(result["structuredContent"], expected)
            self.assertEqual(json.loads(result["content"][0]["text"]), expected)
        self.assertEqual(self.received, [[Decimal(token)] for token in tokens])
        self.assertTrue(all(type(value) is Decimal for value, in self.received))

    @running
    async def test_invalid_numeric_input_is_never_dispatched(self):
        for token in ("Infinity", "-Infinity", "NaN"):
            body = ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"sample",'
                    '"arguments":{"amount":' + token + '}}}')
            res = await self.client.post("/mcp", content=body, headers={**RPC, "Content-Type": "application/json"})
            self.assertEqual(res.status_code, 400)
        self.assertEqual(self.received, [])
