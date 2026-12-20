"""Disposable PostgreSQL fixtures shared by catalog and management API tests."""

import os
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
import yaml

from kora_mcp.local import discover
from kora_mcp_server.app import create_app
from kora_mcp_store.deployment import init_db
from tests.support.gateway import fixture_id, offline_environment

TEST_DSN = os.getenv("MCP_TEST_DATABASE_URL")
ADMIN_TOKEN = uuid4().hex
_CALLER_TOKEN = uuid4().hex
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
CALLER = {"Authorization": f"Bearer {_CALLER_TOKEN}"}
YAML_HEADERS = {**ADMIN, "Content-Type": "application/yaml"}
RESOLVE_PATH = "/agent/v1/tools/resolve"
IMPORT_PATH = "/admin/v1/import"


async def selected_tools(names):
    """Read the IDs of test fixtures. Query an unregistered UUID for absent fixtures."""
    async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
        result = await conn.execute(
            "SELECT name, id::text FROM kora_mcp.tool WHERE name = ANY(%s::text[])", (list(names),)
        )
        ids = dict(await result.fetchall())
    return {"ids": [ids.get(name, fixture_id(name)) for name in names]}


async def tool_id(name):
    return (await selected_tools([name]))["ids"][0]


async def tool_path(name):
    return "/admin/v1/tools/" + await tool_id(name)


@asynccontextmanager
async def gateway(config_file="", admin_token=ADMIN_TOKEN):
    with patch.dict(os.environ, MCP_DATABASE_URL=TEST_DSN, MCP_CONFIG_FILE=str(config_file),
                    MCP_ADMIN_TOKEN=admin_token, MCP_MAX_RESPONSE_BYTES="1048576"):
        app = create_app("127.0.0.1", _CALLER_TOKEN)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client:
            yield client


def calculator(group, enabled):
    return dict(discover()["tools"]["calculator"], group_name=group, enabled=enabled)


def remote(group, source):
    return {
        "group_name": group, "source_key": source, "kind": "http", "enabled": False,
        "description": "未启用的远程示例", "timeout_ms": 1000, "side_effects": False,
        "target": {"method": "GET", "path": "/example"}, "input_schema": {"type": "object"},
    }


@unittest.skipUnless(TEST_DSN, "Set MCP_TEST_DATABASE_URL to run PostgreSQL management tests")
class ManagementCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment())
        await init_db(TEST_DSN)
        prefix = "mgmt_" + uuid4().hex
        self.group, self.other = prefix + "_g1", prefix + "_g2"
        self.source = prefix + "_api"
        self.active, self.disabled = prefix + "_a", prefix + "_b"
        self.remote, self.other_remote = prefix + "_c", prefix + "_d"
        self.group_path = f"/admin/v1/groups/{self.group}"
        self.data = {
            "groups": {self.group: {"enabled": True}, self.other: {"enabled": True}},
            "sources": {self.source: {"kind": "http", "endpoint_ref": "env:TEST_API_URL"}},
            "tools": {
                self.active: calculator(self.group, True),
                self.disabled: calculator(self.group, False),
                self.remote: remote(self.group, self.source),
                self.other_remote: remote(self.other, self.source),
            },
        }
        self.document = yaml.safe_dump(self.data, allow_unicode=True).encode()
        self.addAsyncCleanup(self.remove_records)

    async def remove_records(self):
        # Delete only this test's exact keys, even if a request failed partway through.
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute("DELETE FROM kora_mcp.tool WHERE name = ANY(%s::text[])",
                               (list(self.data["tools"]),))
            await conn.execute("DELETE FROM kora_mcp.tool_source WHERE source_key = ANY(%s::text[])",
                               (list(self.data.get("sources", {})),))
            await conn.execute("DELETE FROM kora_mcp.tool_group WHERE group_name = ANY(%s::text[])",
                               (list(self.data["groups"]),))

    async def publish(self, client):
        result = await client.post(f"{IMPORT_PATH}?dry_run=false", headers=YAML_HEADERS, content=self.document)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"created": 7, "skipped": 0, "updated": 0, "dry_run": False})

    async def disable_group(self, client):
        current = await client.get(self.group_path, headers=ADMIN)
        self.assertEqual(current.json()["config"], {"enabled": True})
        updated = await client.put(
            self.group_path, headers={**ADMIN, "If-Match": current.headers["etag"]},
            json={"enabled": False},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotEqual(current.headers["etag"], updated.headers["etag"])
        return updated.headers["etag"]
