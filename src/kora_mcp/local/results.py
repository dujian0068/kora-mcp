"""Encode exact decimal fields at the tool boundary."""

import json
from decimal import Decimal

from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError


def _decimal_text(value):
    if isinstance(value, Decimal) and value.is_finite():
        # Preserve significant zeroes without expanding a large exponent.
        return str(value)
    raise TypeError


def json_result(value: object) -> str:
    """Return JSON text with Decimal values as strings, including nested fields."""
    try:
        numbers.require_exact(value, json_keys=True)
        return json.dumps(value, default=_decimal_text, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        raise ToolError("OUTPUT_INVALID", "工具结果无法编码为 JSON，请使用字符串键和有限的 Decimal。") from None
