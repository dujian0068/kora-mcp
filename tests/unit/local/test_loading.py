"""Atomic publication of trusted plugin declarations in one interpreter."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kora_mcp import local
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError
from kora_mcp.local import registry


class LoadingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(registry, "_plugins", {}))
        self.enterContext(patch.dict(os.environ, MCP_TOOL_MODULES=""))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(self.directory), *sys.path]))
        self.builtins = set(local.discover()["tools"])

    def module(self, name, source):
        self.addCleanup(sys.modules.pop, name, None)
        (self.directory / f"{name}.py").write_text(source, encoding="utf-8")

    def plugin(self, name, tool, extra=""):
        self.module(name, "from kora_mcp.local import tool\n"
                    "from kora_mcp.core.numbers import dumps\n"
                    f"@tool(handler='demo.{tool}', name='{tool}', group='demo', description='测试', side_effects=False)\n"
                    f"def run() -> str: return dumps({{'source': '{name}'}})\n" + extra)

    def load(self, selection):
        os.environ["MCP_TOOL_MODULES"] = selection
        local.load_modules()

    def test_invalid_declaration_identifies_field_without_exposing_default(self):
        self.module("demo_invalid", "from kora_mcp.local import tool\n"
                    "@tool(handler='demo.bad', name='bad', group='demo', description='测试', side_effects=False)\n"
                    "def run(limit: int = 'internal-marker'): pass\n")
        with self.assertRaises(GatewayError) as caught:
            self.load("demo_invalid")
        self.assertEqual(caught.exception.code, "INVALID_CONFIG")
        self.assertIn("demo_invalid", caught.exception.message)
        self.assertIn("limit", caught.exception.message)
        self.assertNotIn("internal-marker", caught.exception.message)
        self.assertFalse(local.has_handler("demo.bad"))

    async def test_invalid_batch_preserves_previous_selection_and_can_retry_from_cache(self):
        self.plugin("demo_old", "previous")
        self.plugin("demo_first", "first")
        self.module("demo_last", "raise ValueError('internal-marker')\n")
        self.load("demo_old")
        with self.assertRaises(GatewayError) as caught:
            self.load("demo_first,demo_last")
        self.assertEqual(caught.exception.code, "INVALID_CONFIG")
        self.assertNotIn("internal-marker", caught.exception.message)
        self.assertEqual(set(local.discover()["tools"]), self.builtins | {"previous"})
        self.assertFalse(local.has_handler("demo.first"))
        self.load("")
        self.assertEqual(set(local.discover()["tools"]), self.builtins)
        first = sys.modules["demo_first"]
        self.load("demo_first")
        self.assertIs(sys.modules["demo_first"], first)
        self.assertEqual(numbers.loads(await local.invoke("demo.first", {})), {"source": "demo_first"})
        self.load("demo_old")
        self.assertEqual(set(local.discover()["tools"]), self.builtins | {"previous"})

    async def test_parent_retry_replays_cached_child_without_double_registration(self):
        self.plugin("demo_child", "child")
        self.module("demo_parent", "import os, demo_child\n"
                    "if os.getenv('FAIL_IMPORT'): raise ValueError('internal-marker')\n")
        with patch.dict(os.environ, FAIL_IMPORT="1"), self.assertRaises(GatewayError):
            self.load("demo_parent")
        self.assertNotIn("demo_parent", sys.modules)
        self.assertFalse(local.has_handler("demo.child"))
        child = sys.modules["demo_child"]
        with patch.dict(os.environ, FAIL_IMPORT=""):
            self.load("demo_parent")
        self.assertIs(sys.modules["demo_child"], child)
        self.assertEqual(numbers.loads(await local.invoke("demo.child", {})), {"source": "demo_child"})
        self.load("demo_parent,demo_child")
        self.assertEqual(set(local.discover()["tools"]), self.builtins | {"child"})

    async def test_conflicting_batch_cannot_replace_a_working_handler(self):
        self.plugin("demo_one", "shared")
        self.plugin("demo_two", "shared")
        self.load("demo_one")
        with self.assertRaises(GatewayError):
            self.load("demo_two,demo_one")
        self.assertEqual(numbers.loads(await local.invoke("demo.shared", {})), {"source": "demo_one"})
        self.load("demo_two")
        self.assertEqual(numbers.loads(await local.invoke("demo.shared", {})), {"source": "demo_two"})

    async def test_failed_optional_import_never_publishes_its_declarations(self):
        self.plugin("demo_leaf", "leaf")
        self.plugin("demo_optional", "optional", "import demo_leaf\nraise ImportError('missing')\n")
        self.plugin("demo_root", "root", "try:\n    import demo_optional\nexcept ImportError:\n    pass\n")
        for _ in range(2):
            self.load("demo_root")
            self.assertNotIn("demo_optional", sys.modules)
            self.assertEqual(set(local.discover()["tools"]), self.builtins | {"root"})
            self.assertFalse(local.has_handler("demo.optional"))
            self.assertEqual(numbers.loads(await local.invoke("demo.root", {})), {"source": "demo_root"})
            self.load("")
        self.load("demo_leaf")
        self.assertEqual(numbers.loads(await local.invoke("demo.leaf", {})), {"source": "demo_leaf"})

    async def test_failed_parent_retry_recovers_full_transitive_cache_with_cycles(self):
        self.plugin("demo_leaf", "leaf", "import demo_child\n")
        self.module("demo_intermediate", "from demo_leaf import run\n")
        self.plugin("demo_child", "child", "import demo_intermediate\n")
        self.plugin("demo_root", "root", "import os, demo_child\n"
                    "if os.getenv('FAIL_IMPORT'): raise ImportError('missing')\n")
        with patch.dict(os.environ, FAIL_IMPORT="1"), self.assertRaises(GatewayError):
            self.load("demo_root")
        self.assertEqual(set(local.discover()["tools"]), self.builtins)
        cached = sys.modules["demo_child"]
        with patch.dict(os.environ, FAIL_IMPORT=""):
            self.load("demo_root")
        self.assertIs(sys.modules["demo_child"], cached)
        self.assertEqual(set(local.discover()["tools"]), self.builtins | {"root", "child", "leaf"})
        self.assertEqual(numbers.loads(await local.invoke("demo.leaf", {})), {"source": "demo_leaf"})
        self.load("demo_root,demo_child,demo_leaf")
        self.assertEqual(set(local.discover()["tools"]), self.builtins | {"root", "child", "leaf"})
