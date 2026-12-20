"""Preserve native Decimal annotations across Pydantic's JSON boundary."""

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, localcontext
from enum import Enum
from functools import lru_cache
from types import UnionType
from typing import Annotated, Union, get_args, get_origin, get_type_hints
from uuid import UUID

from pydantic import AliasChoices, BaseModel, TypeAdapter
from pydantic.fields import FieldInfo
from pydantic.json_schema import GenerateJsonSchema

from kora_mcp.core import numbers


@lru_cache(maxsize=128)
def data_fields(model):
    """Read dataclass aliases and annotations without constructing a new instance."""
    if hasattr(model, "__pydantic_fields__"):
        # InitVar inputs are not attributes on the finished instance.
        return {field.name: model.__pydantic_fields__[field.name]
                for field in dataclass_fields(model) if field.init}
    hints = get_type_hints(model, include_extras=True)
    return {
        field.name: FieldInfo.from_annotated_attribute(
            hints[field.name], field.default if isinstance(field.default, FieldInfo) else field,
        )
        for field in dataclass_fields(model) if field.init
    }


def record_fields(model):
    return data_fields(model) if is_dataclass(model) else model.model_fields


def record_config(model):
    return getattr(model, "__pydantic_config__", {}) if is_dataclass(model) else model.model_config


def input_names(param, field):
    """The first alias is published, but every validation alias consumes input."""
    alias = field.validation_alias
    if isinstance(alias, AliasChoices):
        return alias.choices
    return [param if alias is None else alias]


@contextmanager
def decimal_validation():
    # Pydantic rechecks Decimal Field constraints, including on defaults.
    # Leave room for a full JSON integer and the registry's decimal scale.
    # Do not change the handler's or caller's own arithmetic context.
    with localcontext() as context:
        context.prec = max(context.prec, 4800)
        yield


class _ExactSchema(GenerateJsonSchema):
    def decimal_schema(self, schema):
        # Pydantic normally converts Decimal bounds to binary numbers while
        # generating its number/string alternatives. Supply the bounds directly.
        mapping = self.ValidationsMapping.numeric
        result = super().decimal_schema({k: v for k, v in schema.items() if k not in mapping})
        numeric = next(item for item in result["anyOf"] if item["type"] == "number")
        self.update_with_validations(numeric, schema, mapping)
        return result


def public_schema(model):
    schema = model.model_json_schema(schema_generator=_ExactSchema)
    numbers.require_exact(schema)
    return schema


@lru_cache(maxsize=16)
def _scalar(kind):
    return TypeAdapter(kind)


_JSON_SCALARS = (date, datetime, time, timedelta, UUID, bytes, Decimal, str, int, bool)


def _scalar_type(kind):
    if get_origin(kind) is Annotated:
        kind = get_args(kind)[0]
    if kind in _JSON_SCALARS or isinstance(kind, type) and issubclass(kind, Enum):
        return kind
    return None


def _native(value, annotation):
    """Bridge JSON-only shapes before strict validation of a Decimal tree.

    Leave plugin validation to the model. A second JSON parse would turn even
    Any and union members into binary floats before plugin validators run.
    """
    if value is None:
        return None
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        return _native(value, args[0])
    if origin in (Union, UnionType):
        choices = [kind for kind in args if kind is not type(None)]
        if len(choices) == 1:
            return _native(value, choices[0])
        # Only adapt JSON scalars. Keep the complete union, including any
        # plugin validators, for the single model validation below. Decimal
        # tokens must never go through a JSON parser a second time.
        scalars = tuple(filter(None, map(_scalar_type, choices)))
        if type(value) in (str, int, bool) and scalars and type(value) not in scalars:
            try:
                return _scalar(Union[scalars]).validate_json(numbers.dumps(value), strict=True)
            except ValueError:
                pass  # Another branch, e.g. a Literal, may accept the input.
        return value
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return annotation(value)
    if annotation is Decimal and type(value) in (int, str):
        return _scalar(Decimal).validate_json(numbers.dumps(value), strict=True)
    if isinstance(value, str) and annotation in (date, datetime, time, timedelta, UUID, bytes):
        return _scalar(annotation).validate_json(numbers.dumps(value), strict=True)
    if isinstance(annotation, type) and (issubclass(annotation, BaseModel) or is_dataclass(annotation)):
        fields = record_fields(annotation)
        if getattr(annotation, "__pydantic_root_model__", False):
            return _native(value, fields["root"].annotation)
        if isinstance(value, dict):
            result = value.copy()
            for param, field in fields.items():
                for key in (*input_names(param, field), param):
                    if key in value:
                        result[key] = _native(value[key], field.annotation)
                        break
            return result
    if isinstance(value, dict) and origin in (dict, Mapping) and len(args) == 2:
        result = {}
        for name, item in value.items():
            key = int(name) if args[0] is int else _native(name, args[0])
            if key in result or (args[0] is int and str(key) != name):
                raise ValueError("Conflicting or noncanonical object key")
            result[key] = _native(item, args[1])
        return result
    if isinstance(value, list) and origin in (list, set, frozenset, tuple, Sequence) and args:
        if origin is tuple and args[-1] is not Ellipsis:
            if len(args) != len(value):
                raise ValueError("Invalid tuple length")
            return tuple(_native(item, kind) for item, kind in zip(value, args))
        items = [_native(item, args[0]) for item in value]
        if origin in (tuple, set, frozenset):
            return origin(items)
        return items
    return value


def validate_inputs(model, arguments):
    if numbers.has_decimal(arguments):
        # Isolate the comparison source from in-place plugin validators.
        return model.model_validate(_native(deepcopy(arguments), model))
    return model.model_validate_json(numbers.dumps(arguments))
