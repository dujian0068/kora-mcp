"""Exercise both gateway protocols, a real registry and the MCP SDK with a controlled peer."""

import base64
import json
import os
import re
import unittest
from functools import lru_cache
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
import yaml
from jsonschema import Draft202012Validator

from kora_mcp.adapters.mcp import security
from kora_mcp.core import numbers
from kora_mcp_server import workers
from kora_mcp_server.app import create_app
from kora_mcp_store.deployment import init_db
from kora_mcp_store.upstreams import jobs

from . import PROJECT_ROOT
from .gateway import gateway_admin, offline_environment
from .management import TEST_DSN

TARGETS = json.dumps([{"host": "*.example.test", "port": 443, "cidrs": ["10.20.0.0/16"]}])
SERVERS = "/admin/v1/mcp-servers"
ITEMS = "/admin/v1/mcp-items"
JOBS = "/admin/v1/mcp-jobs"
TOOLS = "/admin/v1/tools"
SOURCES = "/admin/v1/sources"
SECRET = "fake-test-credential-A"


@lru_cache(maxsize=1)
def contract():
    return yaml.safe_load((PROJECT_ROOT / "docs/1.5.0/mcp-servers.openapi.yaml").read_text())


def check_contract(method, url, status, body, response):
    route = url.removeprefix("/admin/v1").split("?")[0]
    if not (route.startswith("/mcp-") or route.endswith("/adoption-impact")):
        return
    spec = contract()
    entry = next(actions[method.lower()] for name, actions in spec["paths"].items()
                 if re.fullmatch(re.sub(r"\{\w+}", "[^/]+", name), route))
    components = spec["components"]

    def validate(schema, value):
        Draft202012Validator({"components": components, **schema}).validate(value)

    if status >= 400:
        validate({"$ref": "#/components/schemas/Error"}, response)
        return
    if "requestBody" in entry:
        validate(entry["requestBody"]["content"]["application/json"]["schema"], body)
    validate(entry["responses"][str(status)]["content"]["application/json"]["schema"], response)


def remote(name="lookup", **options):
    return {"name": name, "description": "Find a record", "inputSchema": {"type": "object"}, **options}


def condition(server):
    return {"If-Match": server["etag"]}


def path(server, suffix=""):
    return SERVERS + "/" + server["id"] + suffix


def setting(host, auth="bearer", secret=SECRET):
    return {"endpoint": "https://" + host + ".example.test/mcp", "auth_type": auth, "secret": secret}


