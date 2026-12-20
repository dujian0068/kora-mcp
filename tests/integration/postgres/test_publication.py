"""Isolated registry fixtures for F08, F12, I01 and I02."""

import json
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import httpx
import psycopg
from psycopg.types.json import Jsonb

from kora_mcp import local
from kora_mcp.core import numbers
from kora_mcp.local import registry
from tests.support.integrations import IntegrationCase, running_gateway
from tests.support.management import ADMIN, TEST_DSN, tool_path


def operation(name, minimum=1, maximum=2):
    result = {
        "type": "object",
        "required": ["ok"],
        "minProperties": minimum,
        "maxProperties": maximum,
        "properties": {"ok": {"type": "boolean"}},
    }
    return {
        "get": {
            "operationId": name,
            "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": result}}}},
        }
    }


class PublicationTests(IntegrationCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.calls = []

        def dispatch(request):
            self.calls.append(request.method)
            return httpx.Response(200, json={"ok": True})

        self.configure(dispatch, TEST_API_URL="https://sample.invalid", MCP_SOURCE_REFS="TEST_API_URL")

    async def stored(self, *, invalid_output=False):
        # Simulate a record left by a previous writer. Never use a deployment database.
        invalid = {"type": "object", "properties": {"amount": {"type": "unknown-type"}}}
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute(
                """UPDATE kora_mcp.tool SET enabled=true, input_schema=%s,
                output_schema=%s WHERE name=%s""",
                (
                    Jsonb({"type": "object"} if invalid_output else invalid),
                    Jsonb(invalid) if invalid_output else None,
                    self.remote,
                ),
            )

    async def preview(self, paths):
        doc = {"openapi": "3.1.0", "info": {"title": "Fixture", "version": "1"}, "paths": paths}
        payload = {"source_key": self.source, "group_name": self.group, "document": doc}
        response = await self.client.post(
            "/admin/v1/openapi/preview",
            content=numbers.dumps(payload).encode(),
            headers={**ADMIN, "Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return numbers.loads(response.content)

    @running_gateway
    async def test_invalid_schema_isolated_on_selection(self):
        await self.stored()
        published = await self.selection(self.active, self.remote, "server_status")
        self.assertEqual(list(published), [self.active])
        self.assertEqual(self.calls, [])

    @running_gateway
    async def test_invalid_input_schema_stops_before_upstream(self):
        await self.stored()
        result = await self.rpc("tools/call", {"name": self.remote, "arguments": {}})
        self.assertEqual(self.calls, [], result)
        self.assertEqual(result["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    @running_gateway
    async def test_invalid_output_schema_stops_before_upstream(self):
        await self.stored(invalid_output=True)
        result = await self.rpc("tools/call", {"name": self.remote, "arguments": {}})
        self.assertEqual(self.calls, [], result)
        self.assertEqual(result["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    @running_gateway
    async def test_new_bad_schema_refused_on_publish(self):
        record = await self.client.get(await tool_path(self.remote), headers=ADMIN)
        body = record.json()["config"]
        body["input_schema"]["properties"] = {"amount": {"type": "unknown-type"}}
        headers = {
            **ADMIN,
            "If-Match": record.headers["etag"],
            "If-Source-Match": record.json()["source_etag"],
        }
        saved = await self.client.put(await tool_path(self.remote), headers=headers, json=body)
        self.assertEqual(saved.status_code, 422)
        self.assertEqual(self.calls, [])

    @running_gateway
    async def test_preview_works_with_ordinary_integer_bounds(self):
        preview = await self.preview({"/sample": operation(self.remote, 1, 2)})
        self.assertEqual(preview["issues"], [])
        self.assertEqual(len(preview["items"]), 1)

    @running_gateway
    async def test_preview_accepts_equivalent_decimal_min_properties(self):
        preview = await self.preview({"/sample": operation(self.remote, Decimal("1.0"), 2)})
        self.assertEqual(preview["issues"], [])
        self.assertEqual(preview["items"][0]["config"]["output_schema"]["minProperties"], 1)

    @running_gateway
    async def test_preview_accepts_equivalent_exponent_max_properties(self):
        body = {
            "source_key": self.source,
            "group_name": self.group,
            "document": {"openapi": "3.1.0", "paths": {"/sample": operation(self.remote, 1, "BOUND")}},
        }
        raw = json.dumps(body).replace('"BOUND"', "2e0")
        reply = await self.client.post(
            "/admin/v1/openapi/preview",
            content=raw.encode(),
            headers={**ADMIN, "Content-Type": "application/json"},
        )
        self.assertEqual(reply.status_code, 200)
        preview = reply.json()
        self.assertEqual(preview["issues"], [])
        self.assertEqual(preview["items"][0]["config"]["output_schema"]["maxProperties"], 2)

    @running_gateway
    async def test_nonintegral_bound_rejected_but_neighbor_preserved(self):
        preview = await self.preview(
            {"/sample": operation(self.remote, 1, Decimal("1.5")), "/other": operation(self.other_remote)}
        )
        self.assertEqual(len(preview["issues"]), 1)
        self.assertEqual([i["name"] for i in preview["items"]], [self.other_remote])

    async def store_unreadable_record(self):
        async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
            await conn.execute(
                """UPDATE kora_mcp.tool SET
                input_schema='{"type":"object","properties":{"p":{"type":"number","minimum":1e-400}}}'::jsonb
                WHERE name=%s""",
                (self.remote,),
            )

    @running_gateway
    async def test_one_unreadable_old_record_does_not_hide_healthy_preview(self):
        await self.store_unreadable_record()
        healthy = self.other_remote + "_new"
        preview = await self.preview({"/example": operation(self.remote), "/other": operation(healthy)})
        self.assertEqual(preview["issues"], [])
        candidate = next(item for item in preview["items"] if item["name"] == healthy)
        self.assertEqual(candidate["status"], "new")
        self.assertNotIn("etag", candidate)
        existing = next(item for item in preview["items"] if item["name"] == self.remote)
        self.assertEqual(existing["status"], "conflict")
        self.assertNotIn("etag", existing)
        self.assertEqual(self.calls, [])

    @running_gateway
    async def test_registration_cannot_advertise_a_known_write_as_read_only(self):
        with patch.dict(registry._handlers):

            @local.tool(
                name="write_fixture",
                handler="review.writer",
                description="test only",
                side_effects=True,
                group=self.group,
            )
            def write_fixture() -> str:
                return numbers.dumps({"ok": True})

            config = local.discover()["tools"]["write_fixture"] | {"enabled": True, "side_effects": False}
            alias = self.remote + "_write"
            self.data["tools"][alias] = config
            saved = await self.client.post(
                "/admin/v1/tools", json={"name": alias, "config": config}, headers=ADMIN
            )
            self.assertEqual(saved.status_code, 422, saved.text)
            self.assertEqual(await self.selection(alias), {})

    @running_gateway
    async def test_drifted_write_handler_hidden_until_explicit_repair(self):
        invoked = []
        alias = self.remote + "_write"
        with patch.dict(registry._handlers):

            @local.tool(
                name="write_fixture",
                handler="review.writer",
                description="write",
                side_effects=True,
                group=self.group,
            )
            def write_fixture() -> str:
                invoked.append("write")
                return numbers.dumps({"ok": True})

            config = local.discover()["tools"]["write_fixture"] | {"enabled": True}
            self.data["tools"][alias] = config
            saved = await self.client.post("/admin/v1/tools", headers=ADMIN, json={"name": alias, "config": config})
            path = "/admin/v1/tools/" + saved.json()["id"]
            self.assertEqual(saved.status_code, 201, saved.text)
            tag = saved.headers["etag"]
            downgrade = await self.client.put(
                path, headers={**ADMIN, "If-Match": tag}, json=config | {"side_effects": False}
            )
            self.assertEqual(downgrade.status_code, 422)
            self.assertEqual(await self.selection(alias), {})
            await self.invoke(alias, {}, failure="TOOL_UNAVAILABLE")

            with self.assertRaises(psycopg.errors.CheckViolation):
                async with await psycopg.AsyncConnection.connect(TEST_DSN) as conn:
                    await conn.execute("UPDATE kora_mcp.tool SET side_effects=false WHERE name=%s", (alias,))

            # Simulate a read handler becoming a writer in a later plug-in deployment.
            handler = registry._handlers["review.writer"]
            registry._handlers["review.writer"] = replace(handler, side_effects=False)
            alias += "_legacy"
            config = config | {"side_effects": False}
            self.data["tools"][alias] = config
            saved = await self.client.post("/admin/v1/tools", headers=ADMIN, json={"name": alias, "config": config})
            path = "/admin/v1/tools/" + saved.json()["id"]
            self.assertEqual(saved.status_code, 201)
            registry._handlers["review.writer"] = handler

            self.assertEqual(list(await self.selection(alias, self.active)), [self.active])
            await self.invoke(alias, {}, failure="TOOL_UNAVAILABLE")
            self.assertEqual(invoked, [])
            detail = await self.client.get(path, headers=ADMIN)
            stop = await self.client.patch(
                path, headers={**ADMIN, "If-Match": detail.headers["etag"]}, json={"enabled": False}
            )
            self.assertEqual(stop.status_code, 200, stop.text)
            # Restoring the original declaration permits enabling the old ID again.
            registry._handlers["review.writer"] = replace(handler, side_effects=False)
            fixed = await self.client.put(
                path, headers={**ADMIN, "If-Match": stop.headers["etag"]}, json=config
            )
            self.assertEqual(fixed.status_code, 200, fixed.text)
            self.assertEqual(await self.invoke(alias, {}), {"ok": True})
            self.assertEqual(invoked, ["write"])

    @running_gateway
    async def test_published_read_only_handler_cannot_be_changed_to_write(self):
        path = await tool_path(self.active)
        record = await self.client.get(path, headers=ADMIN)
        data = record.json()["config"] | {"side_effects": True}
        changed = await self.client.put(
            path, headers={**ADMIN, "If-Match": record.headers["etag"]}, json=data
        )
        self.assertEqual(changed.status_code, 422)
        item = (await self.selection(self.active))[self.active]
        self.assertTrue(item["annotations"]["readOnlyHint"])
        self.assertEqual((await self.invoke(self.active, {"expression": "2+3"}))["value"], "5.000000")

    @running_gateway
    async def test_bad_output_schema_can_be_stopped_and_repaired(self):
        await self.stored(invalid_output=True)
        self.assertEqual(await self.selection(self.remote), {})
        path = await tool_path(self.remote)
        detail = await self.client.get(path, headers=ADMIN)
        source = detail.json()["source_etag"]
        tag = await self.switch(self.remote, False, detail.headers["etag"], source)
        headers = {**ADMIN, "If-Match": tag, "If-Source-Match": source}
        denied = await self.client.patch(path, headers=headers, json={"enabled": True})
        self.assertEqual(denied.status_code, 422)
        self.assertEqual(self.calls, [])
        repaired = await self.client.put(
            path, headers=headers, json=self.data["tools"][self.remote] | {"enabled": True}
        )
        self.assertEqual(repaired.status_code, 200, repaired.text)
        self.assertIn(self.remote, await self.selection(self.remote))
        self.assertEqual(await self.invoke(self.remote, {}), {"ok": True})
        self.assertEqual(self.calls, ["GET"])

    @running_gateway
    async def test_invalid_record_still_counts_against_preview_budget(self):
        await self.store_unreadable_record()
        with patch("kora_mcp_store.records.read_budget", return_value=1):
            response = await self.client.post(
                "/admin/v1/openapi/preview",
                headers=ADMIN,
                json={
                    "source_key": self.source,
                    "group_name": self.group,
                    "document": {"openapi": "3.1.0", "paths": {"/example": operation(self.remote)}},
                },
            )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["code"], "CATALOG_TOO_LARGE")

    @running_gateway
    async def test_projected_write_only_field_handles_integral_decimals_and_invalid_bounds(self):
        for minimum, maximum, valid in (
            (Decimal("1.00"), Decimal("2.0"), True),
            (True, 2, False),
            (0, False, False),
            (-1, 2, False),
            (0, -1, False),
            (0, Decimal("0.0000000000000000001"), False),
            (Decimal("1.0000000000000000001"), 2, False),
            (2, 2, False),
        ):
            with self.subTest(minimum=minimum, maximum=maximum):
                op = operation(self.remote, minimum, maximum)
                schema = op["get"]["responses"]["200"]["content"]["application/json"]["schema"]
                schema["properties"]["password"] = {"type": "string", "writeOnly": True}
                schema["required"].append("password")
                result = await self.preview({"/example": op})
                self.assertEqual(bool(result["items"]), valid, result)
                self.assertEqual(bool(result["issues"]), not valid)
                if valid:
                    output = result["items"][0]["config"]["output_schema"]
                    self.assertEqual(output["required"], ["ok"])
                    self.assertNotIn("password", output["properties"])
