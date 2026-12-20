"""Bounded arithmetic with exact fractions and fixed-precision decimal output."""

import re
from decimal import Decimal
from fractions import Fraction
from typing import Annotated

from pydantic import Field

from kora_mcp.core.errors import ToolError
from kora_mcp.core.numbers import decimal_number
from kora_mcp.local import json_result, tool


def _calculate(expression: str, precision: int) -> Decimal:
    """Small arithmetic grammar with bounded depth. Fractions avoid double rounding."""
    tokens = iter(re.findall(r"[0-9]+(?:\.[0-9]*)?|\.[0-9]+|\S", expression))
    token = next(tokens, None)
    precedence = {"+": 1, "-": 1, "*": 2, "/": 2}

    def consume():
        nonlocal token
        current = token
        token = next(tokens, None)
        return current

    def parse(min_precedence=1, depth=0):
        if depth > 32:
            raise ToolError("INVALID_ARGUMENT", "算术表达式嵌套过深")
        head = consume()
        if head == "(":
            value = parse(1, depth + 1)
            if consume() != ")":
                raise ValueError
        elif head in ("+", "-"):
            value = parse(3, depth + 1)
            if head == "-":
                value = -value
        elif head is not None:
            value = Fraction(decimal_number(head))
        else:
            raise ValueError
        while precedence.get(token, 0) >= min_precedence:
            operator = consume()
            right = parse(precedence[operator] + 1, depth + 1)
            if operator == "+":
                value += right
            elif operator == "-":
                value -= right
            elif operator == "*":
                value *= right
            else:
                value /= right
        return value

    try:
        value = parse()
        if token is not None:
            raise ValueError
        # Keep exact ratios for repeating divisions. Round only the final
        # result, independently of the caller's decimal precision and traps.
        digits, remainder = divmod(abs(value.numerator) * 10**precision, value.denominator)
        if 2 * remainder >= value.denominator:
            digits += 1
        sign = "-" if value < 0 and digits else ""
        return Decimal(f"{sign}{digits}e-{precision}")
    except (ZeroDivisionError, ValueError):
        raise ToolError("INVALID_ARGUMENT", "表达式不合法或除数为零") from None


@tool(handler="math.calculate", name="calculator", group="math", side_effects=False,
      description="计算十进制四则表达式，支持括号，结果按指定小数位数四舍五入",
      output_schema={
          "type": "object", "required": ["value", "precision"],
          "properties": {
              "value": {"type": "string", "description": "四舍五入后的十进制结果，保留末尾的零，如 2.50。"},
              "precision": {"type": "integer", "description": "结果实际保留的小数位数。", "minimum": 0, "maximum": 18},
          },
      })
def calculator(
    expression: Annotated[str, Field(min_length=1, max_length=512, description="要计算的四则表达式，如 (2 + 3) / 2。")],
    precision: Annotated[int, Field(ge=0, le=18, description="结果保留的小数位数，填 0 表示取整。")] = 6,
) -> str:
    value = _calculate(expression, precision)
    return json_result({"value": format(value, "f"), "precision": precision})
