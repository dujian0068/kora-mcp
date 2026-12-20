"""Deployment declarations. This module never validates a tool's business arguments."""

import os
import re
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

import httpx
import yaml
from jsonschema import SchemaError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from referencing import Registry
from referencing.exceptions import CannotDetermineSpecification, Unresolvable
from referencing.jsonschema import DRAFT202012

from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError
from kora_mcp.core.schema import check_schema

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Ref = Annotated[str, Field(pattern=r"^env:[A-Z_][A-Z0-9_]{0,127}$")]
MAX_CONFIG_BYTES = 1024 * 1024
MAX_TOOL_BYTES = 64 * 1024
MAX_CONFIG_SCALE = 324
MAX_CONFIG_EXPONENT = 308


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Group(StrictModel):
    enabled: bool


class Options(StrictModel):
    binding_mode: Literal["shared"] = "shared"


class _SourceRefs(StrictModel):
    endpoint_ref: Ref
    secret_ref: Ref | None = None


class SourceBinding(_SourceRefs):
    kind: Literal["http", "mcp"]


class Source(_SourceRefs):
    kind: Literal["http", "mcp", "database"]
    options: Options = Field(default_factory=Options)


_BINDINGS = TypeAdapter(dict[Key, SourceBinding])
_RESERVED_REFS = ("env:MCP_", "env:POSTGRES_", "env:PGPASSWORD", "env:PGPASSFILE", "env:DATABASE_URL")


@lru_cache(maxsize=1)
def _load_bindings(text: str) -> dict[str, SourceBinding]:
    """Cache deployment references only. Secret and URL values are always resolved afresh."""
    records = _BINDINGS.validate_python(numbers.loads(text), strict=True)
    for binding in records.values():
        refs = (binding.endpoint_ref, binding.secret_ref or "")
        if refs[0] == refs[1] or any(ref.startswith(_RESERVED_REFS) for ref in refs):
            raise ValueError
    return records


def _bindings() -> dict[str, SourceBinding]:
    try:
        return _load_bindings(os.getenv("MCP_SOURCE_BINDINGS", "").strip() or "{}")
    except (ValueError, RecursionError):
        raise ValueError("MCP_SOURCE_BINDINGS 配置无效。") from None


def validate_source_bindings() -> None:
    from kora_mcp.adapters import database

    try:
        _bindings()
    except ValueError:
        raise _invalid("请检查 MCP_SOURCE_BINDINGS 的来源名称、协议和环境变量引用。") from None
    try:
        database.validate_bindings()
    except ValueError:
        raise _invalid("请检查 MCP_DATABASE_BINDINGS 的来源、数据范围与查询定义。") from None


def resolve_source(key: str, source: Source, *, registration: bool = False) -> tuple[str, str | None] | None:
    """Validate the whole approved source, never mix standalone credential references."""
    if source.kind == "database":
        raise ValueError
    refs = source.endpoint_ref, source.secret_ref or ""
    if not valid_name(key) or any(ref.startswith(_RESERVED_REFS) for ref in refs):
        raise ValueError
    approved = _bindings().get(key)
    if approved is not None:
        if (approved.kind != source.kind or approved.endpoint_ref != source.endpoint_ref
                or approved.secret_ref != source.secret_ref):
            raise ValueError
    elif source.secret_ref is not None:
        # Flat allowlists may only configure credential-free endpoints.
        raise ValueError
    elif source.endpoint_ref[4:] not in {s.strip() for s in os.getenv("MCP_SOURCE_REFS", "").split(",")}:
        if registration:
            return None
        raise ValueError

    endpoint = os.getenv(source.endpoint_ref[4:])
    if not endpoint and registration and source.secret_ref is None:
        return None
    if not endpoint or re.search(r"[?#\\\s\x00-\x1f\x7f]", endpoint):
        raise ValueError
    url = httpx.URL(endpoint)
    if (url.scheme not in ("http", "https") or not url.host or url.userinfo
            or (url.port is not None and not 1 <= url.port <= 65535)):
        raise ValueError
    token = None
    if source.secret_ref is not None:
        if url.scheme != "https":
            raise ValueError
        token = os.getenv(source.secret_ref[4:], "")
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError
    return str(url), token


def default_timeout() -> int:
    value = int(os.getenv("MCP_DEFAULT_TIMEOUT_MS", "10000"))
    if not 1 <= value <= 300_000:
        raise ValueError("MCP_DEFAULT_TIMEOUT_MS must be between 1 and 300000")
    return value


class Tool(StrictModel):
    group_name: Key
    kind: Literal["local", "http", "mcp", "database"]
    source_key: Key | None = None
    description: str = Field(min_length=1, max_length=8192)
    enabled: bool = False
    timeout_ms: int = Field(default_factory=default_timeout, ge=1, le=300_000)
    side_effects: bool
    input_schema: dict
    output_schema: dict | None = None
    target: dict


