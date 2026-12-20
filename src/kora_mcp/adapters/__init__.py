"""Public API for dispatching tools and previewing upstream MCP sources."""

from kora_mcp.core.errors import InvalidRoute

from .dispatch import available, available_routes, execute, validate_target
from .mcp.legacy import discover_remote, discovery_session
from .output import process_output

__all__ = [
    "InvalidRoute",
    "available",
    "available_routes",
    "discover_remote",
    "discovery_session",
    "execute",
    "process_output",
    "validate_target",
]
