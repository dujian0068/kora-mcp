"""Translate a bounded subset of Schema Objects to standalone JSON Schema."""

from kora_mcp.core import numbers
from kora_mcp.core.config import MAX_TOOL_BYTES
from kora_mcp.core.schema import is_integer

from .document import invalid, resolve

# Never publish examples, defaults, vendor metadata or executable schema hooks.
_ANNOTATIONS = {"example", "examples", "default", "deprecated", "externalDocs", "xml"}
_SIMPLE = {
    "type", "title", "description", "format", "enum", "const", "minimum", "maximum",
    "multipleOf", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
    "minItems", "maxItems", "minProperties", "maxProperties", "required",
}
_STRUCTURED = {"properties", "items", "additionalProperties", "nullable", "readOnly", "writeOnly"}
_SUPPORTED = _SIMPLE | _STRUCTURED | _ANNOTATIONS


class Schemas:
    """Enforce limits across every field and successful response of one operation."""

    def __init__(self, document: dict):
        self.document = document
        self.legacy = document["openapi"].startswith("3.0.")
        self.nodes = 0
        self.remaining = MAX_TOOL_BYTES

    def _charge(self, value: object) -> None:
        try:
            self.remaining -= len(numbers.dumps(value).encode())
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise invalid("Schema 含无效的 JSON 值。") from None
        if self.remaining < 0:
            raise invalid("展开后的 Schema 超过 64 KiB。")

    def read(self, value: object, *, output: bool = False, depth: int = 0) -> dict:
        self.nodes += 1
        if depth > 24 or self.nodes > 512:
            raise invalid("Schema 引用成环、嵌套超过 24 层或展开后超过 512 个节点。")
        raw = resolve(self.document, value, "schemas")
        if any(key not in _SUPPORTED and not key.startswith("x-") for key in raw):
            raise invalid("Schema 含不支持的关键字，例如组合类型、正则或外部引用。")
        if any(type(raw.get(flag, False)) is not bool for flag in ("nullable", "readOnly", "writeOnly")):
            raise invalid("nullable、readOnly 和 writeOnly 必须使用布尔值。")
        if (output and raw.get("writeOnly")) or (not output and raw.get("readOnly")):
            raise invalid("不支持在此处映射只写的响应字段或只读的请求字段。")

        result = {key: item for key, item in raw.items() if key in _SIMPLE}
        self._charge(result)
        if "type" not in raw and "properties" in raw:
            result["type"] = "object"
        if self.legacy:
            if isinstance(result.get("type"), list):
                raise invalid("OpenAPI 3.0 的 type 需要单个类型。")
            if raw.get("nullable"):
                if "type" not in result:
                    raise invalid("nullable 需要显式类型。")
                result["type"] = [result["type"], "null"]
            for bound in ("minimum", "maximum"):
                key = "exclusive" + bound.title()
                if key not in result:
                    continue
                if type(result[key]) is not bool or result[key] and bound not in result:
                    raise invalid("OpenAPI 3.0 的开区间声明无效。")
                if result.pop(key):
                    result[key] = result.pop(bound)
        elif "nullable" in raw:
            raise invalid("OpenAPI 3.1 请用 type 数组声明可空字段。")

        if "properties" in raw:
            self._properties(result, raw["properties"], output, depth)
        if "items" in raw:
            result["items"] = self.read(raw["items"], output=output, depth=depth + 1)
        if "additionalProperties" in raw:
            extra = raw["additionalProperties"]
            result["additionalProperties"] = extra if type(extra) is bool else self.read(
                extra, output=output, depth=depth + 1)
        return result

    def _properties(self, result, properties, output, depth):
        if not isinstance(properties, dict) or len(properties) > 256:
            raise invalid("properties 必须是最多 256 个字段的对象。")
        omitted = set()
        result["properties"] = fields = {}
        for key, value in properties.items():
            self._charge(key)
            field = resolve(self.document, value, "schemas")
            if field.get("readOnly") and field.get("writeOnly"):
                raise invalid("字段不能同时标记为只读和只写。")
            # Top-level request mapping and response projection can really omit
            # these keys. Nested objects pass through untouched, so fail closed.
            if depth == 0 and field.get("writeOnly" if output else "readOnly") is True:
                omitted.add(key)
                continue
            fields[key] = self.read(field, output=output, depth=depth + 1)
        if omitted and not fields:
            raise invalid("过滤只读或只写字段后没有可映射字段。")
        if omitted and "required" in result:
            required = result["required"]
            if not isinstance(required, list) or not all(isinstance(name, str) for name in required):
                raise invalid("required 必须是字段名数组。")
            result["required"] = [name for name in required if name not in omitted]
        if output and omitted and "minProperties" in result:
            minimum = result["minProperties"]
            if not is_integer(minimum) or minimum < 0 or minimum > len(result.get("required", [])):
                raise invalid("移除只写字段后，响应投影无法保证满足 minProperties。")