_MODELS = {"groups": Group, "sources": Source, "tools": Tool}


def valid_name(value: object) -> bool:
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def _invalid(message: str) -> GatewayError:
    return GatewayError(422, "INVALID_CONFIG", message)


def config_decimal(text: str) -> Decimal:
    """Keep the registry's decimal range, without rounding the significand.

    Bound exponent expansion before JSONB materializes the value in fixed
    notation. The business wire and numeric column strings have no such limit.
    """
    try:
        value = numbers.decimal_number(text)
        if value.is_zero():
            return Decimal(0)
        if value.as_tuple().exponent >= -MAX_CONFIG_SCALE and value.adjusted() <= MAX_CONFIG_EXPONENT:
            return value
    except ValueError:
        pass
    raise _invalid(f"配置小数超出精度范围，最多支持小数点后 {MAX_CONFIG_SCALE} 位，"
                   f"最高有效位的十进制指数不能超过 {MAX_CONFIG_EXPONENT}。")


def json_equal(left, right) -> bool:
    """JSON numbers compare by value, but booleans are a distinct JSON type."""
    if isinstance(left, float) or isinstance(right, float):
        return False
    if type(left) in (int, Decimal) and type(right) in (int, Decimal):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(json_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _check_json(obj: object, depth: int = 0) -> int:
    """Validate the tree and account for extra bytes when JSONB expands exponents."""
    if depth > 48:
        raise ValueError
    expansion = 0
    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str) or "\0" in key:
                raise ValueError
            expansion += _check_json(value, depth + 1)
    elif isinstance(obj, list):
        for value in obj:
            expansion += _check_json(value, depth + 1)
    elif isinstance(obj, str) and "\0" in obj:
        raise ValueError
    elif isinstance(obj, Decimal):
        token = str(obj)
        number = config_decimal(token)
        if "E" in token or "e" in token:
            expansion = max(0, len(format(number, "f")) - len(token))
    return expansion


_REFS = ("$ref", "$dynamicRef", "$recursiveRef")


def check_refs(schema: dict) -> None:
    """Resolve local references without following them recursively or loading URLs."""
    try:
        # Traverse schema locations only. An example containing a property
        # called "$ref" is literal data, not a reference to another document.
        locations, pending = set(), [schema]
        has_refs = False
        while pending:
            current = pending.pop()
            if isinstance(current, dict):
                has_refs = has_refs or any(key in current for key in _REFS)
                pending.extend(DRAFT202012.subresources_of(current))
            elif not isinstance(current, bool):
                raise ValueError
            locations.add(id(current))
        if not has_refs:
            return

        root = DRAFT202012.create_resource(schema)
        uri = root.id() or ""
        registry = Registry().with_resource(uri, root).crawl()
        nodes = [(root, registry.resolver(uri))]
        while nodes:
            resource, resolver = nodes.pop()
            if isinstance(resource.contents, bool):
                continue
            for key in _REFS:
                if key not in resource.contents:
                    continue
                ref = resource.contents[key]
                if not isinstance(ref, str) or not ref.startswith("#"):
                    raise ValueError
                if id(resolver.lookup(ref).contents) not in locations:
                    raise ValueError
            for child in resource.subresources():
                nodes.append((child, resolver.in_subresource(child)))
    except (Unresolvable, CannotDetermineSpecification, LookupError, TypeError, AttributeError, RecursionError):
        raise ValueError("无效的文档内 Schema 引用") from None


