"""Offline T04 checks for HTML extraction and continuation."""

import unittest
from unittest.mock import patch

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from tests.support.gateway import offline_environment


class ReadingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_WEB_ALLOWED_HOSTS="reports.example"))
        self.tools = local.discover()["tools"]
        self.url = "https://reports.example/r"

    async def read(self, html, **kwargs):
        with patch("kora_mcp.tools.web.fetch._download", return_value=(self.url, html.encode(), "text/html")):
            return numbers.loads(await adapters.execute(self.tools["web_fetch"], {"url": self.url, **kwargs}))

    async def test_optional_description_end_tags_preserve_next_visible_value(self):
        html = "<main><dl><dt>Price<dd hidden>100<dt>Stock<dd>50</dl></main>"
        got = await self.read(html)
        self.assertEqual(got["content"], "Price\n\nStock\n\n50")
        self.assertFalse(got["truncated"])

    async def test_explicit_closing_tags_preserve_next_visible_value(self):
        html = "<main><dl><dt>Price</dt><dd hidden>100</dd><dt>Stock</dt><dd>50</dd></dl></main>"
        got = await self.read(html)
        self.assertEqual(got["content"], "Price\n\nStock\n\n50")
        self.assertFalse(got["truncated"])

    async def test_read_continues_without_navigation(self):
        html = "<nav>skip</nav><main>abc123</main>"
        start = await self.read(html, max_chars=3)
        self.assertTrue(start["truncated"])
        second = await self.read(html, max_chars=3, cursor=start["next_cursor"])
        self.assertEqual(start["content"] + second["content"], "abc123")
        self.assertEqual(second["next_cursor"], None)

    async def test_nested_definition_lists_never_expose_hidden_parents(self):
        html = (
            "<main><dl><dt>Price<dd hidden><dl><dt>Hidden<dd>101</dl><span>102"
            "<dt>Stock<dd>50<dd>51<dt aria-hidden=true>hidden<dt>Available</dl></main>"
        )
        for fmt in ("text", "markdown"):
            whole = await self.read(html, format=fmt)
            self.assertEqual(whole["content"], "Price\n\nStock\n\n50\n\n51\n\nAvailable")
            first = await self.read(html, format=fmt, max_chars=7)
            self.assertTrue(first["truncated"])
            chunks = [first["content"]]
            page = first
            while page["truncated"]:
                self.assertLess(len(chunks), 10)
                page = await self.read(html, format=fmt, max_chars=7, cursor=page["next_cursor"])
                chunks.append(page["content"])
            self.assertEqual("".join(chunks), whole["content"])
            self.assertIsNone(page["next_cursor"])
