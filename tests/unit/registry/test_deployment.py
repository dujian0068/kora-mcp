"""Compose defaults and runtime credential checks."""

import os
import unittest
from unittest.mock import patch

import yaml

from kora_mcp.core.errors import GatewayError
from kora_mcp_store.deployment import ROLE, provision_runtime
from tests.support import PROJECT_ROOT


class DeploymentTests(unittest.IsolatedAsyncioTestCase):
    def test_document_access_requires_explicit_readonly_mount(self):
        services = yaml.safe_load((PROJECT_ROOT / "deploy/compose.yaml").read_text())["services"]
        gateway = services["gateway"]
        self.assertNotIn("MCP_DOCUMENT_ROOT", gateway["environment"])
        for key in ("MCP_WEB_ALLOWED_HOSTS", "MCP_CONTENT_CURSOR_KEY"):
            self.assertEqual(gateway["environment"][key], "${" + key + ":-}")
            self.assertNotIn(key, str(services["migrate"]))
        overlay = yaml.safe_load((PROJECT_ROOT / "deploy/compose.documents.yaml").read_text())
        extra = overlay["services"]["gateway"]
        mount, = extra["volumes"]
        self.assertTrue(mount["read_only"])
        self.assertFalse(mount["bind"]["create_host_path"])
        self.assertEqual(mount["target"], extra["environment"]["MCP_DOCUMENT_ROOT"])
        self.assertIn("MCP_DOCUMENT_DIR:?", mount["source"])

    def test_compose_separates_owner_and_runtime_credentials(self):
        services = yaml.safe_load((PROJECT_ROOT / "deploy/compose.yaml").read_text())["services"]
        migration, server = services["migrate"], services["gateway"]
        self.assertIn("--provision-runtime", migration["command"])
        self.assertEqual(server["depends_on"]["migrate"]["condition"], "service_completed_successfully")
        env = server["environment"]
        self.assertIn(f"user={ROLE}", env["MCP_DATABASE_URL"])
        self.assertNotIn("POSTGRES_PASSWORD", str(server))
        self.assertEqual(env["PGPASSWORD"], migration["environment"]["MCP_RUNTIME_PASSWORD"])
        self.assertNotEqual(env["PGPASSWORD"], migration["environment"]["PGPASSWORD"])

    async def test_runtime_password_is_required_and_must_be_distinct(self):
        for password in ("", "owner"):
            with patch.dict(os.environ, MCP_RUNTIME_PASSWORD=password), self.assertRaises(GatewayError) as err:
                await provision_runtime("dbname=registry password=owner")
            self.assertEqual(err.exception.code, "RUNTIME_PASSWORD")
