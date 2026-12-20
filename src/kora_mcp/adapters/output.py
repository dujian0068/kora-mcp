"""Bounded result processing and output contract validation."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

from kora_mcp.core import numbers, schema
from kora_mcp.core.errors import ToolError

_OUTPUT_WORKERS = 8
_output_executor = ThreadPoolExecutor(max_workers=_OUTPUT_WORKERS, thread_name_prefix="kora-output")
_output_slots = BoundedSemaphore(_OUTPUT_WORKERS)


async def process_output(function, *args, **kwargs):
    """Keep JSON and contract work off the gateway loop and never queue unbounded results."""
    slots = _output_slots
    if not slots.acquire(blocking=False):
        raise ToolError("TOOL_UNAVAILABLE", "结果处理繁忙，请核对工具执行状态。", diagnostic_code="OUTPUT_BUSY")
    try:
        job = _output_executor.submit(function, *args, **kwargs)
    except BaseException:
        slots.release()
        raise
    # A cancelled waiter cannot release a worker that is still processing data.
    job.add_done_callback(lambda _: slots.release())
    try:
        return await asyncio.wrap_future(job)
    except ToolError:
        raise
    except Exception:
        raise ToolError("OUTPUT_INVALID", "工具输出不符合要求。") from None


def response_limit() -> int:
    return int(os.getenv("MCP_MAX_RESPONSE_BYTES", "1048576"))


def too_large():
    return ToolError("OUTPUT_INVALID", "工具响应超出限制", diagnostic_code="OUTPUT_TOO_LARGE")


def _check_fields(value, token):
    # Escapes can hide unpaired surrogates or a credential, even in keys.
    if isinstance(value, str):
        value.encode("utf-8")
        if token and token in value:
            raise ToolError("OUTPUT_INVALID", "上游返回了敏感信息", diagnostic_code="SECRET_ECHO")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_fields(key, token)
            _check_fields(item, token)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_fields(item, token)


def check_preview(items: list[dict], token: str | None) -> None:
    """Check the separate list of definitions returned by discovery."""
    if len(numbers.dumps(items).encode("utf-8")) > response_limit():
        raise too_large()
    _check_fields(items, token)


def validate_output(
    text: str, token: str | None = None, output_schema: dict | None = None, *, decimal_strings: bool = False,
) -> str:
    """Inspect the tool's JSON once, preserving the original text for MCP."""
    if type(text) is not str:
        raise ToolError("OUTPUT_INVALID", "工具必须返回 JSON 字符串。", diagnostic_code="INVALID_OUTPUT_JSON")
    try:
        limit = response_limit()
        if len(text) > limit or len(text.encode("utf-8")) > limit:
            raise too_large()
        instance = numbers.loads(text)
        if decimal_strings and numbers.has_decimal(instance):
            raise ToolError("OUTPUT_INVALID", "本地工具结果中的小数必须使用十进制字符串。")
        if token or "\\u" in text:
            _check_fields(instance, token)
    except (ValueError, RecursionError):
        raise ToolError("OUTPUT_INVALID", "工具输出不符合 JSON 要求", diagnostic_code="INVALID_OUTPUT_JSON") from None
    if output_schema is not None:
        # No network retrieval is permitted even when validating nested refs.
        try:
            if not isinstance(instance, dict) or not schema.validator(output_schema).is_valid(instance):
                raise ValueError
        except Exception:
            raise ToolError("OUTPUT_INVALID", "工具输出与声明的结果格式不符", diagnostic_code="OUTPUT_SCHEMA_MISMATCH") from None
    return text
