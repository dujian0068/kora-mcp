"""A16 and A17. Import one approved endpoint, then use its persisted mapping."""

import json
from decimal import Decimal

import httpx

from kora_mcp.core import numbers
from tests.support import PROJECT_ROOT
from tests.support.integrations import IntegrationCase, running_gateway
from tests.support.management import ADMIN, tool_path


class OrderImportTests(IntegrationCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.calls = []

        def dispatch(request):
            self.calls.append(request)
            if "bad" in request.url.path:
                return httpx.Response(422)
            return httpx.Response(200, json={"order_id": "A100", "status": "sent", "private": 42})

        self.key = self.source + "_orders"
        self.name = self.remote + "_query"
        source = {"kind": "http", "endpoint_ref": "env:ORDER_URL", "secret_ref": "env:ORDER_TOKEN"}
        self.configure(dispatch, MCP_SOURCE_BINDINGS=json.dumps({self.key: source}),
                       ORDER_URL="https://order.invalid", ORDER_TOKEN="order-service-credential")
        self.order_source = source
        self.spec = json.loads((PROJECT_ROOT / "examples/orders.openapi.json").read_text(encoding="utf-8"))
        self.spec["servers"] = [{"url": "https://ignored.invalid"}]
        self.sel = {"path": "/orders/{order_id}", "method": "GET", "name": self.name, "group_name": self.group}

    async def preview(self, **selection):
        payload = {"document": self.spec, "source_key": self.key, **selection}
        result = await self.client.post("/admin/v1/openapi/preview", content=numbers.dumps(payload).encode(),
                                        headers={**ADMIN, "Content-Type": "application/json"})
        self.assertEqual(result.status_code, 200, result.text)
        page = numbers.loads(result.content)
        self.assertEqual(page["source_etag"], self.tag)
        return page["items"]

    @running_gateway
    async def test_select_rename_reimport_diff_and_stale_write(self):
        self.tag = await self.source_record(self.key, self.order_source)
        both = await self.preview(group_name=self.group)
        self.assertEqual([op["method"] for op in both], ["GET", "POST"])
        self.assertTrue(both[1]["config"]["side_effects"])
        item, = await self.preview(operations=[self.sel])
        self.assertEqual((item["name"], item["status"], item["config"]["enabled"]), (self.name, "new", False))
        self.assertEqual(await self.selection(self.name), {})
        tag = await self.register(self.name, item["config"], self.tag)
        existing, = await self.preview(operations=[self.sel])
        self.assertEqual((existing["etag"], existing["changes"], existing["status"]), (tag, [], "existing"))
        conflict, = await self.preview(operations=[dict(self.sel, name=self.active)])
        self.assertEqual(conflict["status"], "conflict")
        self.assertNotIn("etag", conflict)
        other, = await self.preview(operations=[dict(self.sel, path="/orders", method="POST")])
        self.assertEqual(other["status"], "conflict")
        self.spec["paths"][self.sel["path"]]["get"]["parameters"][0]["required"] = True
        changed, = await self.preview(operations=[self.sel])
        self.assertIn("input_schema.required", changed["changes"])
        await self.switch(self.name, True, tag, self.tag)
        stale = await self.client.put(await tool_path(self.name), json=changed["config"],
            headers={**ADMIN, "If-Match": changed["etag"], "If-Source-Match": self.tag})
        self.assertEqual(stale.status_code, 412)
        results = await self.client.get("/admin/v1/tools", headers=ADMIN, params={"source_key": self.key})
        self.assertEqual([row["name"] for row in results.json()["items"]], [self.name])
        self.assertEqual(self.calls, [])
        self.assertEqual((await self.selection(self.name))[self.name]["inputSchema"]["required"], ["order_id"])
        await self.invoke(self.name, {"order_id": "A100"})
        updated, = await self.preview(operations=[self.sel])
        self.assertTrue(updated["current_enabled"])
        saved = await self.client.put(await tool_path(self.name), json=updated["config"],
            headers={**ADMIN, "If-Match": updated["etag"], "If-Source-Match": self.tag})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(await self.selection(self.name), {})
        self.assertIn("lang", saved.json()["config"]["input_schema"]["required"])

    @running_gateway
    async def test_optional_body_omission_and_reimport_required_change(self):
        self.tag = await self.source_record(self.key, self.order_source)
        post = self.spec["paths"]["/orders"]["post"]
        post["parameters"] = [{"in": "query", "name": "lang", "schema": {"type": "string"}}]
        post["requestBody"].pop("required")
        operation = dict(self.sel, method="POST", path="/orders")
        item, = await self.preview(operations=[operation])
        # This simulated POST is read-only. The imported default is conservative.
        self.assertTrue(item["config"]["side_effects"])
        tag = await self.register(self.name, dict(item["config"], side_effects=False), self.tag)
        await self.switch(self.name, True, tag, self.tag)
        schema = (await self.selection(self.name))[self.name]["inputSchema"]
        self.assertEqual(schema["then"]["required"], ["sku", "quantity"])
        self.assertNotIn("required", schema)
        await self.invoke(self.name, {"lang": "zh"})
        request, = self.calls
        self.assertEqual(str(request.url), "https://order.invalid/orders?lang=zh")
        self.assertEqual(request.content, b"")
        self.assertNotIn("Content-Type", request.headers)
        await self.invoke(self.name, {"sku": "A100"}, failure="INVALID_ARGUMENT")
        self.assertEqual(len(self.calls), 1)
        supplied = {"sku": "A100", "quantity": 2}
        await self.invoke(self.name, supplied)
        self.assertEqual(json.loads(self.calls[-1].content), supplied)
        self.assertEqual(self.calls[-1].headers["content-type"], "application/json")
        post["requestBody"]["required"] = True
        changed, = await self.preview(operations=[operation])
        self.assertIn("target.body_required", changed["changes"])
        self.assertIn("input_schema.required", changed["changes"])
        self.assertEqual(changed["config"]["input_schema"]["required"], ["sku", "quantity"])

    @running_gateway
    async def test_declared_decimal_multiple_survives_registration_and_runtime_validation(self):
        replies = iter((b'{"amount":0.29}', b'{"amount":0.291}', b'{"amount":0.2900000000000000001}'))
        self.configure(lambda request: httpx.Response(200, content=next(replies)))
        self.tag = await self.source_record(self.key, self.order_source)
        self.spec["components"]["responses"]["Order"]["content"]["application/json"]["schema"] = {
            "type": "object", "required": ["amount"],
            "properties": {"amount": {"type": "number", "multipleOf": Decimal("0.01")}},
        }
        item, = await self.preview(operations=[self.sel])
        await self.register(self.name, dict(item["config"], enabled=True), self.tag)
        args = {"order_id": "A100"}
        self.assertEqual(await self.invoke(self.name, args), {"amount": Decimal("0.29")})
        for _ in range(2):
            await self.invoke(self.name, args, failure="OUTPUT_INVALID")

    @running_gateway
    async def test_multiple_response_types_request_the_selected_json_representation(self):
        def negotiate(request):
            self.calls.append(request)
            if request.headers["Accept"] == "application/json":
                return httpx.Response(200, json={"order_id": "A100", "status": "sent", "internal": "unused"})
            return httpx.Response(200, text="sent")

        self.configure(negotiate)
        self.tag = await self.source_record(self.key, self.order_source)
        response = self.spec["components"]["responses"]["Order"]
        response["content"] = {"text/plain": {"schema": {"type": "string"}}, **response["content"]}
        item, = await self.preview(operations=[self.sel])
        await self.register(self.name, dict(item["config"], enabled=True), self.tag)
        result = await self.invoke(self.name, {"order_id": "A100", "Accept": "text/plain"})
        self.assertEqual(result, {"order_id": "A100", "status": "sent"})
        request, = self.calls
        self.assertEqual(request.headers.get_list("Accept"), ["application/json"])

    @running_gateway
    async def test_empty_post_success_is_status_specific_and_reimport_restores_required_json(self):
        replies = iter([httpx.Response(201, headers={"Location": "/orders/A100"}), httpx.Response(202),
                        httpx.Response(201, json={"order_id": "A101"}), httpx.Response(200),
                        httpx.Response(201, text="not JSON"), httpx.Response(201)])

        def post(request):
            self.calls.append(request)
            return next(replies)

        self.configure(post)
        self.tag = await self.source_record(self.key, self.order_source)
        operation = dict(self.sel, method="POST", path="/orders")
        definition = self.spec["paths"]["/orders"]["post"]
        original = definition["responses"]
        definition["responses"] = {"201": {"description": "created"}, "202": {"description": "queued"}}
        item, = await self.preview(operations=[operation])
        self.assertEqual(item["config"]["target"]["empty_response_statuses"], [201, 202])
        # This simulated POST is read-only. The imported default is conservative.
        self.assertTrue(item["config"]["side_effects"])
        tag = await self.register(self.name, dict(item["config"], enabled=True, side_effects=False), self.tag)
        args = {"sku": "A100", "quantity": 1}
        for expected in ({}, {}, {"order_id": "A101"}):
            self.assertEqual(await self.invoke(self.name, args), expected)
        for _ in range(2):
            await self.invoke(self.name, args, failure="OUTPUT_INVALID")

        definition["responses"] = original
        changed, = await self.preview(operations=[operation])
        self.assertIn("target.empty_response_statuses", changed["changes"])
        self.assertEqual(changed["config"]["target"]["empty_response_statuses"], [])
        saved = await self.client.put(await tool_path(self.name), json=dict(changed["config"], enabled=True, side_effects=False),
            headers={**ADMIN, "If-Match": tag, "If-Source-Match": self.tag})
        self.assertEqual(saved.status_code, 200, saved.text)
        await self.invoke(self.name, args, failure="OUTPUT_INVALID")
        self.assertEqual([req.method for req in self.calls], ["POST"] * 6)

    @running_gateway
    async def test_approved_order_mapping_and_stopped_calls(self):
        self.tag = await self.source_record(self.key, self.order_source)
        item, = await self.preview(operations=[self.sel])
        tag = await self.register(self.name, item["config"], self.tag)
        args = {"order_id": "A100", "lang": "zh", "X-Locale": "zh-CN", "Authorization": "ignored"}
        await self.invoke(self.name, args, failure="TOOL_UNAVAILABLE")
        tag = await self.switch(self.name, True, tag, self.tag)
        await self.invoke(self.name, {}, failure="INVALID_ARGUMENT")
        self.assertFalse(self.calls)
        self.assertEqual(await self.invoke(self.name, args), {"order_id": "A100", "status": "sent"})
        request, = self.calls
        self.assertEqual((request.method, str(request.url)), ("GET", "https://order.invalid/orders/A100?lang=zh"))
        self.assertEqual(request.headers["Authorization"], "Bearer order-service-credential")
        self.assertEqual(request.headers["X-Locale"], "zh-CN")
        await self.invoke(self.name, {"order_id": "bad"}, failure="UPSTREAM_ERROR")
        self.assertEqual(len(self.calls), 2)
        tag = await self.switch(self.name, False, tag, self.tag)
        await self.invoke(self.name, args, failure="TOOL_UNAVAILABLE")
        self.assertEqual(await self.selection(self.name), {})
        self.assertEqual(len(self.calls), 2)
        await self.switch(self.name, True, tag, self.tag)
        await self.invoke(self.name, args)
        self.assertEqual(len(self.calls), 3)
