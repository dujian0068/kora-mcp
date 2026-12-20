"""A19. Independent upstream MCP sessions with the same remote tool name."""

import json
import os
from unittest.mock import patch

import httpx

from tests.support.integrations import IntegrationCase, running_gateway
from tests.support.management import ADMIN, tool_path


class AggregationTests(IntegrationCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.providers = {"shipping": self.source + "_ship", "stock": self.source + "_stock"}
        self.names = {p: key + "_lookup" for p, key in self.providers.items()}
        self.bindings = {key: {"kind": "mcp", "endpoint_ref": "env:" + p.upper() + "_URL",
                               "secret_ref": "env:" + p.upper() + "_KEY"} for p, key in self.providers.items()}
        settings = {"MCP_SOURCE_BINDINGS": json.dumps(self.bindings)}
        for p in self.providers:
            settings[p.upper() + "_URL"] = f"https://{p}.invalid/mcp"
            settings[p.upper() + "_KEY"] = f"credential-{p}"
        self.calls = []
        self.offline = set()
        self.initialized_status = 202
        self.configure(self.transport, **settings)

    def transport(self, request):
        provider = request.url.host.split(".")[0]
        self.assertIn(provider, self.providers)
        self.assertEqual(request.headers["Authorization"], "Bearer credential-" + provider)
        rpc = json.loads(request.content)
        method = rpc["method"]
        self.calls.append((provider, method, rpc.get("params")))
        if provider in self.offline:
            return httpx.Response(503)
        if method == "notifications/initialized":
            return httpx.Response(self.initialized_status)
        if method == "initialize":
            result = {"serverInfo": {"name": provider, "version": "1"}, "capabilities": {"tools": {}},
                      "protocolVersion": rpc["params"]["protocolVersion"]}
        elif method == "tools/list":
            result = {"tools": [{"name": "lookup", "description": "Lookup in " + provider,
                                "inputSchema": {"type": "object", "required": ["id"],
                                                "properties": {"id": {"type": "string"}}}}]}
        else:
            self.assertEqual(method, "tools/call")
            self.assertEqual(rpc["params"]["name"], "lookup")
            args = rpc["params"]["arguments"]
            result = {"content": [], "structuredContent": {"from": provider, "id": args.get("id")}}
            if "id" not in args:
                result = {"isError": True, "content": [{"type": "text", "text": "missing id"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})

    async def discover(self, provider, expected=200):
        key = self.providers[provider]
        response = await self.client.post(f"/admin/v1/sources/{key}/discover", headers=ADMIN,
            json={"group_name": self.group, "public_names": {"lookup": self.names[provider]}})
        self.assertEqual(response.status_code, expected, response.text)
        return response.json()

    @running_gateway
    async def test_failed_initialization_stops_legacy_calls_and_listing(self):
        key, name = self.providers["shipping"], self.names["shipping"]
        source = await self.source_record(key, self.bindings[key])
        item, = (await self.discover("shipping"))["items"]
        tag = await self.register(name, dict(item["config"], side_effects=False), source)
        await self.switch(name, True, tag, source)
        self.calls.clear()
        self.initialized_status = 404
        await self.invoke(name, {"id": "A100"}, failure="UPSTREAM_ERROR")
        await self.discover("shipping", expected=502)
        self.assertEqual([method for _, method, _ in self.calls], ["initialize", "notifications/initialized"] * 2)

    @running_gateway
    async def test_refresh_keeps_registered_declarations_until_conditional_update(self):
        key, name = self.providers["shipping"], self.names["shipping"]
        tag = await self.source_record(key, self.bindings[key])
        original = {
            "kind": "mcp", "source_key": key, "target": {"remote_name": "lookup"},
            "enabled": True, "group_name": self.other, "timeout_ms": 2300, "side_effects": False,
            "description": "本地描述", "input_schema": {"type": "object", "required": ["old_id"]},
            "output_schema": {"type": "object", "required": ["old_status"]},
        }
        tool_tag = await self.register(name, original, tag)
        preview = await self.discover("shipping")
        item, = preview["items"]
        self.assertEqual((item["status"], item["name"]), ("existing", name))
        before = (await self.selection(name))[name]
        self.assertEqual(before["inputSchema"], original["input_schema"])
        self.assertEqual(before["outputSchema"], original["output_schema"])

        path = await tool_path(name)
        detail = await self.client.get(path, headers=ADMIN)
        self.assertEqual(detail.headers["etag"], tool_tag)
        self.assertEqual(detail.json()["source_etag"], preview["source_etag"])
        proposal = {**detail.json()["config"], "input_schema": item["config"]["input_schema"]}
        del proposal["output_schema"]
        headers = {**ADMIN, "If-Match": tool_tag, "If-Source-Match": preview["source_etag"]}
        saved = await self.client.put(path, headers=headers, json=proposal)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["config"], proposal)
        stale = await self.client.put(path, headers=headers, json=original)
        self.assertEqual(stale.status_code, 412)
        after = (await self.selection(name))[name]
        self.assertEqual(after["description"], original["description"])
        self.assertEqual(after["inputSchema"]["required"], ["id"])
        self.assertNotIn("outputSchema", after)
        self.assertTrue(after["annotations"]["readOnlyHint"])
        self.assertEqual(await self.invoke(name, {"id": "A100"}), {"from": "shipping", "id": "A100"})

    @running_gateway
    async def test_two_sources_one_remote_name_local_tool_and_recovery(self):
        tags = {}
        args = {"id": "A100"}
        for provider, key in self.providers.items():
            source_tag = await self.source_record(key, self.bindings[key])
            result = await self.discover(provider)
            self.assertEqual(result["source_etag"], source_tag)
            item, = result["items"]
            self.assertEqual((item["status"], item["name"]), ("new", self.names[provider]))
            self.assertEqual(item["config"]["target"], {"remote_name": "lookup"})
            name = item["name"]
            tag = await self.register(name, dict(item["config"], side_effects=False), source_tag)
            tags[provider] = await self.switch(name, True, tag, source_tag), source_tag
        shipping, stock = self.names.values()
        self.calls.clear()
        names = [shipping, stock, self.active]
        tools = await self.selection(*names)
        self.assertEqual(list(tools), names)
        self.assertEqual(tools[shipping]["description"], "Lookup in shipping")
        self.assertEqual(tools[stock]["inputSchema"]["required"], ["id"])
        self.assertFalse(self.calls)
        self.assertEqual(await self.invoke(shipping, args), {"from": "shipping", **args})
        self.assertEqual([p for p, _, _ in self.calls], ["shipping"] * 3)
        self.assertEqual(self.calls[-1], ("shipping", "tools/call", {"name": "lookup", "arguments": args}))
        await self.invoke(shipping, {}, failure="UPSTREAM_ERROR")
        self.assertEqual(self.calls[-1][2]["arguments"], {})

        self.offline.add("shipping")
        await self.invoke(shipping, args, failure="UPSTREAM_ERROR")
        await self.discover("shipping", expected=502)
        self.assertEqual(await self.invoke(stock, args), {"from": "stock", **args})
        local = await self.invoke(self.active, {"expression": "2+3", "precision": 0})
        self.assertEqual(local["value"], "5")
        self.offline.clear()
        self.assertEqual((await self.discover("shipping"))["items"][0]["status"], "existing")
        disabled = await self.switch(shipping, False, *tags["shipping"])
        self.calls.clear()
        self.assertEqual(list(await self.selection(*names)), [stock, self.active])
        await self.invoke(shipping, args, failure="TOOL_UNAVAILABLE")
        self.assertFalse(self.calls)
        await self.switch(shipping, True, disabled, tags["shipping"][1])
        self.assertEqual((await self.invoke(shipping, args))["from"], "shipping")
        with patch.dict(os.environ, SHIPPING_KEY=""):
            self.assertEqual(list(await self.selection(*names)), [stock, self.active])
            await self.invoke(shipping, args, failure="TOOL_UNAVAILABLE")
        await self.disable_group(self.client)
        self.calls.clear()
        self.assertFalse(await self.selection(*names))
        for name in names:
            await self.invoke(name, args, failure="TOOL_UNAVAILABLE")
        self.assertFalse(self.calls)
