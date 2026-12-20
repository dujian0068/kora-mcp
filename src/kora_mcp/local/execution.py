"""Validate JSON arguments and run synchronous or asynchronous handlers off the gateway loop."""

import asyncio
import inspect
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from decimal import Decimal
from enum import Enum
from threading import BoundedSemaphore, Event

from pydantic import BaseModel, TypeAdapter, ValidationError

from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError

from .fields import decimal_validation, input_names, record_config, record_fields, validate_inputs
from .numeric import json_key, same_numbers
from .registry import Handler, get_handler

_WORKERS = 8
_executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="kora-local")
_slots = BoundedSemaphore(_WORKERS)


def _check_types(raw, parsed):
    """Reject lossy set conversion and validate dynamically generated defaults."""
    if isinstance(parsed, Enum):
        parsed = parsed.value
    if isinstance(parsed, (float, Decimal)):
        numbers.require_exact(parsed)
    if isinstance(raw, str) and isinstance(parsed, Decimal) and not same_numbers(raw, parsed):
        raise ToolError("INVALID_ARGUMENT", "工具参数中的十进制字符串发生了有损转换。")
    if isinstance(parsed, BaseModel) or is_dataclass(parsed):
        model = type(parsed)
        fields = raw if isinstance(raw, dict) else {}
        dataclass_instance = is_dataclass(parsed)
        config = record_config(model)
        for param, field in record_fields(model).items():
            value = getattr(parsed, param)
            key = next((name for name in input_names(param, field) if name in fields), param)
            missing = key not in fields if dataclass_instance else param not in parsed.model_fields_set
            if missing and field.default_factory is not None:
                # A nested model controls its own validate_default setting.
                # Validate its result, never call the factory a second time.
                validate = field.validate_default
                if not (config.get("validate_default") if validate is None else validate):
                    adapter = TypeAdapter(field.rebuild_annotation())
                    checked = adapter.validate_python(value, strict=True)
                    if not same_numbers(value, checked):
                        raise ToolError("INVALID_ARGUMENT", "工具参数的默认值类型不符")
            source = raw if getattr(model, "__pydantic_root_model__", False) else fields.get(key)
            if missing and field.default_factory is None and not field.is_required():
                # A model validator may have changed an omitted static default.
                source = field.default
                if not same_numbers(source, value):
                    raise ToolError("INVALID_ARGUMENT", "工具参数的默认数值发生变化。")
            _check_types(source, value)
        if dataclass_instance:
            # A post-init hook can also populate fields absent from the input.
            for field in dataclass_fields(parsed):
                if not field.init:
                    _check_types(None, getattr(parsed, field.name, None))
        else:
            for key, value in (parsed.model_extra or {}).items():
                _check_types(fields.get(key), value)
    elif isinstance(parsed, dict):
        fields = raw if isinstance(raw, dict) else None
        if fields is not None and len(fields) != len(parsed):
            raise ToolError("INVALID_ARGUMENT", "工具参数的对象键转换后冲突。")
        for key, value in parsed.items():
            name = json_key(key)
            if fields is not None and name not in fields:
                raise ToolError("INVALID_ARGUMENT", "工具参数的对象键无法无损转换。")
            _check_types(fields[name] if fields is not None else None, value)
    elif isinstance(parsed, (list, tuple)):
        if isinstance(raw, list) and len(raw) != len(parsed):
            raise ToolError("INVALID_ARGUMENT", "工具参数的数组长度不匹配。")
        for index, value in enumerate(parsed):
            _check_types(raw[index] if isinstance(raw, list) and index < len(raw) else None, value)
    elif isinstance(parsed, (set, frozenset)):
        if isinstance(raw, list) and (len(raw) != len(parsed) or not same_numbers(raw, parsed)):
            raise ToolError("INVALID_ARGUMENT", "工具参数的集合元素类型不符")
        for value in parsed:
            _check_types(None, value)
    elif isinstance(raw, (int, Decimal)):
        if isinstance(raw, bool) != isinstance(parsed, bool):
            raise ToolError("INVALID_ARGUMENT", "工具参数中的布尔值和数字不能互换")
        if not same_numbers(raw, parsed):
            raise ToolError("INVALID_ARGUMENT", "本地处理器无法无损接收该数值。")


def _run_handler(entry: Handler, arguments: dict, running: Future, cancelled: Event) -> str:
    # A plugin that calls a blocking library even in an async def must not stall
    # the gateway event loop. Plugin-defined validators run here as well.
    try:
        # The tool contract describes JSON values. Strict JSON validation also
        # accepts wire representations of types such as dates, UUIDs and tuples.
        numbers.require_exact(arguments)
        if entry.wire_validator is not None:
            # Match wire aliases and array elements before Pydantic collapses
            # sets or maps True and 1 to the same Python literal/enum value.
            if not entry.wire_validator.is_valid(arguments):
                raise ToolError("INVALID_ARGUMENT", "工具参数不符合声明")
        with decimal_validation():
            parsed = validate_inputs(entry.arguments, arguments)
            _check_types(arguments, parsed)
        params = dict(parsed)
    except ValidationError as exc:
        # Do not echo argument values or untrusted field names.
        first = exc.errors(include_input=False)[0]
        key = next(iter(first["loc"]), None)
        message = "工具参数不合法"
        if key in entry.arguments.model_fields:
            message = f"缺少参数 {key}" if first["type"] == "missing" else f"参数 {key} 不合法"
        raise ToolError("INVALID_ARGUMENT", message) from None
    except (ValueError, TypeError, RecursionError, ArithmeticError):
        raise ToolError("INVALID_ARGUMENT", "工具参数不符合 JSON 要求") from None
    if cancelled.is_set():
        raise asyncio.CancelledError

    async def run():
        running.set_result((asyncio.get_running_loop(), asyncio.current_task()))
        return await entry.function(**params)

    result = asyncio.run(run()) if inspect.iscoroutinefunction(entry.function) else entry.function(**params)
    if type(result) is not str:
        raise ToolError("OUTPUT_INVALID", "工具必须返回 JSON 字符串。")
    return result


def _cancel_handler(running: Future) -> None:
    loop, task = running.result()
    try:
        loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:
        pass  # The worker already closed its loop.


async def invoke(handler: str, arguments: dict) -> str:
    entry = get_handler(handler)
    if entry is None:
        raise ToolError("TOOL_UNAVAILABLE", "本地处理器未安装")
    # Acquire before submission to bound queued work. A caller timing out cannot
    # release the slot of a synchronous function that is still running.
    slots = _slots
    if not slots.acquire(blocking=False):
        raise ToolError("TOOL_UNAVAILABLE", "本地工具执行线程繁忙。")
    running = Future()
    cancelled = Event()
    try:
        # Keep per-request log filtering active for local tools that make HTTP calls.
        job = _executor.submit(copy_context().run, _run_handler, entry, arguments, running, cancelled)
    except BaseException:
        slots.release()
        raise
    job.add_done_callback(lambda _: slots.release())
    try:
        return await asyncio.wrap_future(job)
    except asyncio.CancelledError:
        if not asyncio.current_task().cancelling():
            # An independent plugin cancellation must not cancel the gateway session.
            raise ToolError("EXECUTION_ERROR", "本地工具取消了执行。") from None
        cancelled.set()
        if inspect.iscoroutinefunction(entry.function):
            running.add_done_callback(_cancel_handler)
        raise
