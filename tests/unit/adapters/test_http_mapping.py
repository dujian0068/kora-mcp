"""Outbound HTTP request mapping and size limits."""

import os
import unittest
from unittest.mock import patch

import httpx

from kora_mcp import adapters
from kora_mcp.core.errors import ToolError


class MappedRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MCP_SOURCE_REFS="DEMO_URL", MCP_SOURCE_BINDINGS="",
                                     DEMO_URL="https://demo.invalid", MCP_MAX_OUTBOUND_BYTES="80"))
        self.route = {"kind": "http", "source_key": "demo", "source": {
            "kind": "http", "endpoint_ref": "env:DEMO_URL",
        }}
        self.requests = []

        def dispatch(request):
            self.requests.append(request)
            return httpx.Response(200, json={"message": "okay"})

        self.enterContext(patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport",
                                side_effect=lambda **kwargs: httpx.MockTransport(dispatch)))

    async def test_repeated_mappings_and_url_escaping_checked_before_dispatch(self):
        for mapping in ({"path": "/{x}/{x}", "path_params": {"x": "input"}},
                        {"query": {"a": "input", "b": "input"}},
                        {"body": {"a": "input", "b": "input"}}):
            target = {"method": "POST", "path": "/", **mapping}
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(self.route | {"target": target}, {"input": "字" * 9})
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.requests, [])

    async def test_combined_url_and_json_exact_boundary(self):
        target = {"method": "POST", "path": "/a", "query": {"q": "input"}, "body": {"q": "input"}}
        route = self.route | {"target": target}
        args = {"input": "中文"}
        await adapters.execute(route, args)
        request = self.requests[0]
        total = len(str(request.url).encode()) + len(request.content)
        with patch.dict(os.environ, MCP_MAX_OUTBOUND_BYTES=str(total)):
            await adapters.execute(route, args)
        with patch.dict(os.environ, MCP_MAX_OUTBOUND_BYTES=str(total - 1)), self.assertRaises(ToolError):
            await adapters.execute(route, args)
        self.assertEqual(len(self.requests), 2)

    async def test_http_output_contract_applied_after_projection(self):
        route = self.route | {"target": {"method": "GET", "path": "/", "response_fields": ["status"]},
                              "output_schema": {"type": "object", "required": ["status"]}}
        with self.assertRaises(ToolError) as caught:
            await adapters.execute(route, {})
        self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
        self.assertEqual(len(self.requests), 1)

    def test_empty_response_statuses_reject_invalid_or_ambiguous_codes(self):
        for statuses in (None, [199], [300], [201, 201], [True], ["201"], [201.0], "201", "2xx"):
            with self.subTest(statuses=statuses), self.assertRaises(ValueError):
                adapters.validate_target("http", {"method": "POST", "path": "/",
                                                   "empty_response_statuses": statuses})

    async def test_empty_body_requires_success_and_a_matching_status(self):
        base = {"method": "POST", "path": "/"}
        replies = iter([httpx.Response(204), httpx.Response(201), httpx.Response(204),
                        httpx.Response(205), httpx.Response(201, content=b" "), httpx.Response(500)])

        def dispatch(request):
            self.requests.append(request)
            return next(replies)

        async def invoke(**extra):
            return await adapters.execute(self.route | {"target": base | extra}, {})

        with patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport",
                   side_effect=lambda **kwargs: httpx.MockTransport(dispatch)):
            self.assertEqual(await invoke(), "{}")
            for changes in ({}, {"empty_response_statuses": []}):
                with self.assertRaises(ToolError) as caught:
                    await invoke(**changes)
                self.assertEqual(caught.exception.code, "OUTPUT_INVALID")
            self.assertEqual(await invoke(empty_response_statuses="2XX"), "{}")
            for code in ("OUTPUT_INVALID", "UPSTREAM_ERROR"):
                with self.assertRaises(ToolError) as caught:
                    await invoke(empty_response_statuses="2XX")
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(len(self.requests), 6)

    async def test_required_fields_use_body_keys_and_legacy_empty_body_still_sent(self):
        base = {"method": "POST", "path": "/", "body": {"sku": "id", "quantity": "count"}}
        for extra in ({}, {"body_required": True}):
            await adapters.execute(self.route | {"target": base | extra}, {})
            self.assertEqual(self.requests[-1].content, b"{}")
            self.assertEqual(self.requests[-1].headers["content-type"], "application/json")
        for required in (True, False):
            target = base | {"body_required": required, "required_body_fields": ["sku"]}
            route = self.route | {"target": target}
            with self.assertRaises(ToolError) as failed:
                await adapters.execute(route, {"count": 0})
            self.assertEqual(failed.exception.code, "INVALID_ARGUMENT")
            if required:
                with self.assertRaises(ToolError):
                    await adapters.execute(route, {})
            await adapters.execute(route, {"id": "A100"})
            self.assertEqual(self.requests[-1].content, b'{"sku":"A100"}')
        self.assertEqual(len(self.requests), 4)

    def test_malformed_body_contracts_rejected_at_registration(self):
        for extra in ({"body_required": False}, {"body": {"sku": "id"}, "body_required": "false"},
                      {"body": {"sku": "id"}, "required_body_fields": ["id"]},
                      {"body": {"sku": "id"}, "required_body_fields": ["sku", "sku"]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                adapters.validate_target("http", {"method": "POST", "path": "/", **extra})

    def test_mapping_rejects_transport_and_credential_headers(self):
        for header in ("Accept", "Authorization", "Host", "Cookie", "Content-Length", "X-Api-Key",
                       "x-AUTH-token", "X-Forwarded-For", "X-HTTP-Method-Override",
                       "X-Original-URL", "X-MCP-Tool-Names", "X_Ignored"):
            with self.subTest(header=header), self.assertRaises(ValueError):
                adapters.validate_target("http", {"method": "GET", "path": "/", "headers": {header: "a"}})
        with self.assertRaises(ValueError):
            adapters.validate_target("http", {"method": "GET", "path": "/",
                                              "headers": {"X-Locale": "a", "x-locale": "b"}})

    async def test_explicit_header_mapping_and_request_byte_budget(self):
        headers = {"X-Flag": "active", "Accept-Language": "lang", "X-Number": "num", "X-Other": "other"}
        route = self.route | {"target": {"method": "GET", "path": "/", "headers": headers}}
        args = {"active": False, "lang": "zh-CN", "num": 20, "Authorization": "ignored"}
        await adapters.execute(route, args)
        request, = self.requests
        self.assertEqual(request.headers["x-flag"], "false")
        self.assertEqual(request.headers["accept-language"], "zh-CN")
        self.assertEqual(request.headers["x-number"], "20")
        self.assertNotIn("x-other", request.headers)
        self.assertNotIn("authorization", request.headers)
        size = len(str(request.url)) + sum(len(k) + len(request.headers[k]) + 4 for k in headers if k in request.headers)
        with patch.dict(os.environ, MCP_MAX_OUTBOUND_BYTES=str(size)):
            await adapters.execute(route, args)
        with patch.dict(os.environ, MCP_MAX_OUTBOUND_BYTES=str(size - 1)), self.assertRaises(ToolError):
            await adapters.execute(route, args)
        self.assertEqual(len(self.requests), 2)

    async def test_malformed_header_values_never_reach_the_network(self):
        route = self.route | {"target": {"method": "GET", "path": "/", "headers": {"X-Locale": "lang"}}}
        for value in (None, [], {}, "", " xx", "xx ", "xx\r\ny", "a\tb", "中文", "x" * 4097):
            with self.assertRaises(ToolError) as failed:
                await adapters.execute(route, {"lang": value})
            self.assertEqual(failed.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.requests, [])
