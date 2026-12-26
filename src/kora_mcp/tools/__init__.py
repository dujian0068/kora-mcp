"""Built-in local tools shipped with the gateway."""

from importlib import import_module


def load_builtins() -> None:
    """Import only the built-in declarations. Repeated imports use the same modules."""
    for module in ("calculator", "time", "documents.parse", "finance.handlers"):
        import_module(f"{__name__}.{module}")
