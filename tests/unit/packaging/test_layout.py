"""Guard the package boundaries and the runtime files required by an installation."""

import ast
import unittest
from importlib.resources import files

import yaml

from tests.support import PROJECT_ROOT


class LayoutTests(unittest.TestCase):
    def test_dependencies_point_inwards(self):
        forbidden = {
            "kora_mcp": {"gateway", "kora_mcp_store", "kora_mcp_server", "kora_mcp_cli"},
            "kora_mcp_store": {"gateway", "kora_mcp_server", "kora_mcp_cli"},
            "kora_mcp_server": {"gateway", "kora_mcp_cli"},
            "kora_mcp_cli": {"gateway"},
        }
        for package, invalid in forbidden.items():
            root = PROJECT_ROOT / "src" / package
            self.assertTrue((root / "__init__.py").is_file())
            for path in root.rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom) and not node.level:
                        names = [node.module]
                    else:
                        continue
                    for name in names:
                        self.assertNotIn(name.partition(".")[0], invalid, f"{path}:{node.lineno} imports {name}")

    def test_runtime_resources_are_available_in_the_installed_packages(self):
        for package, subdir in (("kora_mcp_store", "migrations"), ("kora_mcp_server", "api/static")):
            source = PROJECT_ROOT / "src" / package / subdir
            packaged = files(package).joinpath(subdir)
            entries = [p for p in source.iterdir() if p.is_file() and not p.name.startswith(".")]
            self.assertTrue(entries)
            for entry in entries:
                with self.subTest(resource=entry.name):
                    self.assertEqual(packaged.joinpath(entry.name).read_bytes(), entry.read_bytes())

    def test_deployment_and_plugin_imports_reuse_the_same_objects(self):
        from gateway import app, errors, local, numbers
        from gateway.api import transport
        from kora_mcp import local as handlers
        from kora_mcp.core import errors as core_errors
        from kora_mcp.core import numbers as core_numbers
        from kora_mcp_server import app as server
        from kora_mcp_server.api import transport as api

        self.assertIs(app.create_app, server.create_app)
        self.assertIs(app.GatewayServer, server.GatewayServer)
        self.assertEqual(transport.RESOLVE, api.RESOLVE)
        self.assertIs(local.tool, handlers.tool)
        self.assertIs(local.json_result, handlers.json_result)
        self.assertIs(errors.ToolError, core_errors.ToolError)
        self.assertIs(numbers.dumps, core_numbers.dumps)

    def test_compose_uses_project_build_context_and_installed_command(self):
        compose = PROJECT_ROOT / "deploy" / "compose.yaml"
        config = yaml.safe_load(compose.read_text())
        self.assertEqual(config["name"], "kora-mcp")
        for service in ("gateway", "migrate"):
            build = config["services"][service]["build"]
            context = (compose.parent / build["context"]).resolve()
            self.assertEqual(context, PROJECT_ROOT)
            self.assertTrue((context / build["dockerfile"]).is_file())
        self.assertEqual(config["services"]["migrate"]["command"], ["kora-mcp", "init-db", "--provision-runtime"])
