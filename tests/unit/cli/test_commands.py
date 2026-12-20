"""Exercise the public command parser without a socket or database."""

import io
import os
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from kora_mcp_cli.main import main


class CommandTests(unittest.TestCase):
    @patch.dict(os.environ, MCP_DATABASE_URL="")
    def test_cli_requires_explicit_dsn(self):
        output = io.StringIO()
        with redirect_stderr(output):
            self.assertEqual(main(["init-db"]), 1)
        self.assertIn("MCP_DATABASE_URL", output.getvalue())

    @patch("kora_mcp_server.app.main")
    def test_serve_uses_server_entry_point(self, serve):
        self.assertEqual(main(["serve"]), 0)
        serve.assert_called_once_with()

    @patch.dict(os.environ, MCP_URL="http://localhost:9010/mcp")
    @patch("kora_mcp_cli.check.check")
    def test_check_selection_and_url(self, check):
        self.assertEqual(main(["check"]), 0)
        check.assert_awaited_once_with(os.environ["MCP_URL"], ids=None)
        check.reset_mock()
        tool_id = "cabf460b-5860-442f-a4ad-2ed59a766660"
        url = "http://127.0.0.1:9300/mcp"
        self.assertEqual(main(["check", url, "--ids", tool_id]), 0)
        check.assert_awaited_once_with(url, ids=[tool_id])

    def test_check_rejects_name_selector(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main(["check", "--tools", "calculator"])
        self.assertEqual(error.exception.code, 2)
