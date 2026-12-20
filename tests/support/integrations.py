"""Exercise the management API, the real registry and the MCP endpoint together."""

import json
import os
from functools import wraps
from unittest.mock import patch

import httpx

from kora_mcp.core import numbers
from tests.support import legacy

from .management import ADMIN, CALLER, RESOLVE_PATH, ManagementCase, gateway, selected_tools, tool_path


def running_gateway(test):
    # Keep the SDK task group in the same asyncio task throughout the test.
    @wraps(test)
    async def run(self):
        async with gateway() as self.client:
            await self.publish(self.client)
            await test(self)
    return run


class IntegrationCase(ManagementCase):
    def configure(self, dispatch=None, **settings):
        self.enterContext(patch.dict(os.environ, settings))
        if dispatch:
            self.enterContext(patch("kora_mcp.adapters.mcp.security.UpstreamTransport",
                                    side_effect=lambda: httpx.MockTransport(dispatch)))
            self.enterContext(patch("kora_mcp.adapters.outbound.httpx.AsyncHTTPTransport",
                                    side_effect=lambda **_: httpx.MockTransport(dispatch)))

    async def source_record(self, key, record):
        self.data["sources"][key] = record
        if record["kind"] == "mcp":
            await legacy.seed(key, record)
            self.configure(MCP_UPSTREAM_TARGETS=legacy.ALLOWED)
            existing = await self.client.get("/admin/v1/sources/" + key, headers=ADMIN)
            return existing.headers["etag"]
        source = await self.client.put("/admin/v1/sources/" + key, headers={**ADMIN, "If-None-Match": "*"},
                                       json=record)
        self.assertEqual(source.status_code, 201, source.text)
        return source.headers["etag"]

    async def register(self, name, config, tag):
        self.data["tools"][name] = config
        response = await self.client.post("/admin/v1/tools",
            content=numbers.dumps({"name": name, "config": config}).encode(),
            headers={**ADMIN, "Content-Type": "application/json", "If-Source-Match": tag})
        self.assertEqual(response.status_code, 201, response.text)
        return response.headers["etag"]

    async def switch(self, name, enabled, tag, source_tag):
        response = await self.client.patch(await tool_path(name), json={"enabled": enabled},
            headers={**ADMIN, "If-Match": tag, "If-Source-Match": source_tag})
        self.assertEqual(response.status_code, 200, response.text)
        return response.headers["etag"]

    async def selection(self, *names):
        body = await self.client.post(RESOLVE_PATH, headers=CALLER, json=await selected_tools(list(names)))
        self.assertEqual(body.status_code, 200, body.text)
        response = await self.rpc("tools/list", headers={"X-MCP-Tool-Names": ",".join(names)})
        tools = response["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], [i["name"] for i in body.json()["items"] if i["valid"] and not i["sideEffects"]])
        return {t["name"]: t for t in tools}

    async def rpc(self, method, params=None, headers=None):
        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            message["params"] = params
        response = await self.client.post("/mcp", json=message,
            headers={**CALLER, "Accept": "application/json, text/event-stream", **(headers or {})})
        self.assertEqual(response.status_code, 200, response.text)
        return numbers.loads(response.content)

    async def invoke(self, name, arguments, *, failure=None):
        response = await self.rpc("tools/call", {"name": name, "arguments": arguments})
        if failure == "TOOL_UNAVAILABLE":
            self.assertEqual(response["error"]["data"]["code"], failure)
        elif failure:
            self.assertTrue(response["result"]["isError"])
            self.assertEqual(json.loads(response["result"]["content"][0]["text"])["code"], failure)
        else:
            self.assertFalse(response["result"]["isError"], response)
            return response["result"]["structuredContent"]
