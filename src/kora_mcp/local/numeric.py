"""Check numeric values before and after local argument validation."""

from collections import Counter
from dataclasses import is_dataclass
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel

from kora_mcp.core import numbers

from .fields import data_fields, input_names


def _numeric_shape(item, unordered, path=()):
    """Keep tuple positions. Only actual set boundaries ignore element order."""
    if isinstance(item, Enum):
        item = item.value
    if isinstance(item, bool):
        return ("boolean", item)
    if isinstance(item, (int, Decimal)):
        numbers.require_exact(item)
        return ("number", item)
    if isinstance(item, float):
        raise ValueError("小数必须使用 Decimal")
    if is_dataclass(item):
        item = {input_names(key, field)[0]: getattr(item, key) for key, field in data_fields(type(item)).items()}
    if isinstance(item, BaseModel):
        if type(item).__pydantic_root_model__:
            return _numeric_shape(item.root, unordered, path)
        item = {input_names(key, field)[0]: getattr(item, key)
                for key, field in type(item).model_fields.items() if key in item.model_fields_set}
    if isinstance(item, dict):
        return frozenset((json_key(key), _numeric_shape(value, unordered, path + (json_key(key),)))
                         for key, value in item.items())
    if isinstance(item, (set, frozenset)) or (isinstance(item, list) and path in unordered):
        unordered.add(path)
        elements = Counter(_numeric_shape(value, unordered, path + (None,)) for value in item)
        return frozenset(elements.items())
    if isinstance(item, (list, tuple)):
        return tuple(_numeric_shape(value, unordered, path + (i,)) for i, value in enumerate(item))
    return None


def json_key(key):
    """A JSON key was originally a string, including typed dictionary keys."""
    if isinstance(key, Enum):
        key = key.value
    if isinstance(key, bool) or key is None:
        return numbers.dumps(key)
    numbers.require_exact(key)
    return str(key)


def same_numbers(raw, parsed):
    # Compare decimal text only when the declared field produced a Decimal.
    # Keep ordinary strings such as identifiers out of numeric comparisons.
    if isinstance(raw, str) and isinstance(parsed, Decimal):
        return numbers.decimal_number(raw) == parsed
    # JSON has only arrays. First locate the sets in the typed result, then
    # compare the wire data with precisely those layers treated as multisets.
    unordered = set()
    expected = _numeric_shape(parsed, unordered)
    return expected == _numeric_shape(raw, unordered)
