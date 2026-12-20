"""Exercise the real HTTP parser, address checks and content continuation without network I/O."""

import asyncio
import gzip
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpcore

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError

_URL = "https://reports.example/start?ref=sensitive#note"
_IP = "93.184.216.34"


def response(body=b"abcdef", status=200, headers=b"Content-Type: text/plain"):
    head = b"HTTP/1.1 %d OK\r\n%s\r\nContent-Length: %d\r\n\r\n" % (status, headers, len(body))
    return httpcore.AsyncMockStream([head, body])


def redirect(url):
    return response(b"", 302, b"Location: " + url + b"\r\nSet-Cookie: token=test")


def records(*addresses):
    return [(None, None, None, None, (ip, 443)) for ip in addresses]


class WebFetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="reports.example, cdn.example",
                                     MCP_CONTENT_CURSOR_KEY="test-content-cursor-key",
                                     MCP_MAX_OUTBOUND_BYTES="1048576"))
        self.route = local.discover()["tools"]["web_fetch"]
        self.resolve = self.enterContext(patch.object(asyncio.BaseEventLoop, "getaddrinfo",
                                                      return_value=records(_IP)))
        self.connect = self.enterContext(patch.object(httpcore.AnyIOBackend, "connect_tcp"))

    async def fetch(self, **args):
        return numbers.loads(await adapters.execute(self.route, {"url": _URL, **args}))

    async def fails(self, code, **args):
        with self.assertRaises(ToolError) as failure:
            await self.fetch(**args)
        self.assertEqual(failure.exception.code, code)
        self.assertNotIn("sensitive", failure.exception.message)

    async def test_redirect_rechecks_target_and_only_dials_checked_addresses(self):
        first = redirect(b"/next")
        second = redirect(b"https://CDN.EXAMPLE:443/page")
        final = response(gzip.compress("<title>公告</title><nav>跳转</nav><main>正文</main>".encode()),
                         headers=b"Content-Type: text/html; charset=utf-8\r\nContent-Encoding: gzip")
        final.start_tls = AsyncMock(return_value=final)
        final.write = AsyncMock()
        self.connect.side_effect = [first, second, final]
        self.assertEqual(await self.fetch(), {"final_url": "https://cdn.example/page",
                                              "title": "公告", "content": "正文",
                                              "truncated": False, "next_cursor": None})
        self.assertEqual([call.args[0] for call in self.resolve.await_args_list],
                         ["reports.example.", "reports.example.", "cdn.example."])
        self.assertEqual([call.args[0] for call in self.connect.await_args_list], [_IP] * 3)
        self.assertEqual(final.start_tls.await_args.kwargs["server_hostname"], "cdn.example")
        request = b"".join(call.args[0] for call in final.write.await_args_list).lower()
        self.assertIn(b"get /page http/1.1", request)
        self.assertIn(b"host: cdn.example", request)
        for field in [b"cookie:", b"authorization:", b"referer:", b"sensitive"]:
            self.assertNotIn(field, request)

    async def test_configuration_and_strict_arguments_before_network(self):
        self.assertTrue(adapters.available(self.route))
        for hosts in ("", "*", "*.example", "https://reports.example", "reports.example:443",
                      "127.0.0.1", "reports.example, *"):
            with self.subTest(hosts=hosts), patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS=hosts):
                self.assertFalse(adapters.available(self.route))
                await self.fails("TOOL_UNAVAILABLE")
        for args in ({"format": "html"}, {"max_chars": 0}, {"max_chars": 20001}, {"offset": 2},
                     {"max_chars": True}, {"url": ""}, {"url": "a" * 4097}, {"headers": {}}):
            await self.fails("INVALID_ARGUMENT", **args)
        with patch.dict(os.environ, MCP_MAX_OUTBOUND_BYTES="16"):
            await self.fails("INVALID_ARGUMENT")
        self.resolve.assert_not_called()
        self.connect.assert_not_called()

    async def test_origin_rules_apply_to_initial_and_redirected_requests(self):
        for url in ("https://elsewhere.example/", "https://reports.example:8443/", "https://x.reports.example/",
                    "http://reports.example/", "https://user:pwd@reports.example/", "file:///sample",
                    "https://reports.example.invalid/", "https://127.0.0.1/", "https://reports.example\\test"):
            with self.subTest(url=url):
                self.connect.reset_mock()
                await self.fails("WEB_DENIED", url=url)
                self.connect.assert_not_called()
                self.connect.return_value = redirect(url.encode())
                await self.fails("WEB_DENIED")
                self.connect.assert_awaited_once()

    async def test_dns_mixed_and_changed_answers(self):
        for ip in ("127.0.0.1", "192.168.10.2", "169.254.0.1", "100.64.0.1", "224.0.0.1",
                   "::1", "fe80::2", "::ffff:127.0.0.1", "ff02::1", "64:ff9b::a00:1"):
            with self.subTest(ip=ip):
                self.resolve.return_value = records(_IP, ip)
                await self.fails("WEB_DENIED")
        self.connect.assert_not_called()
        self.resolve.side_effect = [records(_IP), records("127.0.0.1")]
        self.connect.return_value = redirect(b"/continue")
        await self.fails("WEB_DENIED")
        self.connect.assert_awaited_once()

    async def test_limits_invalid_formats_and_network_failures(self):
        self.connect.side_effect = [redirect(b"/loop") for _ in range(4)]
        await self.fails("WEB_REDIRECT")
        self.connect.side_effect = None
        cases = [
            (response(status=403), "WEB_DENIED"), (response(status=500), "WEB_UNAVAILABLE"),
            (response(status=408), "TIMEOUT"), (response(status=504), "TIMEOUT"),
            (response(headers=b"Content-Type: application/pdf"), "UNSUPPORTED_CONTENT"),
            (response(headers=b"Content-Encoding: br"), "UNSUPPORTED_CONTENT"),
            (response(b"broken", headers=b"Content-Encoding: gzip"), "CONTENT_INVALID"),
            (response(gzip.compress(b"x" * (2**21 + 1)), headers=b"Content-Encoding: gzip"), "CONTENT_TOO_LARGE"),
            (response(b"x" * (2**21 + 1)), "CONTENT_TOO_LARGE"),
            (httpcore.AsyncMockStream([b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n",
                                        b"x" * 2**21, b"xx"]), "CONTENT_TOO_LARGE"),
        ]
        for stream, code in cases:
            self.connect.return_value = stream
            await self.fails(code)
        for exc, code in ((httpcore.ConnectTimeout("sensitive"), "TIMEOUT"),
                          (httpcore.ConnectError("sensitive"), "WEB_UNAVAILABLE")):
            self.connect.side_effect = exc
            await self.fails(code)

    async def test_markdown_continuation_preserves_code_across_pages(self):
        text = "```python\n# 注释\nif n < 3 and (n & 1):\n    run()\n```\n# 标题"
        self.connect.side_effect = lambda *args, **kwargs: response(
            text.encode(), headers=b"Content-Type: text/markdown")
        chunks = []
        cursor = None
        while True:
            result = await self.fetch(format="markdown", max_chars=13, cursor=cursor)
            self.assertEqual(result["title"], "标题")
            chunks.append(result["content"])
            cursor = result["next_cursor"]
            if not cursor:
                break
            self.assertLess(len(chunks), 10)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)

    async def test_continuation_rechecks_scope_binding_content_and_destination(self):
        self.connect.return_value = response("中文内容".encode())
        first = await self.fetch(max_chars=2)
        self.assertEqual(first["content"], "中文")
        self.assertTrue(first["truncated"])
        cursor = first["next_cursor"]
        self.assertNotIn("sensitive", cursor)
        self.connect.reset_mock()
        args = {"max_chars": 2, "cursor": cursor}
        for changes in ({"url": _URL + "suffix"}, {"format": "markdown"}, {"max_chars": 3},
                        {"cursor": cursor[:-2] + "xx"}, {"cursor": "!"}):
            await self.fails("INVALID_CURSOR", **(args | changes))
        with patch.dict(os.environ, MCP_CONTENT_CURSOR_KEY="rotated"):
            await self.fails("INVALID_CURSOR", **args)
        with patch.dict(os.environ, MCP_WEB_ALLOWED_HOSTS="cdn.example"):
            await self.fails("WEB_DENIED", **args)
        self.connect.assert_not_called()
        self.connect.side_effect = [response("文".encode()), redirect(b"/new"), response("中文内容".encode()),
                                    response("中文内容".encode())]
        await self.fails("CONTENT_CHANGED", **args)
        await self.fails("CONTENT_CHANGED", **args)
        second = await self.fetch(**args)
        self.assertEqual(second["content"], "内容")
        self.assertFalse(second["truncated"])
        self.assertIsNone(second["next_cursor"])
