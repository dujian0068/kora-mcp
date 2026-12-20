"""A console test uses the reviewed registry row and the normal execution policy."""

import os
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import httpx
import yaml
from jsonschema import Draft202012Validator

from kora_mcp import adapters
from kora_mcp_server.app import create_app
from tests.support import PROJECT_ROOT
from tests.support.gateway import ADMIN, CLIENT, RPC, running
from tests.support.management import TEST_DSN, ManagementCase, tool_path


class ConsoleCalls(ManagementCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.dict(os.environ, MCP_DATABASE_URL=TEST_DSN, MCP_ADMIN_TOKEN="deployer",
                                    MCP_SOURCE_REFS="TEST_API_URL", TEST_API_URL="https://example.org"))
        self.app = create_app("127.0.0.1", "agent")
        await self.app.state.store.open()
        self.addAsyncCleanup(self.app.state.store.close)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765"))
        self.data["tools"][self.remote].update(enabled=True)
        self.data["tools"][self.other_remote].update(enabled=True, side_effects=True)
        await self.app.state.store.import_config(self.data)
        self.url, self.headers = await self.review(self.active)
        self.body = {"arguments": {"expression": "0.1+0.2", "precision": 2}}

    async def review(self, name):
        path = await tool_path(name)
        detail = await self.client.get(path, headers=ADMIN)
        detail.raise_for_status()
        headers = {**ADMIN, "If-Match": detail.headers["etag"]}
        if "source_etag" in detail.json():
            headers["If-Source-Match"] = detail.json()["source_etag"]
        return path + "/test", headers

    @running
    async def test_result_matches_mcp_and_reports_failures_without_logging_values(self):
        rpc = await self.client.post("/mcp", headers=RPC, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": self.active, **self.body}})
        with self.assertLogs("kora_mcp", level="INFO") as log:
            res = await self.client.post(self.url, headers=self.headers, json=self.body)
            invalid = await self.client.post(self.url, headers=self.headers, json={"arguments": {"expression": "oops"}})
        self.assertNotIn("oops", str(log.output))
        self.assertIn("method=tools/test", str(log.output))
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        spec = yaml.safe_load((PROJECT_ROOT / "docs/api/admin.tools.openapi.yaml").read_text())
        contract = spec["paths"]["/tools/{id}/test"]["post"]
        for entry, payload in ((contract["requestBody"], self.body), (contract["responses"]["200"], data),
                               (contract["responses"]["200"], invalid.json())):
            schema = entry["content"]["application/json"]["schema"]
            Draft202012Validator({"components": spec["components"], **schema}).validate(payload)
        self.assertNotIn("diagnostic", data)
        self.assertEqual(invalid.json()["diagnostic"]["stage"], "local")
        failed = await self.client.get("/admin/v1/tool-failures", headers=ADMIN)
        schema = spec["paths"]["/tool-failures"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        Draft202012Validator({"components": spec["components"], **schema}).validate(failed.json())
        record, = failed.json()["items"]
        self.assertEqual(record["request_id"], invalid.headers["x-request-id"])
        self.assertEqual(record["method"], "tools/test")
        self.assertEqual(record["cause"], invalid.json()["diagnostic"]["cause"])
        self.assertIn("表达式", record["summary"])
        self.assertNotIn("oops", failed.text)
        self.assertEqual((await self.client.get("/admin/v1/tool-failures", headers=CLIENT)).status_code, 404)
        self.assertEqual(data["request_id"], res.headers["x-request-id"])
        self.assertEqual(res.headers["cache-control"], "no-store")
        self.assertGreaterEqual(data["elapsed_ms"], 0)
        self.assertFalse(data["result"]["isError"])
        self.assertEqual(data["result"]["content"], rpc.json()["result"]["content"])
        self.assertIn("0.30", data["result"]["content"][0]["text"])
        self.assertTrue(invalid.json()["result"]["isError"])

    @running
    async def test_reject_unreviewed_inactive_or_malformed_calls_before_dispatch(self):
        inactive, off = await self.review(self.disabled)
        write, unsafe = await self.review(self.other_remote)
        stale = {**self.headers, "If-Match": f'"{uuid4()}"'}
        with patch.object(adapters, "execute") as execute:
            for path, headers, body, status in [
                (self.url, {}, self.body, 401), (self.url, CLIENT, self.body, 404),
                (self.url, ADMIN, self.body, 428), (self.url, stale, self.body, 412),
                (self.url, self.headers | {"Origin": "https://other.example"}, self.body, 403),
                (self.url, self.headers, {"arguments": []}, 400),
                (self.url, self.headers, dict(self.body, target={"remote_name": "other"}), 400),
                (inactive, off, self.body, 409), (write, unsafe, self.body, 409),
                (self.url + "?enabled=true", self.headers, self.body, 400),
            ]:
                with self.subTest(path=path, status=status):
                    res = await self.client.post(path, headers=headers, json=body)
                    self.assertEqual(res.status_code, status, res.text)
            group = await self.client.get(self.group_path, headers=ADMIN)
            stopped = await self.client.put(self.group_path, headers={**ADMIN, "If-Match": group.headers["etag"]},
                                            json={"enabled": False})
            self.assertEqual(stopped.status_code, 200, stopped.text)
            res = await self.client.post(self.url, headers=self.headers, json=self.body)
            self.assertEqual(res.status_code, 409)
            execute.assert_not_awaited()

    @running
    async def test_remote_source_condition_and_exact_json(self):
        url, headers = await self.review(self.remote)
        raw = b'{"arguments":{"amount":0.1000000000000000001,"ids":[900719925474099333]}}'
        headers["Content-Type"] = "application/json"
        with patch.object(adapters, "execute", return_value='{"value":0.1234567890123456789}') as execute:
            missing = {k: v for k, v in headers.items() if k != "If-Source-Match"}
            self.assertEqual((await self.client.post(url, headers=missing, content=raw)).status_code, 428)
            with patch.dict(os.environ, TEST_API_URL="https://other.example"):
                self.assertEqual((await self.client.post(url, headers=headers, content=raw)).status_code, 412)
            execute.assert_not_awaited()
            res = await self.client.post(url, headers=headers, content=raw)
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(execute.await_args.args[1], {"amount": Decimal("0.1000000000000000001"),
                                                        "ids": [900719925474099333]})
            self.assertEqual(res.json()["result"]["content"][0]["text"], execute.return_value)

    @running
    async def test_timeout_and_internal_error_do_not_leak_or_retry(self):
        for error, status, code in [(TimeoutError(), 200, "TIMEOUT"), (RuntimeError("private-test"), 500, "INTERNAL_ERROR")]:
            with patch.object(adapters, "execute", side_effect=error) as execute:
                res = await self.client.post(self.url, headers=self.headers, json=self.body)
                self.assertEqual(res.status_code, status)
                self.assertIn(code, res.text)
                self.assertNotIn("private-test", res.text)
                execute.assert_awaited_once()
