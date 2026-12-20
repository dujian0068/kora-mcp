"""Map a selected operation to a disabled HTTP tool, without trusting its servers."""

import re

from kora_mcp.core.config import json_equal, validate_config
from kora_mcp.core.errors import GatewayError
from kora_mcp.core.schema import is_integer

from .document import invalid, paths, resolve, suggested_name
from .schema import Schemas

_MAP = {"path": "path_params", "query": "query", "header": "headers"}
_SUPPORTED = ("GET", "POST", "PUT", "PATCH", "DELETE")
_FIELD = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _parameters(document, entry):
    params = entry.get("parameters", [])
    if not isinstance(params, list) or len(params) > 256:
        raise invalid("parameters 必须是最多 256 项的数组。")
    index = {}
    for item in params:
        param = resolve(document, item, "parameters")
        location, name = param.get("in"), param.get("name")
        if not isinstance(location, str) or location not in _MAP:
            raise invalid("仅支持 path、query 和 header 参数。")
        if not isinstance(name, str) or not _FIELD.fullmatch(name):
            raise invalid("请检查参数名称及长度。")
        key = location, name.lower() if location == "header" else name
        if key in index:
            raise invalid("同一位置出现重复参数。")
        index[key] = param
    return index


def _parameter_schema(param, schemas):
    location = param["in"]
    style = "form" if location == "query" else "simple"
    if ("content" in param or param.get("style", style) != style
            or param.get("allowReserved", False) is not False):
        raise invalid("参数需使用默认序列化方式和 schema 声明。")
    if type(param.get("required", False)) is not bool or location == "path" and not param.get("required"):
        raise invalid("请检查参数 required，路径参数必须为必填项。")
    schema = schemas.read(param.get("schema"))
    if (schema.get("type") not in ("string", "integer", "number", "boolean")
            or location == "path" and schema["type"] == "boolean"):
        raise invalid("路径只支持字符串和数字，查询和请求头还支持布尔值。")
    if "description" in param and "description" not in schema:
        schema["description"] = param["description"]
    return schema


def _content(record, schemas, *, output=False):
    content = record.get("content")
    if not isinstance(content, dict) or not isinstance(content.get("application/json"), dict):
        raise invalid("请求体和响应内容仅支持 application/json。")
    media = content["application/json"]
    if "encoding" in media:
        raise invalid("不支持自定义字段编码。")
    schema = schemas.read(media.get("schema"), output=output)
    if schema.get("type") != "object":
        raise invalid("请求体和响应声明的顶层必须是 JSON 对象。")
    return schema


def _inputs(entry, operation, target, schemas):
    properties, required = {}, []
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    # Overrides apply only to the same (location, name) pair.
    params = _parameters(schemas.document, entry) | _parameters(schemas.document, operation)
    for param in params.values():
        name = param["name"]
        if name in properties:
            raise invalid("不同位置的参数同名，请手工配置字段映射。")
        properties[name] = _parameter_schema(param, schemas)
        target.setdefault(_MAP[param["in"]], {})[name] = name
        if param.get("required"):
            required.append(name)
    if "requestBody" in operation:
        if target["method"] not in ("POST", "PUT", "PATCH"):
            raise invalid("该 HTTP 方法不支持请求体映射。")
        record = resolve(schemas.document, operation["requestBody"], "requestBodies")
        body_required = record.get("required", False)
        if type(body_required) is not bool:
            raise invalid("requestBody.required 必须使用布尔值。")
        body = _content(record, schemas)
        fields = body.get("properties")
        if (not fields or isinstance(body.get("additionalProperties"), dict)
                or body.keys() - {"type", "title", "description", "properties", "required", "additionalProperties"}):
            raise invalid("请求体需要明确的 properties，无法平铺对象级约束或动态字段。")
        if fields.keys() & properties.keys():
            raise invalid("请求体字段与其他参数同名，请手工配置字段映射。")
        names = body.get("required", [])
        if not isinstance(names, list) or not all(isinstance(name, str) and name in fields for name in names):
            raise invalid("请求体的必填项必须属于已声明的字段。")
        target["body"] = {key: key for key in fields}
        target["body_required"] = body_required
        if names:
            target["required_body_fields"] = names
        properties.update(fields)
        if body_required:
            required.extend(names)
        elif names:
            # A flattened optional body exists as soon as any of its keys is supplied.
            # Query, path and header arguments alone must not trigger this constraint.
            schema["if"] = {"anyOf": [{"required": [key]} for key in fields]}
            schema["then"] = {"required": names}
    if required:
        schema["required"] = required
    return schema


