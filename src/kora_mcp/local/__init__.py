"""Public interface for trusted local plugins and the gateway dispatcher."""

from kora_mcp.tools import load_builtins as _load_builtins

from .execution import invoke
from .registry import (
    accepts_tool_name,
    configured,
    discover,
    has_handler,
    input_matches,
    load_modules,
    needs_check,
    tool,
)
from .results import json_result

__all__ = [
    "accepts_tool_name",
    "configured",
    "discover",
    "has_handler",
    "input_matches",
    "invoke",
    "json_result",
    "load_modules",
    "needs_check",
    "tool",
]

# Bootstrap only after the decorator and execution interface are available.
_load_builtins()
