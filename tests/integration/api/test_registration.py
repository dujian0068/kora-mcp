"""Count rejected management writes exactly once, after the credential check."""

import unittest
from unittest.mock import AsyncMock

import httpx

from kora_mcp.core.config import MAX_CONFIG_BYTES
from kora_mcp.core.errors import GatewayError
from kora_mcp_server.app import create_app
from kora_mcp_store.registration import Registration
from tests.support.gateway import ADMIN, CLIENT, offline_environment, running


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        self.app = create_app("127.0.0.1", "agent")
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1",
        ))

    async def rejected(self, method, path, headers, body, status, code, operation, *, dry_run=False):
        with self.assertLogs("kora_mcp") as logs:
            response = await self.client.request(method, "/admin/v1/" + path, headers=headers, content=body)
        self.assertEqual((response.status_code, response.json()["code"]), (status, code))
        for secret in ("private_key", "private_body", "private_token", "deployer", "Bearer agent"):
            self.assertNotIn(secret, "\n".join(logs.output))
        entries = [line for line in logs.output if "registration=" in line]
        if operation is None:
            self.assertEqual(entries, [])
            return
        self.assertEqual(len(entries), 1)
        self.assertIn("request_id=" + response.headers["x-request-id"], entries[0])
        self.assertIn(f"registration={operation} dry_run={str(dry_run).lower()}", entries[0])
        unit = "batch" if operation == "import" else "record"
        self.assertIn(f"unit={unit} created=0 updated=0 skipped=0 failed=1 failure={code}", entries[0])

    @running
    async def test_rejected_records(self):
        headers = {**ADMIN, "Content-Type": "application/json", "If-Match": '"00000000-0000-0000-0000-000000000001"'}
        await self.rejected("PUT", "groups/private_key", headers, b'{"private_body":', 400,
                            "INVALID_BODY", "put.groups")
        await self.rejected("PUT", "tools/00000000-0000-0000-0000-000000000012", {**headers, "Content-Type": "text/plain"},
                            b'{"private_body": true}', 400, "INVALID_CONTENT_TYPE", "put.tools")
        await self.rejected("PUT", "sources/private_key.invalid", headers, b'{"private_body": true}', 400,
                            "INVALID_REQUEST", "put.sources")
        await self.rejected("PATCH", "tools/00000000-0000-0000-0000-000000000012", headers, b'{"private_body":', 400,
                            "INVALID_BODY", "patch.tools")
        await self.rejected("PATCH", "tools/00000000-0000-0000-0000-000000000012", headers, b'{"enabled": "private_body"}', 400,
                            "INVALID_REQUEST", "patch.tools")
        await self.rejected("PATCH", "tools/00000000-0000-0000-0000-000000000012", headers, b'{"enabled":true,"kind":"mcp"}', 400,
                            "INVALID_REQUEST", "patch.tools")
        await self.rejected("POST", "tools/00000000-0000-0000-0000-000000000012/move-preview", headers, b'{"private_body":', 400,
                            "INVALID_BODY", "put.tools", dry_run=True)

    @running
    async def test_only_tools_offer_patch_and_delete_alongside_get_and_put(self):
        for resource in ("tools", "groups", "sources"):
            reply = await self.client.options(f"/admin/v1/{resource}/example", headers=ADMIN)
            self.assertEqual(reply.status_code, 405)
            methods = {"GET", "HEAD", "PUT"}
            if resource == "tools":
                methods.update(("PATCH", "DELETE"))
            self.assertEqual(set(reply.headers["allow"].split(", ")), methods)

    @running
    async def test_out_of_range_schema_numbers_are_rejected_before_writes_and_previews(self):
        headers = {**ADMIN, "Content-Type": "application/json", "If-Match": '"00000000-0000-0000-0000-000000000001"'}
        body = b'{"input_schema":{"type":"object","maximum":1e-400}}'
        await self.rejected("PUT", "tools/00000000-0000-0000-0000-000000000012", headers, body, 422, "INVALID_CONFIG", "put.tools")
        await self.rejected("POST", "tools/00000000-0000-0000-0000-000000000012/move-preview", headers, body, 422,
                            "INVALID_CONFIG", "put.tools", dry_run=True)
        yaml = b'tools: {private_key: {input_schema: {type: object, maximum: 1e-400}}}'
        await self.rejected("POST", "import", {**ADMIN, "Content-Type": "application/yaml"}, yaml, 422,
                            "INVALID_CONFIG", "import", dry_run=True)

    @running
    async def test_unreadable_imports_count_as_one_batch(self):
        headers = {**ADMIN, "Content-Type": "application/yaml", "X-Preview-Token": "private_token"}
        await self.rejected("POST", "import", headers, b"private_body: \xff", 400,
                            "INVALID_BODY", "import", dry_run=True)
        await self.rejected("POST", "import?dry_run=false", headers, b"private_body: " + b"x" * MAX_CONFIG_BYTES,
                            413, "BODY_TOO_LARGE", "import")

    @running
    async def test_non_database_preview_checks_the_whole_payload_before_success(self):
        self.app.state.store.import_config = AsyncMock(return_value={
            "created": 2, "updated": 0, "skipped": 0, "dry_run": True, "will_enable": ["a"] * 40,
        })
        self.app.state.max_response = 128
        with self.assertLogs("kora_mcp") as logs:
            res = await self.client.post("/admin/v1/import", headers={**ADMIN, "Content-Type": "application/yaml"},
                                         content="groups: {a: {enabled: true}, b: {enabled: true}}")
        self.assertEqual(res.status_code, 413)
        entry, = [line for line in logs.output if "registration=import " in line]
        self.assertIn("created=0 updated=0 skipped=0 failed=2 failure=CATALOG_TOO_LARGE", entry)

    def test_exception_after_complete_clears_success_counts(self):
        with self.assertLogs("kora_mcp") as logs, self.assertRaises(GatewayError):
            with Registration("import", submitted=3, dry_run=True) as audit:
                audit.complete({"created": 1, "updated": 1, "skipped": 1})
                raise GatewayError(413, "CATALOG_TOO_LARGE", "private_body")
        self.assertIn("created=0 updated=0 skipped=0 failed=3 failure=CATALOG_TOO_LARGE", logs.output[0])
        self.assertNotIn("private_body", logs.output[0])

    @running
    async def test_agent_credentials_do_not_count_as_a_registration(self):
        await self.rejected("PUT", "groups/private_key", {**CLIENT, "Content-Type": "application/json"},
                            b'{"private_body":', 404, "NOT_FOUND", None)
