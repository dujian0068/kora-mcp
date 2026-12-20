"""Exact decimal transport and local calculations under a short decimal context."""

import unittest
from decimal import Decimal, localcontext
from unittest.mock import patch

import httpx

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from tests.support import legacy
from tests.support.gateway import offline_environment

PAYLOAD = numbers.loads('{"price":9007199254740993.000000000000000001,"other":1e-400,"code":"1e-400"}')


class NumericPaths(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(
            offline_environment(**legacy.binding("review", "CHECK_URL"), MCP_SOURCE_REFS="CHECK_URL", CHECK_URL="https://sample.invalid")
        )
        self.tools = local.discover()["tools"]
        self.sent = []
        self.enterContext(patch("kora_mcp.adapters.mcp.security.UpstreamTransport",
                                side_effect=lambda: httpx.MockTransport(self.handle)))

    async def test_time_and_submicrosecond(self):
        tool = self.tools["convert_timezone"]
        args = {"from_timezone": "UTC", "to_timezone": "Asia/Shanghai"}
        ok = numbers.loads(await adapters.execute(tool, dict(args, datetime="2026-12-31T16:30:00.123456000Z")))
        self.assertEqual(ok["datetime"], "2027-01-01T00:30:00.123456+08:00")
        with self.assertRaises(ToolError) as rejected:
            await adapters.execute(tool, dict(args, datetime="2026-12-31T16:30:00.123456001Z"))
        self.assertEqual(rejected.exception.code, "INVALID_ARGUMENT")

    async def test_exact_calculator_with_large_offset(self):
        with localcontext() as ctx:
            ctx.prec = 5
            result = numbers.loads(await adapters.execute(
                self.tools["calculator"],
                {
                    "expression": "(9007199254740993.000000000000000001 - 9007199254740993) * 1.5",
                    "precision": 18,
                },
            ))
            self.assertEqual(result["value"], "0.000000000000000002")

    def route(self, kind, target):
        return {
            "kind": kind,
            "source_key": "review" if kind == "mcp" else "plain",
            "target": target,
            "input_schema": {"type": "object"},
            "source": {"kind": kind, "endpoint_ref": "env:CHECK_URL",
                       "secret_ref": "env:LEGACY_TOKEN" if kind == "mcp" else None},
        }

    def handle(self, request):
        obj = numbers.loads(request.content)
        if obj.get("method") == "initialize":
            result = {
                "protocolVersion": obj["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sample", "version": "1"},
            }
        elif obj.get("method") == "notifications/initialized":
            return httpx.Response(202)
        elif obj.get("method") == "tools/call":
            self.sent.append(obj["params"]["arguments"])
            result = {"content": [], "structuredContent": obj["params"]["arguments"]}
        else:
            self.sent.append(obj)
            return httpx.Response(200, content=request.content, headers={"Content-Type": "application/json"})
        raw = numbers.dumps({"id": obj["id"], "jsonrpc": "2.0", "result": result})
        return httpx.Response(200, content=raw.encode(), headers={"Content-Type": "application/json"})

    async def check_remote(self, kind, target):
        with patch.object(
            httpx, "AsyncHTTPTransport", side_effect=lambda **_: httpx.MockTransport(self.handle)
        ):
            result = numbers.loads(await adapters.execute(self.route(kind, target), PAYLOAD))
        expected = {
            "price": Decimal("9007199254740993.000000000000000001"),
            "other": Decimal("1e-400"),
            "code": "1e-400",
        }
        self.assertEqual(self.sent, [expected])
        self.assertEqual(result, expected)
        self.assertIs(type(result["price"]), Decimal)

    async def test_http_exact_numeric_forwarding(self):
        await self.check_remote(
            "http", {"method": "POST", "path": "/orders", "body": {k: k for k in PAYLOAD}}
        )

    async def test_mcp_exact_numeric_forwarding(self):
        await self.check_remote("mcp", {"remote_name": "lookup"})

    async def test_programmatic_float_input_never_reaches_http_or_mcp(self):
        for kind, target in (
            ("http", {"method": "POST", "path": "/orders", "body": {"price": "price"}}),
            ("mcp", {"remote_name": "lookup"}),
        ):
            with self.subTest(kind=kind), patch.object(httpx, "AsyncHTTPTransport") as transport:
                with self.assertRaises(ToolError) as caught:
                    await adapters.execute(self.route(kind, target), {"price": [{"x": 0.25}]})
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
                transport.assert_not_called()
        self.assertEqual(self.sent, [])
