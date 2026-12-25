"""Management console assets and response limits for the deployment API."""

import unittest
from unittest.mock import AsyncMock, patch

import httpx

from kora_mcp import local
from kora_mcp_server.app import create_app
from tests.support.gateway import ADMIN, offline_environment


class AdminPageTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_presets_require_the_operator_even_with_a_client_token(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        app = create_app("127.0.0.1", "agent")
        path = "/admin/v1/mcp-profiles"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8765") as client:
            self.assertEqual((await client.get(path)).status_code, 401)
            self.assertEqual((await client.get(path, headers={"Authorization": "Bearer agent"})).status_code, 404)
            response = await client.get(path, headers=ADMIN)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(set(response.json()["profiles"]), {"futu"})
            self.assertEqual(response.json()["profiles"]["futu"]["auth_type"], "oauth2")

    async def test_local_handler_picker_paginates_disabled_drafts_without_registry_or_tool_execution(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        app = create_app("127.0.0.1", "agent")
        path = "/admin/v1/local-handlers"
        expected = local.discover()["tools"]
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            self.assertEqual((await client.get(path)).status_code, 401)
            self.assertEqual((await client.get(path, headers={"Authorization": "Bearer agent"})).status_code, 404)
            params, names = {"limit": 2}, []
            for _ in range(len(expected) + 1):
                page = await client.get(path, params=params, headers=ADMIN)
                self.assertEqual(page.status_code, 200, page.text)
                data = page.json()
                self.assertLessEqual(len(data["items"]), 2)
                for item in data["items"]:
                    names.append(item["name"])
                    self.assertEqual(item["config"], expected[item["name"]])
                    self.assertFalse(item["config"]["enabled"])
                if data["next_cursor"] is None:
                    break
                params["cursor"] = data["next_cursor"]
            self.assertEqual(names, sorted(expected))
            self.assertIn("calculator", names)
            self.assertNotIn("server_status", names)
            wrong_page = await client.get("/admin/v1/tools", params=params, headers=ADMIN)
            self.assertEqual(wrong_page.status_code, 400)

    async def test_handler_picker_rejects_unknown_filters_and_capped_pages(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        app = create_app("127.0.0.1", "agent")
        path = "/admin/v1/local-handlers"
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=ADMIN) as client:
            for query in ("limit=0", "cursor=bad", "group_name=math", "limit=1&limit=2"):
                self.assertEqual((await client.get(path + "?" + query)).status_code, 400)
            app.state.max_response = 100
            oversized = await client.get(path)
            self.assertEqual(oversized.status_code, 413)
            self.assertEqual(oversized.json()["code"], "CATALOG_TOO_LARGE")

    async def test_oversize_unpaged_catalog_gives_actionable_advice(self):
        self.enterContext(offline_environment(MCP_ADMIN_TOKEN="deployer"))
        app = create_app("127.0.0.1", "agent")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            app.state.store.get = AsyncMock(return_value=({"kind": "database"}, "tag"))
            app.state.max_response = 4096
            queries = [{"table": "x" * 60, "columns": ["c" * 60] * 3}] * 24
            with patch("kora_mcp.adapters.database.resolve"), patch("kora_mcp.adapters.database.catalog",
                    return_value={"queries": queries}):
                path = "/admin/v1/sources/orders/catalog"
                result = await client.get(path, headers=ADMIN)
                self.assertEqual(result.status_code, 413)
                self.assertEqual(result.json()["code"], "CATALOG_TOO_LARGE")
                self.assertIn("MCP_MAX_RESPONSE_BYTES", result.json()["message"])
                self.assertNotIn("limit", result.json()["message"])
                self.assertEqual((await client.get(path + "?limit=1", headers=ADMIN)).status_code, 400)

    async def test_console_serves_its_linked_assets_without_a_registry(self):
        self.enterContext(offline_environment())
        app = create_app("127.0.0.1", "")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
        ) as client:
            page = await client.get("/admin/")
            self.assertEqual(page.status_code, 200)
            for name in ("admin.css", "admin.js", "favicon.svg"):
                with self.subTest(asset=name):
                    self.assertIn(f'"./{name}"', page.text)
            for name in ("admin.css", "admin.js", "favicon.svg", "config-json.js", "admin-ui.js",
                         "catalog.js", "openapi.js", "mcp-refresh.js", "config-form.js", "form-fields.js",
                         "form-rows.js", "editor.css", "tool-test.js", "test-arguments.js", "tool-test.css",
                         "servers.css", "servers.js", "server-ui.js", "tool-filters.js", "failures.js",
                         "server-catalog.js", "server-connect.js", "server-headers.js", "oauth-callback.js"):
                with self.subTest(asset=name):
                    response = await client.get(page.url.join(name))
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.content)
            self.assertEqual((await client.get("/admin/v1/sources")).status_code, 404)

    async def test_encoded_page_limit_includes_envelope_and_signed_cursor(self):
        with offline_environment(MCP_ADMIN_TOKEN="deployer"):
            app = create_app("127.0.0.1", "agent")
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                for resource in ("tools", "groups", "sources"):
                    with self.subTest(resource=resource):
                        path = "/admin/v1/" + resource
                        app.state.store.page = AsyncMock(return_value=([{"name": "甲组"}], "last", None))
                        app.state.max_response = 1024
                        page = await client.get(path, headers=ADMIN)
                        self.assertEqual(page.status_code, 200, page.text)
                        self.assertTrue(page.json()["next_cursor"])
                        app.state.max_response = len(page.content)
                        self.assertEqual((await client.get(path, headers=ADMIN)).content, page.content)
                        app.state.max_response -= 1
                        rejected = await client.get(path, headers=ADMIN)
                        self.assertEqual(rejected.status_code, 413)
                        self.assertEqual(rejected.json()["code"], "CATALOG_TOO_LARGE")
                        self.assertNotIn("items", rejected.json())
