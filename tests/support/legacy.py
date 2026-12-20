"""Build authenticated pre-005 fixtures without reopening legacy creation in production."""

import json
import os
from unittest.mock import patch

import psycopg

TEST_DSN = os.getenv("MCP_TEST_DATABASE_URL")

HOSTS = ("service.invalid", "sample.invalid", "example.invalid", "shipping.invalid", "stock.invalid",
         "upstream.invalid", "example.org")
ALLOWED = json.dumps([{"host": host, "port": 443, "cidrs": ["10.0.0.0/8"]} for host in HOSTS])


def binding(key, ref):
    source = {"kind": "mcp", "endpoint_ref": "env:" + ref, "secret_ref": "env:LEGACY_TOKEN"}
    return dict(MCP_SOURCE_BINDINGS=json.dumps({key: source}), LEGACY_TOKEN="test-only-legacy",
                MCP_UPSTREAM_TARGETS=ALLOWED)


def approve(test, key, ref):
    env = binding(key, ref)
    env[ref] = "https://service.invalid/mcp"
    test.enterContext(patch.dict(os.environ, env))
    return json.loads(env["MCP_SOURCE_BINDINGS"])[key]


async def seed(key, source):
    async with await psycopg.AsyncConnection.connect(TEST_DSN) as db:
        await db.execute("""INSERT INTO kora_mcp.tool_source(source_key,kind,endpoint_ref,secret_ref,options)
            VALUES (%s,'mcp',%s,%s,'{"binding_mode":"shared"}')""",
            (key, source["endpoint_ref"], source.get("secret_ref")))


async def registered(test, key, ref="FIRST_URL"):
    source = approve(test, key, ref)
    await seed(key, source)
    return source
