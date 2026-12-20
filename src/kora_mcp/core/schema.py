"""One JSON Schema numeric contract for local, database and output validators."""

from copy import deepcopy
from decimal import Decimal

from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from kora_mcp.core import numbers


def _number(value):
    return type(value) is int or isinstance(value, Decimal) and value.is_finite()


def is_integer(value):
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    return type(value) is int


def _parts(value):
    """Return unsigned coefficient and exponent without Decimal context rounding."""
    if type(value) is int:
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Expected an exact JSON number")
    _, digits, exponent = value.as_tuple()
    end = len(digits)
    while end > 1 and digits[end - 1] == 0:
        end -= 1
    return int(Decimal((0, digits[:end], 0))), exponent + len(digits) - end


def is_multiple(value, step):
    if not _number(value) or not _number(step) or step <= 0:
        raise ValueError("Invalid multipleOf")
    if not value:
        return True
    if type(step) is int and type(value) is int:
        return value % step == 0
    # Decimal division/remainder can round or fail at the context precision.
    # Remove trailing zeros first, then use integer modular arithmetic. Never
    # allocate 10**exponent for a compact JSON number such as 1e100000000.
    a, a_power = _parts(value)
    b, b_power = _parts(step)
    shift = a_power - b_power
    return shift >= 0 and (a % b) * pow(10, shift, b) % b == 0


def _multiple_of(validator, step, instance, schema):
    if validator.is_type(instance, "number") and not is_multiple(instance, step):
        yield ValidationError("Not an exact multiple")


_Validator = validators.extend(
    Draft202012Validator, {"multipleOf": _multiple_of},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
        "integer": lambda _, value: is_integer(value),
        "number": lambda _, value: _number(value),
    }),
)


def validator(schema):
    numbers.require_exact(schema)
    prepared = deepcopy(schema)
    # jsonschema.evolve would replace the extended validator when descending
    # into a schema that restates its dialect. The gateway uses 2020-12 for
    # every subschema. Never change literal keys inside enum, const or examples.
    pending = [prepared]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            node.pop("$schema", None)
            pending.extend(DRAFT202012.subresources_of(node))
    return _Validator(prepared, registry=Registry())


def check_schema(schema):
    numbers.require_exact(schema)
    # The library's own meta-schema recognizes 2.0 as an integer only for
    # binary floats. Normalize integral Decimal constraints in a private copy.
    def integral(value):
        if isinstance(value, Decimal) and value.adjusted() < 4300 and is_integer(value):
            return int(value)
        if isinstance(value, dict):
            return {key: integral(item) for key, item in value.items()}
        if isinstance(value, list):
            return [integral(item) for item in value]
        return value

    Draft202012Validator.check_schema(integral(schema) if numbers.has_decimal(schema) else schema)