def check_tool_schema(schema: dict) -> None:
    """Apply the same declaration checks on publication and on lookup."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("需要对象型 JSON Schema")
    try:
        check_schema(schema)
        check_refs(schema)
    except (SchemaError, ValueError, TypeError, LookupError, RecursionError, ArithmeticError):
        raise ValueError("工具 Schema 或文档内引用无效") from None


def validate_config(resource: str, key: str, config: dict) -> dict:
    if not valid_name(key) or resource not in _MODELS:
        raise _invalid("名称只能使用 1–64 个英文字母、数字、下划线或短横线。")
    if resource == "tools" and key == "server_status":
        raise _invalid("server_status 是保留名称。")
    try:
        expansion = _check_json(config)
        encoded = numbers.dumps(config).encode()
        if resource == "tools" and len(encoded) + expansion > MAX_TOOL_BYTES:
            raise _invalid(f"tools.{key} 的工具声明超过 64 KiB。")
        data = _MODELS[resource].model_validate(config)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field = ".".join(str(k) for k in error["loc"] if k in _MODELS[resource].model_fields)
        raise _invalid(f"{resource}.{key} 的 {field or '配置'} 缺失、类型错误或不支持。") from None
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise _invalid(f"{resource}.{key} 请使用有效的 JSON 数据类型。") from None

    if isinstance(data, Source) and data.kind == "database":
        from kora_mcp.adapters import database

        try:
            database.resolve(key, data)
        except ValueError:
            raise _invalid(f"sources.{key} 的只读数据库绑定或连接引用无效。") from None
    elif isinstance(data, Source):
        try:
            resolve_source(key, data, registration=True)
        except (ValueError, httpx.InvalidURL):
            raise _invalid(f"sources.{key} 的来源绑定或端点无效。携带凭据时须使用已批准的 HTTPS 来源。") from None
    if isinstance(data, Tool):
        from kora_mcp import local
        from kora_mcp.adapters import database, validate_target

        if (data.kind == "local") != (data.source_key is None):
            raise _invalid(f"{key} 本地工具不能指定来源，远程工具必须指定来源。")
        if not data.description.strip():
            raise _invalid(f"{key} 工具描述不能为空。")
        try:
            for schema in (data.input_schema, data.output_schema):
                if schema is not None:
                    check_tool_schema(schema)
        except ValueError:
            raise _invalid(f"{key} 需要合法的对象型 JSON Schema，仅允许指向有效目标的文档内引用。") from None
        try:
            target = validate_target(data.kind, data.target)
        except (ValueError, TypeError, KeyError):
            raise _invalid(f"{key} 的 target 映射不合法或处理器未安装。") from None
        if data.kind == "local":
            handler = data.target["handler"]
            if not local.accepts_tool_name(handler, key):
                raise _invalid(f"{key} 的处理器已由本地代码指定，不能更换。")
            if not local.input_matches(handler, data.input_schema, data.side_effects):
                raise _invalid(f"{key} 输入声明或副作用标记与本地处理器不匹配，请重新发现并核对。")
        if data.kind == "database":
            try:
                database.check_tool(data.source_key, target, data.input_schema, data.side_effects)
            except (TypeError, ValueError):
                raise _invalid(f"{key} 请核对只读查询、参数映射、必填字段和行数上限。"
                               "筛选参数仅支持 string、integer 和 boolean，精确小数请用 string。") from None
        if len(numbers.dumps(data.model_dump()).encode()) + expansion > MAX_TOOL_BYTES:
            raise _invalid(f"tools.{key} 的工具声明超过 64 KiB。")
    return data.model_dump()


class _Loader(yaml.SafeLoader):
    def config_decimal(self, node):
        return config_decimal(self.construct_scalar(node).replace("_", ""))

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise _invalid("配置文件不允许使用 YAML 别名。")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise _invalid(f"第 {key_node.start_mark.line + 1} 行的键重复或不是字符串。")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


YAML_DECIMAL = re.compile(
    r"^[+-]?(?:(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+|\.(?i:inf|nan))$"
)
_Loader.add_constructor("tag:yaml.org,2002:float", _Loader.config_decimal)
# PyYAML's default resolver misses unquoted exponents such as 1e-4.
_Loader.add_implicit_resolver("tag:yaml.org,2002:float", YAML_DECIMAL, None)


def schema_literal_counts(data: dict) -> dict[str, int]:
    """Report the types of decimal-looking YAML scalars without echoing values."""
    counts = {"number": 0, "string": 0}

    def visit(value):
        if isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, Decimal):
            counts["number"] += 1
        elif isinstance(value, str) and YAML_DECIMAL.fullmatch(value):
            counts["string"] += 1

    for tool in data.get("tools", {}).values():
        if isinstance(tool, dict):
            visit(tool.get("input_schema"))
            visit(tool.get("output_schema"))
    return counts if any(counts.values()) else {}


def load_yaml(text: str) -> dict:
    if len(text.encode()) > MAX_CONFIG_BYTES:
        raise GatewayError(413, "CONFIG_TOO_LARGE", "配置文件超过 1 MiB。")
    try:
        data = yaml.load(text, Loader=_Loader)
        _check_json(data)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, OverflowError):
        raise _invalid("请检查 YAML 语法、缩进和嵌套深度。") from None
    if (not isinstance(data, dict) or not data or data.keys() - _MODELS.keys()
            or any(not isinstance(entries, dict) for entries in data.values())):
        raise _invalid("配置文件仅支持按名称组织的 groups、sources、tools。")
    return data


def read_config_file(path) -> tuple[dict, bytes]:
    """Read once so preview confirmation and parsing cover exactly the same bytes."""
    with path.open("rb") as stream:
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise GatewayError(413, "CONFIG_TOO_LARGE", "配置文件超过 1 MiB。")
    return load_yaml(raw.decode("utf-8")), raw


def read_config(path) -> dict:
    return read_config_file(path)[0]