@unittest.skipUnless(TEST_DSN, "Use an isolated registry with MCP_TEST_DATABASE_URL")
class UpstreamCase(unittest.IsolatedAsyncioTestCase):
    owner = TEST_DSN

    async def runtime_dsn(self):
        return self.owner

    async def asyncSetUp(self):
        self.enterContext(offline_environment(
            MCP_DATABASE_URL=TEST_DSN, MCP_ADMIN_TOKEN="deployer",
            MCP_UPSTREAM_WORKERS="0", MCP_UPSTREAM_TARGETS=TARGETS,
            MCP_UPSTREAM_KEY_ID="v1", MCP_UPSTREAM_KEYS=json.dumps({"v1": base64.b64encode(os.urandom(32)).decode()}),
        ))
        await init_db(self.owner)
        os.environ["MCP_DATABASE_URL"] = await self.runtime_dsn()
        self.prefix = "m" + uuid4().hex[:18]
        self.group = self.prefix + "_group"
        self.servers = []
        self.addAsyncCleanup(self.cleanup_registry)
        self.app = create_app("127.0.0.1")
        self.store = self.app.state.store
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            event_hooks={"request": [gateway_admin]},
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765"))
        self.dns = self.enterContext(patch.object(security, "addresses", return_value=["10.20.0.1"]))
        self.enterContext(patch.object(security, "UpstreamTransport", side_effect=lambda: httpx.MockTransport(self.peer)))
        self.requests = []
        self.pages = {None: {"tools": [remote()]}}
        self.responses = {}
        self.result = {"content": [{"type": "text", "text": '{"amount":"123.000000000000000001"}'}]}
        self.before = None

    async def cleanup_registry(self):
        async with await psycopg.AsyncConnection.connect(self.owner) as db:
            await db.execute("SET LOCAL search_path TO pg_catalog,kora_mcp,pg_temp")
            ids = (self.servers,)
            # The immutable binding guard is disabled only in this owner's rollback-safe
            # cleanup transaction. The exclusive table lock prevents concurrent writes.
            await db.execute("ALTER TABLE mcp_item DISABLE TRIGGER mcp_item_guard")
            await db.execute("DELETE FROM mcp_item WHERE server_id=ANY(%s::uuid[])", ids)
            await db.execute("ALTER TABLE mcp_item ENABLE TRIGGER mcp_item_guard")
            await db.execute("DELETE FROM tool WHERE group_name=%s", (self.group,))
            await db.execute("DELETE FROM tool_source WHERE source_key=%s", (self.prefix,))
            for table in ("mcp_job", "tool_source", "mcp_server_state", "mcp_server_secret"):
                await db.execute(f"DELETE FROM {table} WHERE server_id=ANY(%s::uuid[])", ids)
            await db.execute("DELETE FROM mcp_server WHERE id=ANY(%s::uuid[])", ids)
            await db.execute("DELETE FROM tool_group WHERE group_name=%s", (self.group,))

    async def peer(self, request):
        rpc = numbers.loads(request.content)
        method = rpc["method"]
        self.requests.append((request, rpc))
        if self.before:
            await self.before(method)
        if method in self.responses:
            return self.responses[method]
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            result = {"serverInfo": {"name": "peer", "version": "1"}, "capabilities": {"tools": {}},
                      "protocolVersion": rpc["params"]["protocolVersion"]}
        elif method == "tools/list":
            result = self.pages[rpc.get("params", {}).get("cursor")]
            if isinstance(result, Exception):
                raise result
        elif method == "tools/call":
            result = self.result
        else:
            raise AssertionError(method)
        return httpx.Response(200, headers={"Content-Type": "application/json"},
                              content=numbers.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": result}).encode())

    async def api(self, method, url, body=None, headers=None, status=200, **options):
        response = await self.client.request(method, url, json=body, headers=headers, **options)
        self.assertEqual(status, response.status_code, (method, url, response.text[:300]))
        self.assertNotIn(SECRET, response.text)
        data = numbers.loads(response.content)
        check_contract(method, url, status, body, data)
        if "etag" in data:
            self.assertEqual(data["etag"], response.headers["etag"])
        return data

    async def create(self, name="orders", auth="bearer", secret=SECRET, **options):
        await self.store.import_config({"groups": {self.group: {"enabled": True}}}, skip_existing=True)
        payload = {"name": self.prefix + name, "connection": setting(self.prefix + name, auth, secret), **options}
        row = await self.api("POST", SERVERS, payload, status=201)
        self.servers.append(row["id"])
        return row

    async def enqueue(self, server, kind, status=202):
        return await self.api("POST", path(server, "/jobs"), {"kind": kind}, condition(server), status)

    async def finish(self, expected="succeeded", *, job=None):
        job = job or await jobs.claim(self.store)
        self.assertIsNotNone(job)
        await workers.execute(self.store, job)
        result = await self.api("GET", JOBS + "/" + str(job["id"]))
        self.assertEqual(result["status"], expected, result)
        return result

    async def scan(self, server, expected="succeeded", kind="discover"):
        queued = await self.enqueue(server, kind)
        result = await self.finish(expected)
        self.assertEqual(result["id"], queued["id"])
        return result

    async def switch(self, server, enabled, status=200):
        headers = condition(server)
        if enabled:
            impact = await self.api("POST", path(server, "/impact"), {"action": "enable"}, headers)
            headers["X-Impact-Token"] = impact["impact_token"]
        result = await self.api("PATCH", path(server, "/enabled"), {"enabled": enabled}, headers, status)
        if status == 200:
            server.update(result)
        return result

    async def activate(self, server):
        await self.scan(server, kind="probe")
        await self.switch(server, True)
        return await self.finish()

    async def items(self, server, **filters):
        return (await self.api("GET", ITEMS, params={"server_id": server["id"], **filters}))["items"]

    def selection(self, item, name="lookup", write=False):
        base = {"item_id": item["id"], "item_etag": item["item_etag"]}
        if item.get("published"):
            return dict(base, action="update", **{k: item["published"][k] for k in ("tool_id", "tool_etag")})
        return dict(base, action="create", group_name=self.group, name=self.prefix + name, side_effects=write)

    async def publish(self, server, choices, status=200):
        return await self.api("POST", path(server, "/publications"), {"items": choices},
                              {"If-Source-Match": server["etag"]}, status)

    async def active_tool(self, server, name="lookup", write=False, item=None):
        selected = self.selection(item or (await self.items(server))[0], name, write)
        tool, = (await self.publish(server, [selected]))["items"]
        self.assertFalse(tool["enabled"])
        await self.api("PATCH", TOOLS + "/" + tool["tool_id"], {"enabled": True},
                       {"If-Source-Match": server["etag"], "If-Match": tool["tool_etag"]})
        return tool

    async def resolve(self, *tools):
        return (await self.api("POST", "/agent/v1/tools/resolve",
                               {"ids": [t["tool_id"] for t in tools]}))["items"]

    async def call(self, tool, **args):
        return await self.api("POST", "/mcp", {
            "id": 1, "jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": tool["name"], "arguments": args}
        }, {"Accept": "application/json, text/event-stream"})
