"""Declarations of trusted installed handlers. Routes and switches live in PostgreSQL."""

import asyncio
import heapq
import importlib
import inspect
import os
import re
import sys
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock
from types import ModuleType
from typing import Awaitable, Callable
from weakref import WeakKeyDictionary

from jsonschema.protocols import Validator
from pydantic import BaseModel

from kora_mcp.core import numbers
from kora_mcp.core.config import check_tool_schema, json_equal
from kora_mcp.core.errors import GatewayError

from .arguments import InvalidDeclaration, build_arguments, input_contract
from .fields import public_schema


@dataclass(frozen=True)
class Handler:
    function: Callable[..., str | Awaitable[str]]
    arguments: type[BaseModel]
    input_contract: dict
    output_schema: dict | None
    wire_validator: Validator | None
    name: str
    group: str
    description: str
    timeout_ms: int
    side_effects: bool
    configured: Callable[[], bool] | None


# Built-ins and directly declared functions survive changes to MCP_TOOL_MODULES.
_handlers: dict[str, Handler] = {}
_plugins: dict[str, Handler] = {}
_collecting: ContextVar[dict[ModuleType, dict[str, Handler]] | None] = ContextVar(
    "plugin_declarations", default=None,
)
_declarations: WeakKeyDictionary[ModuleType, dict[str, Handler]] = WeakKeyDictionary()
_load_lock = RLock()


def get_handler(name: str) -> Handler | None:
    return _handlers.get(name) or _plugins.get(name)


def _add(target: dict[str, Handler], key: str, entry: Handler) -> None:
    if target.get(key) is entry:
        return  # Two selected modules may share the same imported declaration.
    if key in target:
        raise ValueError("本地处理器标识重复")
    if any(item.name == entry.name for item in target.values()):
        raise ValueError("工具名已被占用")
    target[key] = entry


def _import_declarations(name: str) -> dict[str, Handler]:
    """Only publish declarations reachable through successfully imported modules."""
    before = set(sys.modules) if name not in sys.modules else None
    staged = {}
    token = _collecting.set(staged)
    try:
        module = importlib.import_module(name)
    finally:
        _collecting.reset(token)
        # Python removes failed imports from sys.modules. A parent can catch
        # that error and continue, or fail and leave usable descendants cached.
        for owner, declarations in staged.items():
            if sys.modules.get(owner.__name__) is owner:
                _declarations[owner] = declarations
        if before is not None:
            # Include intermediate packages that don't declare any tools.
            for key in set(sys.modules) - before:
                child = sys.modules.get(key)
                if isinstance(child, ModuleType):
                    _declarations.setdefault(child, {})

    entries, visited, pending = {}, set(), [module]
    while pending:
        current = pending.pop()
        if current in visited or sys.modules.get(current.__name__) is not current:
            continue
        visited.add(current)
        for key, entry in _declarations.get(current, {}).items():
            _add(entries, key, entry)
        # Follow both "import child" and "from child import handler", but
        # don't traverse the entire interpreter via an unrelated library.
        for value in tuple(vars(current).values()):
            if inspect.isfunction(value):
                value = sys.modules.get(value.__module__)
            if isinstance(value, ModuleType) and value in _declarations and value not in visited:
                pending.append(value)
    return entries


def load_modules() -> None:
    """Publish one complete selection. Failed loads leave the previous selection intact."""
    global _plugins
    modules = os.getenv("MCP_TOOL_MODULES", "").strip()
    names = dict.fromkeys(item.strip() for item in modules.split(",")) if modules else {}
    if any(not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name, re.ASCII) for name in names):
        raise GatewayError(422, "INVALID_CONFIG", "MCP_TOOL_MODULES 需要逗号分隔的 Python 模块名。")
    with _load_lock:
        pending = _handlers.copy()
        for name in names:
            try:
                for key, entry in _import_declarations(name).items():
                    _add(pending, key, entry)
            except InvalidDeclaration as exc:
                raise GatewayError(422, "INVALID_CONFIG", f"可信模块 {name} 加载失败，{exc}。") from None
            except (Exception, asyncio.CancelledError):
                raise GatewayError(422, "INVALID_CONFIG", f"可信模块 {name} 加载失败。") from None
        _plugins = {key: entry for key, entry in pending.items() if key not in _handlers}


