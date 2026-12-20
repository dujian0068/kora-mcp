"""Exercise real SDK protocol framing, replacing only outgoing HTTP traffic."""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

import anyio
import httpx

from kora_mcp import adapters
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError, ToolError
from tests.support import legacy


class UpstreamExampleTests(unittest.IsolatedAsyncioTestCase):
    async def test_shipping_demo_returns_one_json_text_block(self):
        from examples.upstream import server

        lookup, = await server.list_tools()
        self.assertEqual(lookup.name, "lookup")
        self.assertIsNone(lookup.outputSchema)
        content, = await server.call_tool("lookup", {"order_id": "A100"})
        self.assertEqual(json.loads(content.text), {"order_id": "A100", "delivery": "in_transit"})


class RemoteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        binding = {"kind": "http", "endpoint_ref": "env:TEST_URL", "secret_ref": "env:TEST_TOKEN"}
        self.enterContext(patch.dict(os.environ, {
            "MCP_SOURCE_REFS": "", "MCP_UPSTREAM_TARGETS": legacy.ALLOWED,
            "MCP_SOURCE_BINDINGS": json.dumps({"api": binding, "tools": {**binding, "kind": "mcp"}}),
            "MCP_MAX_RESPONSE_BYTES": "1048576", "MCP_MAX_OUTBOUND_BYTES": "1048576",
            "TEST_URL": "https://service.invalid/api", "TEST_TOKEN": "upstream-token",
        }))
        self.source = {**binding, "options": {}}
        self.http = {"kind": "http", "source_key": "api", "source": self.source,
                     "target": {"method": "GET", "path": "/orders/{id}", "path_params": {"id": "order_id"},
                                "query": {"lang": "language"}, "response_fields": ["status"]}}
        self.mcp = {"kind": "mcp", "source_key": "tools", "source": {**self.source, "kind": "mcp"},
                    "target": {"remote_name": "lookup"}}
        self.requests = []
        self.response = lambda req: httpx.Response(200, json={"status": "ok", "private": True})

        def dispatch(req):
            self.requests.append(req)
            return self.response(req)

        self.enterContext(patch("kora_mcp.adapters.mcp.security.UpstreamTransport",
                                side_effect=lambda: httpx.MockTransport(dispatch)))
        self.enterContext(patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport",
                                side_effect=lambda **kwargs: httpx.MockTransport(dispatch)))

    def test_availability_does_not_contact_source(self):
        self.assertTrue(adapters.available(self.http))
        self.assertTrue(adapters.available(self.mcp))
        for refs in ("", "TEST_URL", "TEST_TOKEN", "TEST_URL,TEST_TOKEN"):
            with patch.dict(os.environ, MCP_SOURCE_BINDINGS="", MCP_SOURCE_REFS=refs):
                self.assertFalse(adapters.available(self.http))
        with patch.dict(os.environ, MCP_SOURCE_REFS="TEST_URL,MCP_TOKEN", MCP_TOKEN="private"):
            self.source["secret_ref"] = "env:MCP_TOKEN"
            self.assertFalse(adapters.available(self.http))
        self.source["secret_ref"] = None
        self.assertFalse(adapters.available(self.http))
        self.enterContext(patch.dict(os.environ, MCP_SOURCE_BINDINGS="", MCP_SOURCE_REFS="TEST_URL"))
        self.assertTrue(adapters.available(self.http))
        for endpoint in ("ftp://host", "https://user:pass@host", "http://", "http://host/#ignored",
                         "http://host:65536"):
            with patch.dict(os.environ, TEST_URL=endpoint):
                self.assertFalse(adapters.available(self.http))
        self.source["options"] = {"binding_mode": "client"}
        self.assertFalse(adapters.available(self.http))
        self.assertEqual(self.requests, [])

    def test_reject_unsafe_routes(self):
        for path in ("//bad.invalid", "/../x", "/%2e%2e", "/a?query", "/{missing}", "/\\bad"):
            with self.assertRaises(ValueError):
                adapters.validate_target("http", {"method": "GET", "path": path})
        with self.assertRaises(ValueError):
            adapters.validate_target("http", {"method": "GET", "path": "/", "headers": {}})
        with self.assertRaises(ValueError):
            adapters.validate_target("mcp", {"remote_name": "x", "url": "https://bad.invalid"})

    async def test_http_passthrough_preserves_text_but_projection_selects_only_public_fields(self):
        raw = ' \n{ "status": 9007199254740993.00000000000000000100, "other": 1e-400 }\n'
        self.response = lambda req: httpx.Response(200, content=raw)
        args = {"order_id": "A"}
        self.assertEqual(await adapters.execute(self.http, args), '{"status":9007199254740993.00000000000000000100}')
        del self.http["target"]["response_fields"]
        self.assertEqual(await adapters.execute(self.http, args), raw)

    async def test_unprojected_response_checks_escaped_secrets_in_keys_and_values(self):
        del self.http["target"]["response_fields"]
        for raw in (r'{"upstream\u002dtoken":"ok"}', r'{"data":[{"note":"upstream\u002dtoken"}]}'):
            self.response = lambda req: httpx.Response(200, content=raw)
            with self.subTest(raw=raw), self.assertRaises(ToolError) as caught:
                await adapters.execute(self.http, {"order_id": "A"})
            self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            self.assertNotIn("upstream-token", caught.exception.message)

    async def test_http_mapping(self):
        args = {"order_id": "A/1 ?#", "language": "zh&x=1", "Authorization": "caller-token"}
        result = numbers.loads(await adapters.execute(self.http, args))
        self.assertEqual(result, {"status": "ok"})
        (request,) = self.requests
        self.assertEqual(request.url.raw_path, b"/api/orders/A%2F1%20%3F%23?lang=zh%26x%3D1")
        self.assertEqual(request.headers["authorization"], "Bearer upstream-token")
        self.assertEqual(request.content, b"")
        self.http["target"].update(method="POST", body={"order": "order_id"})
        await adapters.execute(self.http, args)
        self.assertEqual(json.loads(self.requests[-1].content), {"order": args["order_id"]})

    async def test_missing_or_invalid_path_never_sent(self):
        for args in ({}, {"order_id": "../admin"}, {"order_id": "%2E."}, {"order_id": []}):
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(self.http, args)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.requests, [])

    async def test_http_failure_does_not_leak_or_retry(self):
        for status in (307, 500):
            self.response = lambda req: httpx.Response(status, headers={"Location": "/changed"}, text="SECRET")
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(self.http, {"order_id": "id"})
            self.assertEqual(caught.exception.code, "UPSTREAM_ERROR")
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertNotIn("service.invalid", str(caught.exception))
        self.assertEqual(len(self.requests), 2)

    async def test_bearer_echo_and_compressed_responses_rejected(self):
        for response in (httpx.Response(200, json={"status": "Bearer upstream-token"}),
                         httpx.Response(200, json={"status": "upstream-token"}),
                         httpx.Response(200, headers={"content-encoding": "gzip"})):
            self.response = lambda req: response
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(self.http, {"order_id": "id"})
            self.assertNotIn("upstream-token", caught.exception.message)

    async def test_credentials_embedded_in_http_values_and_keys_never_reach_clients(self):
        for status in ("trace / upstream-token / done", [{"ref": "id=upstream-token"}],
                       {"id-upstream-token": True}):
            self.response = lambda req: httpx.Response(200, json={"status": status})
            with self.subTest(status_type=type(status)), self.assertRaises(ToolError) as caught:
                await adapters.execute(self.http, {"order_id": "id"})
            self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            self.assertNotIn("upstream-token", str(caught.exception))
        # Projection is performed before the result is checked and returned.
        self.response = lambda req: httpx.Response(200, json={"status": "ok", "private": "id=upstream-token"})
        self.assertEqual(numbers.loads(await adapters.execute(self.http, {"order_id": "id"})), {"status": "ok"})

    async def test_enforce_stream_limit_before_filtering(self):
        class Chunks(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"status":"ok","ignored":"'
                yield b"x" * 50
                yield b'"}'

        self.response = lambda req: httpx.Response(200, stream=Chunks())
        with patch.dict(os.environ, MCP_MAX_RESPONSE_BYTES="50"), self.assertRaises(ToolError) as caught:
            await adapters.execute(self.http, {"order_id": "A"})
        self.assertEqual(caught.exception.code, "OUTPUT_INVALID")

    def _mock_mcp(self, result):
        def reply(req):
            message = json.loads(req.content)
            if message["method"] == "notifications/initialized":
                return httpx.Response(202)
            if message["method"] == "initialize":
                payload = {"serverInfo": {"name": "mock", "version": "1"}, "capabilities": {"tools": {}},
                           "protocolVersion": message["params"]["protocolVersion"]}
            else:
                payload = result
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": payload})

        self.response = reply

    async def test_mcp_single_call_uses_remote_name_and_preserves_arguments(self):
        self._mock_mcp({"content": [], "structuredContent": {"state": "sent"}})
        args = {"id": "123", "nested": [False, 0, None], "optional": None}
        with anyio.fail_after(3):
            self.assertEqual(numbers.loads(await adapters.execute(self.mcp, args)), {"state": "sent"})
        messages = [json.loads(req.content) for req in self.requests]
        self.assertEqual([m["method"] for m in messages],
                         ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(messages[-1]["params"], {"name": "lookup", "arguments": args})
        self.assertTrue(all(req.headers["authorization"] == "Bearer upstream-token" for req in self.requests))

    async def test_mcp_json_text_is_not_wrapped_or_reformatted(self):
        raw = ' { "state": "\\u4e2d", "count": 9007199254740993 }\n'
        content = [{"type": "text", "text": raw}]
        for extra in ({}, {"structuredContent": json.loads(raw)}):
            self._mock_mcp({"content": content, **extra})
            self.assertEqual(await adapters.execute(self.mcp, {}), raw)
        self._mock_mcp({"content": content, "structuredContent": {"state": "different"}})
        self.assertEqual(await adapters.execute(self.mcp, {}), '{"state":"different"}')
        self._mock_mcp({"content": [{"type": "text", "text": "shipped"}]})
        self.assertEqual(await adapters.execute(self.mcp, {}), '{"text":"shipped"}')

    async def test_mcp_error_sanitized(self):
        self._mock_mcp({"isError": True, "content": [{"type": "text", "text": "SECRET"}]})
        with anyio.fail_after(3), self.assertRaises(ToolError) as caught:
            await adapters.execute(self.mcp, {})
        self.assertEqual(caught.exception.code, "UPSTREAM_ERROR")
        self.assertNotIn("SECRET", str(caught.exception))

    async def test_mcp_echo_in_structured_content_or_text_is_rejected(self):
        for payload in ({"structuredContent": {"items": [{"key-upstream-token": 1}]}, "content": []},
                        {"content": [{"type": "text", "text": "details upstream-token hidden"}]}):
            self._mock_mcp(payload)
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(self.mcp, {})
            self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            self.assertNotIn("upstream-token", str(caught.exception))

    async def test_discovery_rejects_credential_in_description_or_schema(self):
        source = dict(self.mcp["source"], source_key="tools")
        definition = {"name": "lookup", "description": "Lookup", "inputSchema": {"type": "object"}}
        for changes in ({"description": "notes: upstream-token attached"},
                        {"inputSchema": {"type": "object", "properties": {"a-upstream-token": {}}}},
                        {"outputSchema": {"type": "object", "examples": [{"note": "id=upstream-token"}]}}):
            self._mock_mcp({"tools": [definition | changes]})
            with self.assertRaises(ToolError) as caught:
                await adapters.discover_remote(source)
            self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            self.assertNotIn("upstream-token", str(caught.exception))

    async def test_stateful_mcp_sse_text(self):
        self._mock_mcp({"content": [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]})
        as_json = self.response

        def as_sse(req):
            if req.method == "DELETE":
                return httpx.Response(204)
            response = as_json(req)
            if response.status_code == 202:
                return response
            return httpx.Response(200, headers={"Content-Type": "text/event-stream", "mcp-session-id": "sid"},
                                  content=b"event: message\ndata: " + response.content + b"\n\n")

        self.response = as_sse
        with anyio.fail_after(3):
            result = numbers.loads(await adapters.execute(self.mcp, {}))
        self.assertEqual(result, {"text": "first\nsecond"})
        self.assertEqual([req.method for req in self.requests], ["POST", "POST", "POST", "DELETE"])
        self.assertTrue(all(req.headers.get("mcp-session-id") == "sid" for req in self.requests[1:]))

    async def test_cancelled_mcp_call_does_not_wait_for_delete(self):
        self._mock_mcp({"content": []})
        reply = self.response

        async def delayed(req):
            if req.method == "DELETE":
                await asyncio.sleep(0.25)
                return httpx.Response(204)
            method = json.loads(req.content)["method"]
            if method == "tools/call":
                await asyncio.sleep(0.25)
            response = reply(req)
            if method == "initialize":
                response.headers["mcp-session-id"] = "sid"
            return response

        self.response = delayed
        with patch("mcp.client.streamable_http.logger.warning"), self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.05):
                await adapters.execute(self.mcp, {})
        self.assertNotIn("DELETE", [req.method for req in self.requests])

    async def test_mcp_rejects_same_origin_redirect(self):
        self.response = lambda req: httpx.Response(307, headers={"Location": "/redirected"})
        with anyio.fail_after(3), self.assertRaises(ToolError) as caught:
            await adapters.execute(self.mcp, {})
        self.assertEqual(caught.exception.code, "UPSTREAM_ERROR")
        self.assertEqual(len(self.requests), 1)

    async def test_mcp_discovery_one_page(self):
        definition = {"name": "lookup", "description": "Lookup", "inputSchema": {"type": "object"}}
        self._mock_mcp({"tools": [{**definition, "_meta": {"internal": True}}], "nextCursor": "next"})
        source = {**self.mcp["source"], "source_key": "tools"}
        with anyio.fail_after(3):
            items, cursor = await adapters.discover_remote(source, "first")
        self.assertEqual((items, cursor), ([definition], "next"))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(json.loads(self.requests[-1].content)["params"], {"cursor": "first"})
        with self.assertRaises(ToolError) as caught:
            await adapters.discover_remote(source, "next")
        self.assertEqual(caught.exception.code, "INVALID_CURSOR")

    async def test_multi_page_discovery_reuses_session_and_preserves_admin_error(self):
        self._mock_mcp({"tools": [], "nextCursor": "second"})
        source = {**self.mcp["source"], "source_key": "tools"}
        failure = GatewayError(412, "STALE", "请重新预览")
        with anyio.fail_after(3), self.assertRaises(GatewayError) as caught:
            async with adapters.discovery_session(source) as fetch:
                self.assertEqual(await fetch(), ([], "second"))
                self._mock_mcp({"tools": []})
                self.assertEqual(await fetch("second"), ([], None))
                raise failure
        self.assertIs(caught.exception, failure)
        messages = [json.loads(req.content) for req in self.requests]
        self.assertEqual([m["method"] for m in messages],
                         ["initialize", "notifications/initialized", "tools/list", "tools/list"])
        self.assertEqual(messages[-1]["params"], {"cursor": "second"})
