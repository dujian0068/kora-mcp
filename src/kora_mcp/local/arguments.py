"""Build the public JSON contract and the corresponding Python argument model."""

import inspect
from dataclasses import is_dataclass
from decimal import Decimal
from typing import Annotated, Callable, get_args, get_origin, get_type_hints

from jsonschema.protocols import Validator
from pydantic import BaseModel, ConfigDict, TypeAdapter, create_model
from pydantic_core import SchemaValidator, core_schema
from referencing.jsonschema import DRAFT202012

from kora_mcp.core import numbers
from kora_mcp.core import schema as contracts

from .fields import decimal_validation, input_names, public_schema, record_config, record_fields
from .numeric import same_numbers


class InvalidDeclaration(ValueError):
    """Safe diagnostics about the declaration, never its values."""


def input_contract(schema):
    """Ignore documentation annotations, never property names or literal data."""
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key in ("title", "description", "$comment", "examples"):
            continue
        if key in ("properties", "$defs", "patternProperties", "dependentSchemas") and isinstance(value, dict):
            value = {name: input_contract(item) for name, item in value.items()}
        elif key in ("allOf", "anyOf", "oneOf", "prefixItems") and isinstance(value, list):
            value = [input_contract(item) for item in value]
        elif key in ("items", "additionalProperties", "not", "if", "then", "else", "contains"):
            value = input_contract(value)
        elif key == "required" and isinstance(value, list):
            value = sorted(value)
        result[key] = value
    return result


