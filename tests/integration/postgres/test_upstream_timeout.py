"""Managed MCP deadlines across publishing, configuration edits and dispatch."""

import asyncio

from tests.support.gateway import running
from tests.support.upstreams import TOOLS, UpstreamCase, condition, path, remote


class ManagedTimeoutTests(UpstreamCase):
    async def editor(self, tool):
        url = TOOLS + "/" + tool["tool_id"]
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        return url, data, {"If-Match": response.headers["etag"], "If-Source-Match": data["source_etag"]}

    async def change_timeout(self, server, value):
        server.update(await self.api("PATCH", path(server), {"timeout_ms": value}, condition(server)))

    async def check_timeout(self, tool, server, expected, inherit):
        _, detail, headers = await self.editor(tool)
        self.assertEqual(headers["If-Source-Match"], server["etag"])
        self.assertEqual(detail["server_timeout_ms"], server["timeout_ms"])
        self.assertIs(detail["inherit_timeout"], inherit)
        self.assertEqual(detail["config"]["timeout_ms"], expected)
        if detail["config"]["enabled"]:
            for route in (
                (await self.store.resolve([tool["name"]], execution=True))[tool["name"]],
                await self.store.reviewed_route(tool["tool_id"], headers["If-Match"].strip('"'),
                                                server["etag"].strip('"')),
            ):
                self.assertEqual(route["timeout_ms"], expected)
        return headers

    @running
    async def test_publication_follows_only_its_own_parent_and_preserves_switch_and_definition(self):
        server = await self.create(timeout_ms=23456)
        await self.activate(server)
        tool, = (await self.publish(server, [self.selection((await self.items(server))[0])]))["items"]
        before = await self.check_timeout(tool, server, 23456, True)
        other = await self.create(name="other", timeout_ms=15000)
        await self.activate(other)
        other_tool = await self.active_tool(other, name="other_lookup")
        other_tag = await self.check_timeout(other_tool, other, 15000, True)
        await self.change_timeout(server, 25000)
        after = await self.check_timeout(tool, server, 25000, True)
        self.assertNotEqual(before["If-Match"], after["If-Match"])
        self.assertEqual(other_tag, await self.check_timeout(other_tool, other, 15000, True))
        url, data, _ = await self.editor(tool)
        self.assertFalse(data["config"]["enabled"])
        await self.api("PUT", url, data["config"], before, 412)
        await self.api("PATCH", url, {"enabled": True}, after)
        self.pages[None]["tools"] = [remote(description="Changed input", inputSchema={
            "type": "object", "properties": {"key": {"type": "string"}}})]
        await self.scan(server)
        await self.publish(server, [self.selection((await self.items(server))[0])])
        await self.change_timeout(server, 31000)
        await self.check_timeout(tool, server, 31000, True)
        item, = await self.items(server)
        self.assertEqual(item["published"]["timeout_ms"], 31000)
        self.assertTrue(item["published"]["enabled"])

    @running
    async def test_override_can_exceed_server_for_http_and_rpc_and_be_restored(self):
        server = await self.create(timeout_ms=30000)
        await self.activate(server)
        tool = await self.active_tool(server)
        url, detail, headers = await self.editor(tool)
        config = detail["config"]
        await self.api("PUT", url, {**config, "timeout_ms": 60000, "inherit_timeout": False}, headers)
        await self.check_timeout(tool, server, 60000, False)
        self.requests.clear()
        self.assertFalse((await self.call(tool))["result"]["isError"])
        for request, rpc in self.requests:
            if rpc["method"] in ("initialize", "tools/call"):
                self.assertEqual(request.extensions["timeout"]["read"], 60)
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 1)
        await self.change_timeout(server, 1000)
        await self.check_timeout(tool, server, 60000, False)

        async def slow(method):
            if method == "tools/call":
                await asyncio.sleep(1.15)

        self.before = slow
        self.assertFalse((await self.call(tool))["result"]["isError"])
        self.before = None
        self.requests.clear()
        await self.scan(server, kind="probe")
        self.assertEqual(self.requests[0][0].extensions["timeout"]["read"], 1)
        url, detail, headers = await self.editor(tool)
        await self.api("PUT", url, {**detail["config"], "inherit_timeout": True}, headers)
        await self.check_timeout(tool, server, 1000, True)
        await self.change_timeout(server, 28000)
        await self.check_timeout(tool, server, 28000, True)

    @running
    async def test_manual_timeout_survives_republication_and_equal_value_is_not_inheritance(self):
        server = await self.create(timeout_ms=20000)
        await self.activate(server)
        tool = await self.active_tool(server)
        url, detail, headers = await self.editor(tool)
        await self.api("PUT", url, {**detail["config"], "inherit_timeout": False}, headers)
        fixed = await self.check_timeout(tool, server, 20000, False)
        await self.change_timeout(server, 24000)
        unchanged = await self.check_timeout(tool, server, 20000, False)
        self.assertEqual(fixed["If-Match"], unchanged["If-Match"])
        await self.api("PUT", url, {**detail["config"], "inherit_timeout": True}, fixed, 412)
        await self.api("PUT", url, {**detail["config"], "inherit_timeout": True}, unchanged)
        url, detail, headers = await self.editor(tool)
        await self.api("PUT", url, {**detail["config"], "timeout_ms": 3500}, headers)
        self.pages[None]["tools"] = [remote(inputSchema={"type": "object", "properties": {"n": {"type": "integer"}}})]
        await self.scan(server)
        await self.publish(server, [self.selection((await self.items(server))[0])])
        await self.change_timeout(server, 25000)
        await self.check_timeout(tool, server, 3500, False)

    @running
    async def test_invalid_mode_and_omitted_override_fail_without_changing_settings(self):
        server = await self.create()
        await self.activate(server)
        tool = await self.active_tool(server)
        url, detail, headers = await self.editor(tool)
        config = detail["config"]
        for invalid in (None, "true", 1, []):
            await self.api("PUT", url, {**config, "inherit_timeout": invalid}, headers, 422)
        without = {k: v for k, v in config.items() if k != "timeout_ms"}
        await self.api("PUT", url, {**without, "inherit_timeout": False}, headers, 422)
        await self.api("PUT", url, {**config, "timeout_ms": 300001, "inherit_timeout": False}, headers, 422)
        self.assertEqual(await self.check_timeout(tool, server, 30000, True), headers)
        await self.api("PUT", url, config, headers)
        await self.change_timeout(server, 45000)
        headers = await self.check_timeout(tool, server, 45000, True)
        await self.api("PUT", url, without, headers)
        await self.check_timeout(tool, server, 45000, True)
