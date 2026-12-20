"""Regression tests for requests crossing the ASGI and MCP SDK boundaries."""

import asyncio
import json
import logging
import os
import threading
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

import httpx
from mcp import types

from kora_mcp import adapters, local
from kora_mcp.core.errors import GatewayError
from kora_mcp.local import discover
from kora_mcp_server.api import protocol
from kora_mcp_server.api.transport import RESOLVE
from kora_mcp_server.app import create_app
from tests.support.gateway import (
    ADMIN,
    CLIENT,
    RPC,
    SELECT,
    mock_registry,
    offline_environment,
    selected_ids,
)


@asynccontextmanager
async def mounted_gateway(prefix="", *, admin="deployer", client="agent"):
    with offline_environment(MCP_ADMIN_TOKEN=admin):
        app = create_app("127.0.0.1", client)
        transport = httpx.ASGITransport(app=app, root_path=prefix)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=transport, base_url=f"http://127.0.0.1:8765{prefix}/",
        ) as http:
            yield app, http


def rpc(method, *, rid=7, **params):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


class MountTests(unittest.IsolatedAsyncioTestCase):
    async def test_management_auth_follows_routes_before_parsing_or_querying(self):
        for prefix in ("", "/services/gateway"):
            with self.subTest(prefix=prefix):
                async with mounted_gateway(prefix) as (app, http):
                    store = app.state.store
                    store.page = AsyncMock(return_value=([], None, None))
                    store.import_config = AsyncMock(return_value={
                        "created": 0, "updated": 0, "skipped": 0, "dry_run": True,
                    })
                    for method, url in (("GET", "tools"), ("PUT", "tools/math"),
                                        ("POST", "import"), ("POST", "sources/remote/discover")):
                        denied = await http.request(method, "admin/v1/" + url)
                        self.assertEqual(denied.status_code, 401)
                        self.assertEqual(denied.headers["www-authenticate"], "Bearer")
                    duplicate = await http.get("admin/v1/tools", headers=[
                        ("Authorization", "Bearer deployer"), ("Authorization", "Bearer agent"),
                    ])
                    self.assertEqual(duplicate.status_code, 401)
                    store.page.assert_not_awaited()
                    store.import_config.assert_not_awaited()

                    listing = await http.get("admin/v1/tools", headers=ADMIN)
                    self.assertEqual(listing.json(), {"items": [], "next_cursor": None})
                    store.page.assert_awaited_once()
                    imported = await http.post("admin/v1/import", content="groups: {math: {enabled: true}}",
                                               headers={**ADMIN, "Content-Type": "application/yaml"})
                    self.assertEqual(imported.status_code, 200)
                    args, kwargs = store.import_config.await_args
                    self.assertTrue(args[0]["groups"]["math"]["enabled"])
                    self.assertTrue(kwargs["dry_run"])
                    self.assertEqual((await http.get("healthz")).status_code, 200)
                    console = await http.get("admin/")
                    self.assertEqual(console.status_code, 200)
                    self.assertIn("frame-ancestors 'none'", console.headers["content-security-policy"])

    async def test_disabled_admin_rejects_even_if_client_token_is_optional(self):
        for prefix in ("", "/gateway"):
            async with mounted_gateway(prefix, admin="", client="") as (_, http):
                for headers in ({}, CLIENT, ADMIN):
                    denied = await http.get("admin/v1/groups", headers=headers)
                    self.assertEqual(denied.status_code, 401 if headers else 404)
                status = await http.post(RESOLVE, json=selected_ids(["server_status"]))
                self.assertEqual(status.status_code, 503)

    async def test_mount_respects_selection_group_origin_and_credentials(self):
        async with mounted_gateway("/gateway") as (app, http):
            store = app.state.store
            store.resolve = AsyncMock(return_value={})
            denied = await http.post(RESOLVE, headers=ADMIN, json=selected_ids(["calculator"]))
            self.assertEqual(denied.status_code, 401)
            response = await http.post(RESOLVE + "?group=math", headers=CLIENT, json=selected_ids(["calculator"]))
            self.assertEqual(response.status_code, 400)
            store.resolve.assert_not_awaited()
            store.resolve.reset_mock()
            selection = {**RPC, SELECT: "calculator"}
            listing = await http.post("mcp?group=math", headers=selection, json=rpc("tools/list"))
            self.assertEqual(listing.json()["result"]["tools"], [])
            store.resolve.assert_awaited_once_with(["calculator"], "math")
            call = await http.post("mcp", headers=selection, json=rpc("tools/call", name="server_status"))
            self.assertEqual(call.json()["error"]["data"]["code"], "TOOL_UNAVAILABLE")
            invalid = await http.post("mcp", headers={**RPC, SELECT: "a,a"}, json=rpc("tools/list"))
            self.assertEqual(invalid.status_code, 400)
            origin = await http.post("mcp", headers={**RPC, "Origin": "http://127.0.0.1:8765"},
                                     json=rpc("tools/list"))
            self.assertEqual(origin.status_code, 403)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_mounted_app_redacts_httpx_and_sdk_without_silencing_the_host(self):
        marker = "private-order-marker"
        row = {
            "kind": "http", "source_key": "orders", "timeout_ms": 2000,
            "source": {"kind": "http", "endpoint_ref": "env:ORDERS_URL"},
            "target": {"method": "GET", "path": "/orders/{id}", "path_params": {"id": "order_id"}},
        }
        async with mounted_gateway("/gateway") as (app, http):
            mock_registry(app.state.store, {"lookup": dict(row, side_effects=False)})
            with patch.dict(os.environ, MCP_SOURCE_REFS="ORDERS_URL", ORDERS_URL="https://orders.invalid"), \
                    self.assertLogs(level="DEBUG") as logs:
                for status in (200, 502):
                    transport = httpx.MockTransport(lambda req: httpx.Response(status, json={"ok": True}))
                    with patch.object(httpx, "AsyncHTTPTransport", return_value=transport):
                        reply = await http.post("mcp", headers=RPC, json=rpc(
                            "tools/call", name="lookup", arguments={"order_id": marker},
                        ))
                    self.assertEqual(reply.json()["result"]["isError"], status != 200)
                notice = await http.post("mcp", headers=RPC, json={
                    "jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": "p", "progress": 1, "message": marker},
                })
                self.assertEqual(notice.status_code, 202)
                logging.getLogger("httpx").info("host-logging-still-active")
                logging.getLogger("mcp.server.lowlevel.server").debug("host-debug-still-active")
            recorded = "\n".join(logs.output)
            self.assertNotIn(marker, recorded)
            self.assertNotIn("orders.invalid", recorded)
            self.assertIn("failure=UPSTREAM_ERROR", recorded)
            self.assertIn("host-logging-still-active", recorded)
            self.assertIn("host-debug-still-active", recorded)

    async def test_request_ids_and_failure_codes_are_correlated_in_terminal_logs(self):
        async with mounted_gateway() as (app, http):
            with self.assertLogs("kora_mcp", level="INFO") as logs:
                app.state.store.resolve_ids = AsyncMock(return_value={})
                for method, response in (
                    ("ping", await http.post("mcp", headers=RPC, json=rpc("ping"))),
                    ("resolve", await http.post(RESOLVE, headers=CLIENT, json=selected_ids(["server_status"]))),
                ):
                    lines = [line for line in logs.output if response.headers["x-request-id"] in line]
                    self.assertEqual(len(lines), 1)
                    self.assertIn(f"method={method}", lines[0])
                    self.assertIn("outcome=success", lines[0])
                for code, failure in (("TOOL_UNAVAILABLE", None),
                                      ("STORE_UNAVAILABLE", GatewayError(503, "STORE_UNAVAILABLE", "离线")),
                                      ("CATALOG_TOO_LARGE", GatewayError(413, "CATALOG_TOO_LARGE", "超限"))):
                    app.state.store.resolve = AsyncMock(return_value={}, side_effect=failure)
                    reply = await http.post("mcp", headers=RPC, json=rpc("tools/call", name="demo"))
                    self.assertEqual(reply.json()["error"]["data"]["code"], code)
                    lines = [line for line in logs.output if reply.headers["x-request-id"] in line]
                    self.assertEqual(len(lines), 1)
                    self.assertIn("tool=demo outcome=rejected", lines[0])
                    self.assertIn("failure=" + code, lines[0])

    async def test_deadline_includes_final_sdk_encoding(self):
        clock = Mock(return_value=100.0)
        serialize = types.JSONRPCMessage.model_dump_json

        def encode(message, *args, **kwargs):
            result = serialize(message, *args, **kwargs)
            if isinstance(message.root, types.JSONRPCResponse):
                clock.return_value = 102.0
            return result

        async with mounted_gateway() as (app, http):
            mock_registry(app.state.store, discover()["tools"])
            with patch.object(types.JSONRPCMessage, "model_dump_json", encode), \
                    patch("kora_mcp_server.api.protocol.monotonic", clock), patch("kora_mcp_server.api.transport.monotonic", clock), \
                    self.assertLogs("kora_mcp", level="INFO") as logs:
                response = await http.post("mcp", headers=RPC, json=rpc(
                    "tools/call", rid="测量", name="calculator", arguments={"expression": "1+2"},
                ))
            self.assertEqual(response.json()["id"], "测量")
            self.assertEqual(len(response.content), int(response.headers["content-length"]))
            result = response.json()["result"]
            self.assertTrue(result["isError"])
            self.assertNotIn("structuredContent", result)
            error = json.loads(result["content"][0]["text"])
            self.assertEqual(error["code"], "TIMEOUT")
            self.assertEqual(error["request_id"], response.headers["x-request-id"])
            self.assertIn("outcome=timeout failure=TIMEOUT", "\n".join(logs.output))

    async def test_tool_result_construction_does_not_block_diagnostics(self):
        original = protocol._result
        release = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def paused(data, **kwargs):
            if "value" in data:
                loop.call_soon_threadsafe(entered.set)
                release.wait(timeout=2)
            return original(data, **kwargs)

        async with mounted_gateway() as (app, http):
            mock_registry(app.state.store, discover()["tools"])
            with patch.object(protocol, "_result", paused):
                call = asyncio.create_task(http.post("mcp", headers=RPC, json=rpc(
                    "tools/call", name="calculator", arguments={"expression": "1+2"},
                )))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=2)
                    probe = await http.get("healthz")
                    self.assertEqual(probe.json(), {"status": "ok"})
                    self.assertFalse(call.done())
                finally:
                    release.set()
                    response = await call
                self.assertFalse(response.json()["result"]["isError"])

    async def test_ambiguous_non_string_keys_are_tool_output_errors(self):
        async with mounted_gateway() as (app, http):
            mock_registry(app.state.store, discover()["tools"])
            for data in ({2026: 12}, {"orders": [{1: "a", "1": "b"}]}):
                with patch.object(local, "invoke", return_value=data):
                    response = await http.post("mcp", headers=RPC, json=rpc("tools/call", name="calculator"))
                result = response.json()["result"]
                self.assertTrue(result["isError"])
                error = json.loads(result["content"][0]["text"])
                self.assertEqual(error["code"], "OUTPUT_INVALID")
                self.assertEqual(error["request_id"], response.headers["x-request-id"])

    async def test_validation_errors_have_ids_and_never_echo_raw_data(self):
        marker = "do-not-record-this-value"
        cases = (
            (rpc(marker, argument=marker), -32601),
            (rpc("tools/list", cursor={"x": marker}), -32602),
            (rpc("initialize", protocolVersion=marker), -32602),
            (rpc("tools/call", name="calculator", arguments=[marker]), -32602),
            (rpc("ping", rid=True, other=marker), -32600),
        )
        async with mounted_gateway() as (app, http):
            app.state.store.resolve = AsyncMock()
            with self.assertLogs(level="WARNING") as logs:
                responses = [await http.post("mcp", headers=RPC, json=msg) for msg, _ in cases]
                notification = await http.post("mcp", headers=RPC, json={
                    "jsonrpc": "2.0", "method": "notifications/unknown", "params": {"secret": marker},
                })
                unsupported = await http.post("mcp", headers={**RPC, "MCP-Protocol-Version": marker},
                                              json=rpc("tools/list"))
                malformed = await http.post("mcp", headers={**RPC, "Content-Type": "application/json"},
                                            content='{"jsonrpc": "' + marker)
            app.state.store.resolve.assert_not_awaited()
            output = "\n".join(logs.output)
            self.assertNotIn(marker, output)
            for (message, code), response in zip(cases, responses):
                payload = response.json()
                self.assertEqual(payload["id"], None if message["id"] is True else message["id"])
                self.assertEqual(payload["error"]["code"], code)
                self.assertEqual(payload["error"]["data"]["request_id"], response.headers["x-request-id"])
                self.assertIn(response.headers["x-request-id"], output)
                self.assertNotIn(marker, response.text)
            self.assertEqual(notification.status_code, 202)
            self.assertEqual(notification.content, b"")
            self.assertIn(notification.headers["x-request-id"], output)
            self.assertEqual(unsupported.status_code, 400)
            self.assertNotIn(marker, unsupported.text)
            self.assertIn(unsupported.headers["x-request-id"], output)
            self.assertEqual(malformed.json()["error"]["code"], -32700)
            self.assertNotIn(marker, malformed.text)
            self.assertIn(malformed.headers["x-request-id"], output)

    async def test_sdk_root_log_fallback_redacts_even_after_envelope_validation(self):
        marker = "sensitive-sdk-error"
        async with mounted_gateway() as (_, http):
            for model, msg in (
                (types.ClientRequest, rpc("tools/list", extra=marker)),
                (types.ClientNotification, {"jsonrpc": "2.0", "method": "notifications/initialized",
                                            "params": {"extra": marker}}),
            ):
                # Let prevalidation pass, then trigger the SDK's real root-logger branch.
                validated = model.model_validate(msg)
                with patch.object(model, "model_validate", side_effect=[validated, ValueError(marker)]), \
                        self.assertLogs(level="DEBUG") as logs:
                    response = await http.post("mcp", headers=RPC, json=msg)
                output = "\n".join(logs.output)
                self.assertNotIn(marker, output + response.text)
                self.assertIn("failure=sdk_session", output)
                self.assertIn("elapsed_ms=", output)
                self.assertIn(response.headers["x-request-id"], output)
                if "id" in msg:
                    self.assertIn("method=tools/list", output)
                    error = response.json()["error"]
                    self.assertEqual(error["code"], -32602)
                    self.assertEqual(error["data"]["request_id"], response.headers["x-request-id"])
                else:
                    self.assertEqual(response.status_code, 202)
                    self.assertEqual(response.content, b"")

    async def test_successful_and_failed_handlers_redact_raw_arguments(self):
        marker = "raw-arguments-should-stay-private"

        async def handler(route, args):
            if args.get("fail"):
                raise RuntimeError(marker)
            return '{"ok":true}'

        async with mounted_gateway() as (app, http):
            mock_registry(app.state.store, discover()["tools"])
            with patch.object(adapters, "execute", side_effect=handler), self.assertLogs(level="INFO") as logs:
                for fail in (False, True):
                    msg = rpc("tools/call", name="calculator", arguments={"private": marker, "fail": fail})
                    response = await http.post("mcp", headers=RPC, json=msg)
                    self.assertNotIn(marker, response.text)
                    if fail:
                        self.assertEqual(response.json()["error"]["code"], -32603)
                    else:
                        self.assertFalse(response.json()["result"]["isError"])
                    self.assertIn(response.headers["x-request-id"], str(logs.output))
            output = "\n".join(logs.output)
            self.assertNotIn(marker, output)
            self.assertIn("outcome=success", output)
            self.assertIn("outcome=internal_error", output)

    async def test_complete_encoded_success_budget_and_error_preservation(self):
        async with mounted_gateway() as (app, http):
            mock_registry(app.state.store, discover()["tools"])
            for method, params in (("tools/list", {}), ("tools/call", {
                    "name": "calculator", "arguments": {"expression": "1+2"}})):
                for rid in (0, '字"\\' * 33):
                    with self.subTest(method=method, rid=rid):
                        app.state.max_response = 1048576
                        message = rpc(method, rid=rid, **params)
                        first = await http.post("mcp", headers=RPC, json=message)
                        self.assertIn("result", first.json())
                        app.state.max_response = len(first.content)
                        exact = await http.post("mcp", headers=RPC, json=message)
                        self.assertEqual(exact.content, first.content)
                        app.state.max_response -= 1
                        rejected = await http.post("mcp", headers=RPC, json=message)
                        self.assertEqual(len(rejected.content), int(rejected.headers["content-length"]))
                        data = rejected.json()
                        self.assertEqual(data["id"], rid)
                        if method == "tools/list":
                            self.assertEqual(data["error"]["code"], -32001)
                            details = data["error"]["data"]
                            self.assertEqual(details["code"], "CATALOG_TOO_LARGE")
                        else:
                            self.assertTrue(data["result"]["isError"])
                            details = json.loads(data["result"]["content"][0]["text"])
                            self.assertEqual(details["code"], "OUTPUT_INVALID")
                        self.assertEqual(details["request_id"], rejected.headers["x-request-id"])
            app.state.max_response = 1
            bad_call = rpc("tools/call", name="calculator", arguments={"invalid": True})
            response = await http.post("mcp", headers=RPC, json=bad_call)
            error = json.loads(response.json()["result"]["content"][0]["text"])
            self.assertEqual(error["code"], "INVALID_ARGUMENT")
            response = await http.post("mcp", headers=RPC, json=rpc("tools/list", cursor="not-supported"))
            self.assertEqual(response.json()["error"]["code"], -32602)

    async def test_store_size_failures_map_to_the_right_transport(self):
        async with mounted_gateway() as (app, http):
            error = GatewayError(413, "CATALOG_TOO_LARGE", "过大")
            app.state.store.resolve = AsyncMock(side_effect=error)
            app.state.store.resolve_ids = AsyncMock(side_effect=error)
            names = ["calculator"]
            batch = await http.post(RESOLVE, headers=CLIENT, json=selected_ids(names))
            self.assertEqual(batch.status_code, 413)
            for message in (rpc("tools/list"), rpc("tools/call", name="calculator")):
                response = await http.post("mcp", headers={**RPC, SELECT: names[0]}, json=message)
                self.assertEqual(response.json()["error"]["code"], -32001)
                self.assertEqual(response.json()["error"]["data"]["request_id"], response.headers["x-request-id"])
            app.state.store.resolve_ids.assert_awaited_once_with(selected_ids(names)["ids"])
            app.state.store.resolve.assert_awaited_with(names, None, execution=True)

    async def test_late_success_discarded_even_if_timeout_callback_did_not_run(self):
        async with mounted_gateway() as (app, http):
            entries = discover()["tools"]
            entries["calculator"]["timeout_ms"] = 10
            mock_registry(app.state.store, entries)
            with patch("kora_mcp_server.api.protocol.monotonic", side_effect=[100.0, 100.05]), \
                    patch.object(adapters, "execute", return_value='{"value":"4"}'):
                response = await http.post("mcp", headers=RPC, json=rpc("tools/call", name="calculator"))
            result = response.json()["result"]
            self.assertTrue(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["code"], "TIMEOUT")
