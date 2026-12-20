"""Request-local metadata copied into the local execution worker."""

from contextvars import ContextVar

# Public aliases can share a handler. This value never comes from the tool's arguments.
current_tool_name: ContextVar[str | None] = ContextVar("current_tool_name", default=None)
