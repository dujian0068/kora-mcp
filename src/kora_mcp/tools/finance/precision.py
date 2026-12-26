"""Decimal input bounds and working precision for local financial calculations."""

from decimal import Context, Decimal, getcontext

from kora_mcp.core.errors import ToolError

_DIGITS = 38
_SCALE = 24


def amount_context(factors: int = 1) -> Context:
    """Preserve products and cancellations across the full input range.

    A single operand may reach 10^38 or be as small as 10^-24. A sum of
    products can span both extremes. Allow six more places for accumulated
    terms within the gateway request size.
    """
    ctx = getcontext().copy()
    ctx.prec = max(ctx.prec, factors * (_DIGITS + _SCALE)) + 6
    return ctx


def decimal_inputs(value):
    """Bound exponents before any fixed-point expansion and reject ambiguous map keys."""
    if isinstance(value, dict):
        if any(not key or key.strip() != key for key in value):
            raise ValueError("Invalid key")
        return {key: decimal_inputs(child) for key, child in value.items()}
    if isinstance(value, list):
        return [decimal_inputs(child) for child in value]
    if type(value) is int or isinstance(value, Decimal):
        number = Decimal(value)
        if not number.is_finite():
            raise ValueError("Non-finite number")
        _, digits, exponent = number.as_tuple()
        if len(digits) > _DIGITS or exponent < -_SCALE or number.adjusted() >= _DIGITS:
            raise ToolError("INVALID_ARGUMENT", f"输入数值最多 {_DIGITS} 位有效数字、{_DIGITS} 位整数、{_SCALE} 位小数，请调整金额单位。")
        return number
    if value is None or isinstance(value, (str, bool)):
        return value
    raise ValueError("Invalid input type")