def _projection(schema):
    fields = schema["properties"]
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(key, str) and key in fields for key in required):
        raise invalid("响应投影无法保留全部必填字段，请在 properties 中声明对应字段。")
    minimum, maximum = schema.get("minProperties", 0), schema.get("maxProperties", len(fields))
    if (not is_integer(minimum) or not is_integer(maximum) or minimum < 0
            or max(minimum, len(required)) > maximum
            or minimum > len(fields)
            or minimum > len(required) and schema.get("additionalProperties") is not False):
        raise invalid("响应投影无法保证满足 minProperties 或 maxProperties，请核对响应字段约束。")
    # Exact-object constraints cannot survive dropping a key outside the projection.
    values = schema.get("enum", [])
    if not isinstance(values, list):
        raise invalid("响应 enum 应为数组。")
    if "const" in schema:
        values = [*values, schema["const"]]
    for value in values:
        if not isinstance(value, dict) or value.keys() - fields.keys():
            raise invalid("响应投影无法保证满足 enum 或 const，请手工配置字段映射。")
    return list(fields)


def _output(operation, target, schemas):
    responses = operation.get("responses")
    if not isinstance(responses, dict):
        raise invalid("操作需要 responses 对象。")
    outputs = []
    empty = set()
    for status, item in responses.items():
        if not isinstance(status, str) or not re.fullmatch(r"2([0-9]{2}|XX)", status):
            continue
        record = resolve(schemas.document, item, "responses")
        if "content" in record and record["content"] != {}:
            if status == "204":
                raise invalid("204 响应不能声明正文。")
            outputs.append(_content(record, schemas, output=True))
        else:
            empty.add(status)
    if not outputs and not empty:
        raise invalid("需要明确的 2xx 成功响应。")
    if empty:
        if outputs:
            raise invalid("不支持混用 JSON 和无正文的成功响应。")
        target["empty_response_statuses"] = "2XX" if "2XX" in empty else sorted(map(int, empty))
        return {"type": "object", "maxProperties": 0} if empty == {"204"} else None
    target["empty_response_statuses"] = []
    schema = outputs[0]
    if not all(json_equal(output, schema) for output in outputs[1:]):
        raise invalid("不支持多种不同的成功结果结构。")
    if schema and schema.get("properties"):
        target["response_fields"] = _projection(schema)
    return schema


def convert(document: dict, source_key: str, method: str, path: str, group_name: str,
            name: str | None = None) -> tuple[str, dict]:
    """Convert exactly one selection. Failure is scoped to the caller's operation."""
    entries = paths(document)
    if not isinstance(path, str) or path not in entries:
        raise invalid("找不到指定的操作路径。")
    entry = resolve(document, entries[path], "pathItems")
    if method not in _SUPPORTED:
        raise invalid("路径缺少可识别的操作或 HTTP 方法不受支持。")
    operation = entry.get(method.lower())
    if not isinstance(operation, dict) or "$ref" in operation:
        raise invalid("找不到指定方法或操作结构无效。")
    if name is None:
        name = suggested_name(document, method, path)
    description = operation.get("summary") or operation.get("description") or f"{method} {path}"
    if not isinstance(description, str) or len(description) > 8192:
        raise invalid("操作描述应为最多 8192 个字符的字符串。")
    target = {"method": method, "path": path}
    schemas = Schemas(document)
    config = {
        "kind": "http", "source_key": source_key, "group_name": group_name,
        "enabled": False, "side_effects": method != "GET", "description": description,
        "input_schema": _inputs(entry, operation, target, schemas),
        "output_schema": _output(operation, target, schemas), "target": target,
    }
    try:
        return name, validate_config("tools", name, config)
    except GatewayError as exc:
        if "target" in exc.message:
            raise invalid("请检查路径占位符、可映射的业务请求头和字段名称。") from None
        raise invalid("请检查工具名称、分组、描述、Schema 结构和声明大小。") from None
