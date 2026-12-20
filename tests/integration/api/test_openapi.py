"""Admin-only offline previews with real HTTP ingress and a read-only registry double."""

import json
import unittest
from copy import deepcopy
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from kora_mcp.core.errors import GatewayError
from kora_mcp.openapi import convert
from kora_mcp_server.app import create_app
from tests.support import PROJECT_ROOT
from tests.support.gateway import ADMIN, CLIENT, offline_environment, running

PREVIEW = "/admin/v1/openapi/preview"
ORDER = "/orders/{order_id}"
GET = {"method": "GET", "path": ORDER, "group_name": "orders", "name": "fetch_one"}
POST = {"method": "POST", "path": "/orders", "group_name": "sales", "name": "place"}


class OpenAPIPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        self.app = create_app("127.0.0.1", "agent")
        self.store = self.app.state.store
        self.doc = json.loads((PROJECT_ROOT / "examples/orders.openapi.json").read_text(encoding="utf-8"))
        self.body = {"source_key": "orders_api", "document": self.doc, "group_name": "orders"}
        self.source_tag = str(uuid4())
        self.known = {}

        async def read(resource, key):
            self.assertEqual(resource, "sources")
            if key == "missing":
                raise GatewayError(404, "NOT_FOUND", "来源尚未登记。")
            kind = "mcp" if key == "shipping" else "http"
            return {"kind": kind, "endpoint_ref": "env:PRIVATE_ENDPOINT"}, self.source_tag

        async def preview_records(groups, names):
            return groups & {"orders", "sales"}, {k: self.known[k] for k in names if k in self.known}

        self.store.get = AsyncMock(side_effect=read)
        self.store.preview_records = AsyncMock(side_effect=preview_records)
        self.store.put = AsyncMock()
        self.store.import_config = AsyncMock()
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://localhost", headers=ADMIN))

    async def asyncTearDown(self):
        self.store.put.assert_not_awaited()
        self.store.import_config.assert_not_awaited()

    async def page(self, body=None, *, status=200, **params):
        response = await self.client.post(PREVIEW, json=self.body if body is None else body, params=params)
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotIn("PRIVATE_ENDPOINT", response.text)
        return response.json()

    def selected(self, *operations):
        return {"source_key": "orders_api", "document": self.doc, "operations": list(operations)}

    @running
    async def test_page_cursor_binds_document_path_order_selection_and_source_tag(self):
        first = await self.page(limit=1)
        self.assertEqual(first["source_etag"], f'"{self.source_tag}"')
        self.assertEqual(first["items"][0]["name"], "query_order")
        self.store.preview_records.assert_awaited_once_with({"orders"}, {"query_order"})
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        final = await self.page(cursor=cursor, limit=5)
        self.assertEqual(final["items"][0]["name"], "create_order")
        self.assertIsNone(final["next_cursor"])
        reordered = self.doc | {"paths": dict(reversed(self.doc["paths"].items()))}
        for changed in ({"document": reordered}, {"document": self.doc | {"info": {"title": "changed"}}},
                        {"source_key": "another"}, {"group_name": "sales"}):
            error = await self.page(self.body | changed, cursor=cursor, status=400)
            self.assertEqual(error["code"], "INVALID_REQUEST")
        self.source_tag = str(uuid4())
        await self.page(cursor=cursor, status=400)
        await self.page(cursor=cursor + "x", status=400)
        self.assertEqual(self.store.preview_records.await_count, 2)

    @running
    async def test_selected_operation_only_and_change_preview_preserve_stored_config(self):
        result = await self.page(self.selected(GET))
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual((item["name"], item["method"], item["status"]), ("fetch_one", "GET", "new"))
        self.store.preview_records.assert_awaited_once_with({"orders"}, {"fetch_one"})
        current, etag = item["config"], str(uuid4())
        self.known["fetch_one"] = current, etag
        same = (await self.page(self.selected(GET)))["items"][0]
        self.assertEqual((same["status"], same["changes"], same["etag"]), ("existing", [], f'"{etag}"'))
        current["enabled"] = True
        snapshot = deepcopy(current)
        self.doc["paths"][ORDER]["get"]["parameters"][0]["required"] = True
        updated = (await self.page(self.selected(GET | {"group_name": "sales"})))["items"][0]
        self.assertEqual(updated["current_group"], "orders")
        self.assertTrue(updated["current_enabled"])
        self.assertEqual(set(updated["changes"]), {"enabled", "group_name", "input_schema.required"})
        self.assertFalse(updated["config"]["enabled"])
        self.assertEqual(current, snapshot)

    @running
    async def test_conflicts_across_pages_and_existing_route_identity(self):
        body = self.selected(GET, POST | {"name": GET["name"]})
        first = await self.page(body, limit=1)
        last = await self.page(body, cursor=first["next_cursor"])
        for response in (first, last):
            self.assertEqual(response["items"][0]["status"], "conflict")
        item = first["items"][0]["config"]
        for changed in ({"source_key": "other"}, {"kind": "mcp"},
                        {"target": item["target"] | {"path": "/another"}},
                        {"target": item["target"] | {"method": "POST"}}):
            self.known["fetch_one"] = item | changed, str(uuid4())
            conflict = (await self.page(self.selected(GET)))["items"][0]
            self.assertEqual(conflict["status"], "conflict")
            self.assertNotIn("etag", conflict)

    @running
    async def test_unconvertible_sibling_with_same_public_name_does_not_cause_conflict(self):
        self.doc["paths"][ORDER]["get"]["operationId"] = "find_one"
        post = self.doc["paths"]["/orders"]["post"]
        post["operationId"] = "find.one"
        response = {"schema": {"type": "array"}}
        post["responses"] = {"200": {"content": {"application/json": response}}}
        for limit in (1, 2):
            result = await self.page(limit=limit)
            item, = result["items"]
            self.assertEqual((item["name"], item["status"]), ("find_one", "new"))
            if result["next_cursor"]:
                result = await self.page(cursor=result["next_cursor"])
            self.assertEqual(result["issues"][0]["path"], "/document/paths/~1orders/post")
        self.known["find_one"] = item["config"], str(uuid4())
        response["schema"] = {"type": "object", "required": ["id", "status"],
                              "properties": {"status": {"type": "string"}}}
        result = await self.page()
        self.assertEqual(result["items"][0]["status"], "existing")
        self.assertIn("投影", result["issues"][0]["message"])
        response["schema"]["properties"]["id"] = {"type": "string"}
        self.assertEqual((await self.page(limit=1))["items"][0]["status"], "conflict")

    @running
    async def test_collision_budget_limits_expansion_and_preserves_unrelated_operations(self):
        for index in range(210):
            self.doc["paths"][f"/bad-{index}"] = {"get": {"operationId": "query_order", "responses": {}}}
        with patch("kora_mcp_server.api.integrations.openapi.convert", wraps=convert) as expanded:
            result = await self.page(limit=2)
        self.assertEqual(expanded.call_count, 202)
        self.assertEqual([item["name"] for item in result["items"]], ["create_order"])
        self.assertIn("重名", result["issues"][0]["message"])
        selected = await self.page(self.selected(GET | {"name": "query_order"}))
        self.assertEqual(selected["items"][0]["status"], "new")
        self.doc["paths"]["/bad-0"]["get"]["responses"] = {"204": {}}
        with patch("kora_mcp_server.api.integrations.openapi.convert", wraps=convert) as expanded:
            result = await self.page(limit=2)
        self.assertEqual(expanded.call_count, 3)
        self.assertEqual(result["items"][0]["status"], "conflict")
        self.assertFalse(result["issues"])

    @running
    async def test_operation_issues_are_local_with_escaped_pointers_and_paging(self):
        path = "/broken~/path"
        self.doc["paths"][path] = {"patch": {"responses": {"200": {"$ref": "https://private.invalid"}}}}
        self.doc["paths"]["/bad"] = {"head": {}}
        self.doc["paths"]["/bad-item"] = {"$ref": "#/components/pathItems/missing"}
        response = await self.page()
        self.assertEqual({item["name"] for item in response["items"]}, {"query_order", "create_order"})
        self.assertEqual({issue["path"] for issue in response["issues"]}, {
            "/document/paths/~1broken~0~1path/patch", "/document/paths/~1bad/head", "/document/paths/~1bad-item"})
        self.assertNotIn("private.invalid", json.dumps(response))
        body = self.selected(GET | {"path": "/missing"}, POST)
        first = await self.page(body, limit=1)
        self.assertEqual(first["items"], [])
        self.assertEqual(first["issues"][0]["code"], "INVALID_OPENAPI")
        following = await self.page(body, cursor=first["next_cursor"])
        self.assertEqual(following["items"][0]["name"], "place")

    @running
    async def test_rejects_ambiguous_requests_and_invalid_sources_or_groups(self):
        for body in (None, {}, self.selected(), self.selected(GET, GET), self.selected(GET | {"method": "TRACE"}),
                     self.body | {"operations": [GET]}, self.body | {"document": []}, self.body | {"url": "x"},
                     self.body | {"operations": None}, self.selected(GET | {"name": "x.y"})):
            response = await self.client.post(PREVIEW, json=body)
            self.assertEqual(response.status_code, 400, response.text)
        for params in ({"dry_run": "true"}, {"limit": 0}, {"limit": 201}):
            await self.page(status=400, **params)
        await self.page(self.body | {"source_key": "shipping"}, status=400)
        await self.page(self.body | {"source_key": "missing"}, status=404)
        await self.page(self.body | {"group_name": "missing"}, status=404)
        await self.page(self.body | {"document": {"openapi": "2.0", "paths": {}}}, status=422)

    @running
    async def test_preview_requires_admin_and_ignores_document_servers(self):
        self.doc["servers"] = [{"url": "https://private.invalid"}]
        response = await self.client.post(PREVIEW, json=self.body, headers=CLIENT)
        self.assertEqual(response.status_code, 404)
        self.store.get.assert_not_awaited()
        result = await self.page()
        self.assertNotIn("private.invalid", json.dumps(result))
        self.assertTrue(all(item["config"]["source_key"] == "orders_api" for item in result["items"]))

    @running
    async def test_raw_yaml_and_json_duplicate_and_precision_checks(self):
        yaml = """openapi: 3.1.0
paths:
  /stock:
    get:
      operationId: stock
      responses:
        200: {description: ok}
"""
        result = await self.page(self.body | {"document": yaml})
        self.assertEqual(result["items"][0]["name"], "stock")
        self.assertNotIn("output_schema", result["items"][0]["config"])
        for raw in (yaml + "paths: {}\n", yaml + "x: 1e-400\n", yaml + "x: [&x {}, *x]\n",
                    '{"openapi":"3.1.0","paths":{},"paths":{}}'):
            result = await self.page(self.body | {"document": raw}, status=422)
            self.assertEqual(result["code"], "INVALID_OPENAPI")

    @running
    async def test_object_and_text_previews_keep_adjacent_limits_and_compare_by_decimal_value(self):
        schema = self.doc["components"]["responses"]["Order"]["content"]["application/json"]["schema"]
        schema.clear()
        schema.update(type="object", properties={"price": {"type": "number", "minimum": "N", "maximum": "M"}})

        async def preview(minimum, *, text=False):
            document = json.dumps(self.doc).replace('"N"', minimum).replace('"M"', '1.00e+23')
            raw = json.dumps(self.selected(GET) | {"document": "DOC"})
            body = raw.replace('"DOC"', json.dumps(document) if text else document)
            response = await self.client.post(PREVIEW, headers={"Content-Type": "application/json"}, content=body)
            self.assertEqual(response.status_code, 200, response.text)
            return json.loads(response.content, parse_float=Decimal)["items"][0]

        token = "1234567890.12345678900000000001"
        first = await preview(token)
        price = first["config"]["output_schema"]["properties"]["price"]
        self.assertEqual(price["minimum"], Decimal(token))
        price["maximum"] = 10**23  # PostgreSQL JSONB expands the exponent.
        self.known["fetch_one"] = first["config"], str(uuid4())
        self.assertEqual((await preview(token, text=True))["changes"], [])
        self.assertEqual((await preview(token + "1"))["changes"], ["output_schema.properties"])
        price["maximum"] = 99999999999999991611392
        self.assertEqual((await preview(token))["changes"], ["output_schema.properties"])

    @running
    async def test_page_and_complete_response_budgets_include_wrapper_and_cursor(self):
        response = await self.client.post(PREVIEW, params={"limit": 1}, json=self.body)
        self.assertEqual(response.status_code, 200)
        self.app.state.max_response = len(response.content) - 1
        self.assertEqual((await self.page(limit=1, status=413))["code"], "CATALOG_TOO_LARGE")
        self.app.state.max_response = len(response.content)
        await self.page(limit=1)
        self.app.state.max_response = 5
        self.store.preview_records.reset_mock()
        self.assertEqual((await self.page(status=413))["code"], "CATALOG_TOO_LARGE")
        self.store.preview_records.assert_not_awaited()