def tool(*, handler: str, name: str, group: str, description: str,
         side_effects: bool, timeout_ms: int = 1000, configured: Callable[[], bool] | None = None,
         output_schema: dict | None = None):
    """Declare JSON text and, optionally, the object schema to publish on discovery."""
    def register(function: Callable[..., str | Awaitable[str]]) -> Callable:
        if not handler.strip():
            raise ValueError("本地处理器标识不能为空")
        if name == "server_status":
            raise ValueError("工具名已被占用")
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) for key in (name, group)):
            raise ValueError("工具名或分组名不合法")
        if type(side_effects) is not bool:
            raise InvalidDeclaration("side_effects 必须为布尔值")
        if output_schema is not None:
            try:
                numbers.dumps(output_schema)
                check_tool_schema(output_schema)
            except (ValueError, TypeError, RecursionError):
                raise InvalidDeclaration("output_schema 需要有效的对象型 JSON Schema") from None
        model, contract, wire_validator = build_arguments(name, function)
        entry = Handler(
            function=function,
            arguments=model,
            input_contract=contract,
            output_schema=deepcopy(output_schema),
            wire_validator=wire_validator,
            name=name,
            group=group,
            description=description,
            timeout_ms=timeout_ms,
            side_effects=side_effects,
            configured=configured,
        )
        staged = _collecting.get()
        if staged is None:
            if handler in _plugins or any(item.name == name for item in _plugins.values()):
                raise ValueError("工具名或处理器标识已被占用")
            _add(_handlers, handler, entry)
        else:
            owner = sys.modules.get(function.__module__)
            if not isinstance(owner, ModuleType):
                raise InvalidDeclaration("无法识别本地处理器的声明模块")
            _add(staged.setdefault(owner, {}), handler, entry)
        return function
    return register


def _draft(handler: str, entry: Handler) -> dict:
    return {
        "group_name": entry.group,
        "enabled": False,
        "kind": "local",
        "description": entry.description,
        "timeout_ms": entry.timeout_ms,
        "side_effects": entry.side_effects,
        "input_schema": public_schema(entry.arguments),
        **({"output_schema": deepcopy(entry.output_schema)} if entry.output_schema is not None else {}),
        "source_key": None,
        "target": {"handler": handler},
    }


def handler_page(after: str | None, limit: int) -> tuple[list, str | None]:
    """Generate schemas only for the requested page of installed handlers."""
    candidates = ((entry.name, key, entry) for entries in (_handlers, _plugins)
                  for key, entry in entries.items() if after is None or entry.name > after)
    page = heapq.nsmallest(limit + 1, candidates)
    items = [{"name": name, "config": _draft(key, entry)} for name, key, entry in page[:limit]]
    return items, page[limit - 1][0] if len(page) > limit else None


def discover() -> dict:
    groups, tools = {}, {}
    for handler, entry in (_handlers | _plugins).items():
        groups[entry.group] = {"enabled": True}
        tools[entry.name] = _draft(handler, entry)
    return {"groups": groups, "sources": {}, "tools": tools}


def has_handler(name: str) -> bool:
    return isinstance(name, str) and get_handler(name) is not None


def plugin_handlers() -> frozenset[str]:
    """Identifiers loaded via MCP_TOOL_MODULES, independent of public aliases."""
    return frozenset(_plugins)


def accepts_tool_name(handler: str, name: str) -> bool:
    """Allow aliases, but never use another installed function's declared name."""
    entry = get_handler(handler)
    if entry is None:
        return False
    if entry.name == name:
        return True
    return not any(item.name == name for entries in (_handlers, _plugins) for item in entries.values())


def needs_check(name: str) -> bool:
    entry = get_handler(name)
    return entry is not None and entry.configured is not None


def configured(name: str) -> bool:
    """Registration is independent of deployment credentials. Check them at lookup time."""
    entry = get_handler(name)
    if entry is None:
        return False
    check = entry.configured
    if check is None:
        return True
    try:
        return check() is True
    except (Exception, asyncio.CancelledError):
        # Only handle errors raised by the synchronous callback in its worker.
        # Cancellation of the outer request still propagates to the caller.
        return False


def input_matches(handler: str, schema: dict, side_effects: bool) -> bool:
    """The deployed handler sets a lower bound on the advertised side effects."""
    entry = get_handler(handler) if isinstance(handler, str) else None
    return (entry is not None and type(side_effects) is bool
            and (side_effects or not entry.side_effects)
            and json_equal(entry.input_contract, input_contract(schema)))
