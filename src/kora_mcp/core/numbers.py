"""Lossless JSON numbers shared by the registry, tool contracts and transports."""

import json
from decimal import Decimal, InvalidOperation
from enum import Enum

import simplejson


def decimal_number(text: str) -> Decimal:
    if not isinstance(text, str):
        raise ValueError("Expected decimal text")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("Invalid decimal") from None
    if not value.is_finite():
        raise ValueError("Non-finite number")
    return value


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def loads(raw, *, parse_decimal=decimal_number):
    def checked(token):
        result = parse_decimal(token)
        if not isinstance(result, Decimal) or not result.is_finite():
            raise ValueError("Expected a finite Decimal")
        return result

    return json.loads(raw, parse_float=checked, parse_constant=checked, object_pairs_hook=unique_keys)


def require_exact(value, *, json_keys=False) -> None:
    """Reject binary floats even when their printed digits look exact."""
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, float):
        raise ValueError("小数必须使用 Decimal")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("小数必须是有限值")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                if json_keys:
                    raise ValueError("JSON 对象的键必须为字符串")
                require_exact(key)
            require_exact(item, json_keys=json_keys)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            require_exact(item, json_keys=json_keys)


def dumps(value, *, sort_keys=False) -> str:
    # Reject binary floats and implicit conversions such as {1: ...} to {"1": ...}.
    require_exact(value, json_keys=True)
    return simplejson.dumps(value, use_decimal=True, allow_nan=False, ensure_ascii=False, encoding=None,
                            namedtuple_as_object=False, sort_keys=sort_keys, separators=(",", ":"))


def has_decimal(value):
    if isinstance(value, dict):
        return any(map(has_decimal, value.values()))
    if isinstance(value, (list, tuple)):
        return any(map(has_decimal, value))
    return isinstance(value, Decimal)