def _requires_wire_check(schema):
    return isinstance(schema, dict) and (
        bool(schema.keys() & {"const", "enum", "multipleOf", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"})
        or any(_requires_wire_check(s) for s in DRAFT202012.subresources_of(schema))
    )


def _exact_factory(factory):
    def checked(*args):
        result = factory(*args)
        numbers.require_exact(result)
        return result

    return checked


def _validate_generated_number(value, validate):
    # Pydantic can run a nested default through field validators before the
    # resulting model is visible to the caller. Compare at that boundary.
    parsed = validate(value)
    if isinstance(value, (int, Decimal)) or (isinstance(value, str) and isinstance(parsed, Decimal)):
        if not same_numbers(value, parsed):
            raise ValueError("工具参数的默认数值发生变化")
    return parsed


def _checked_schema(node, path):
    """Inspect resolved types before Pydantic reduces them to JSON numbers.

    Copy schema nodes only. Never change a nested plugin class or evaluate
    its factories while loading tools. Literal/default data is not a schema.
    """
    if isinstance(node, list):
        return [_checked_schema(child, path) for child in node]
    if isinstance(node, tuple):
        return tuple(_checked_schema(child, path) for child in node)
    if not isinstance(node, dict):
        numbers.require_exact(node)
        return node
    if node.get("type") == "float":
        raise InvalidDeclaration(f"{path} 不支持 float，小数请使用 Decimal")
    result = node.copy()
    for key, child in node.items():
        if key in ("default", "expected", "members", "metadata"):
            try:
                numbers.require_exact(child)
            except ValueError:
                raise InvalidDeclaration(f"{path} 的小数必须使用有限的 Decimal") from None
        elif key == "default_factory" and node.get("type") == "default":
            if child is float:
                raise InvalidDeclaration(f"{path} 的默认值工厂不支持 float，请使用 Decimal")
            result[key] = _exact_factory(child)
        elif key == "fields" and isinstance(child, dict):
            result[key] = {k: _checked_schema(v, f"{path}.{k}") for k, v in child.items()}
        else:
            result[key] = _checked_schema(child, path)
    if node.get("type") == "dataclass":
        # Accept JSON mappings on the native Decimal path. Field validators
        # and their individual strictness still apply inside the dataclass.
        result["strict"] = False
    if node.get("type") == "default" and "default_factory" in node:
        result["schema"] = core_schema.no_info_wrap_validator_function(_validate_generated_number, result["schema"])
    return result


def _check_models(model, prefix, seen):
    """Walk the actual nested Python declarations, including recursive models."""
    if not (isinstance(model, type) and (issubclass(model, BaseModel) or is_dataclass(model))):
        for annotation in get_args(model):
            _check_models(annotation, prefix, seen)
        return
    if model in seen:
        return
    seen.add(model)
    aliases = {}
    config = record_config(model)
    for param, field in record_fields(model).items():
        path = prefix + param
        names = input_names(param, field)
        if config.get("validate_by_name") or config.get("populate_by_name"):
            names = [*names, param]
        for name in names:
            if not isinstance(name, str):
                raise InvalidDeclaration(f"参数 {path} 的公开字段名不支持")
            if name in aliases and aliases[name] != param:
                raise InvalidDeclaration(f"参数 {path} 和 {prefix + aliases[name]} 的输入名称冲突")
            aliases[name] = param
        if not field.is_required() and field.default_factory is None:
            try:
                default = field.get_default()
                checked = TypeAdapter(field.rebuild_annotation()).validate_python(default, strict=True)
                if not same_numbers(default, checked):
                    raise ValueError
            except (ValueError, ArithmeticError):
                raise InvalidDeclaration(f"参数 {path} 的默认值不满足声明") from None
        _check_models(field.annotation, path + ".", seen)


def _check_wire_defaults(validator, contract):
    # Check the published JSON separately: Python considers True equal to 1.
    for name, schema in contract.get("properties", {}).items():
        if (isinstance(schema, dict) and "default" in schema
                and next(validator.descend(schema["default"], schema), None) is not None):
            raise InvalidDeclaration(f"参数 {name} 的默认值不满足声明")
    for nested in DRAFT202012.subresources_of(contract):
        if isinstance(nested, dict):
            _check_wire_defaults(validator, nested)


def build_arguments(
    name: str, function: Callable,
) -> tuple[type[BaseModel], dict, Validator | None]:
    hints = get_type_hints(function, include_extras=True)
    result = hints.get("return", str)
    if get_origin(result) is Annotated:
        result = get_args(result)[0]
    if result is not str:
        raise InvalidDeclaration("本地工具的返回类型必须是 str（JSON 字符串）")
    fields = {}
    for param in inspect.signature(function).parameters.values():
        if param.kind not in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY) or param.name not in hints:
            raise TypeError("本地工具需要带类型标注的命名参数")
        if param.name.startswith("_"):
            raise InvalidDeclaration(f"参数 {param.name} 无法生成公开字段")
        default = ... if param.default is param.empty else param.default
        fields[param.name] = (hints[param.name], default)
    model = create_model(name, __config__=ConfigDict(extra="forbid", strict=True, validate_default=True), **fields)
    # Keep a factory's original return value until execution can compare it
    # with its validated type. Pydantic may otherwise turn True into Literal[1].
    # Only this generated model belongs to us. Never mutate plugin classes.
    factories = [field for field in model.model_fields.values() if field.default_factory is not None]
    if factories:
        for field in factories:
            field.validate_default = False
        model.model_rebuild(force=True)
    with decimal_validation():
        try:
            core = _checked_schema(model.__pydantic_core_schema__, "参数")
            if core != model.__pydantic_core_schema__:
                # A nested model with validate_default=True can coerce a
                # factory's float to Decimal before we see it. Use the guarded
                # factories, not the plugin classes' precompiled validators.
                model.__pydantic_validator__ = SchemaValidator(core, _use_prebuilt=False)
            _check_models(model, "", set())
            contract = input_contract(public_schema(model))
        except InvalidDeclaration:
            raise
        except ValueError:
            raise InvalidDeclaration("本地工具的小数声明、默认值和约束必须使用有限的 Decimal") from None
    validator = contracts.validator(contract)
    for param in fields:
        field = model.model_fields.get(param)
        if field is None or input_names(param, field)[0] not in contract["properties"]:
            raise InvalidDeclaration(f"参数 {param} 无法生成公开字段")
    _check_wire_defaults(validator, contract)
    return model, contract, validator if _requires_wire_check(contract) else None
