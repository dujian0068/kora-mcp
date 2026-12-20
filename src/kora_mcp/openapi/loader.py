"""Decode a pasted document without YAML 1.1 key, date or octal coercions."""

import re

import yaml

from kora_mcp.core import numbers
from kora_mcp.core.config import MAX_CONFIG_BYTES, YAML_DECIMAL, _check_json, _Loader, config_decimal
from kora_mcp.core.errors import GatewayError

from .document import invalid, paths


class _DocumentLoader(_Loader):
    yaml_implicit_resolvers = {}
    nodes = 0

    def compose_node(self, parent, index):
        # Small scalar strings can otherwise build a very large YAML node tree
        # before the document-wide limits are checked.
        self.nodes += 1
        if self.nodes > 65536:
            raise invalid("YAML 超过 65536 个节点，请拆分文档。")
        if getattr(self.peek_event(), "tag", None) is not None:
            raise invalid("OpenAPI 文档不接受显式 YAML 标签。")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        # OpenAPI response codes, property names and path keys are all strings.
        # Preserve their spelling before the common duplicate check.
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value == "<<":
                raise invalid("OpenAPI 文档需要普通字符串键。")
            key.tag = "tag:yaml.org,2002:str"
        return super().construct_mapping(node, deep)


for _kind, _pattern in {
    "null": r"^(?:null|)$",
    "bool": r"^(?:true|false)$",
    "int": r"^-?(?:0|[1-9][0-9]*)$",
    "float": YAML_DECIMAL,
}.items():
    _DocumentLoader.add_implicit_resolver(f"tag:yaml.org,2002:{_kind}", re.compile(_pattern), None)


def load_document(text: str) -> dict:
    """Parse raw JSON or YAML once. Neither loader fetches referenced content."""
    if not isinstance(text, str):
        raise invalid("请输入 JSON 或 YAML 文档。")
    try:
        if len(text.encode()) > MAX_CONFIG_BYTES:
            raise invalid("OpenAPI 文档超过 1 MiB。")
        text = text.removeprefix("\ufeff")
        if text.lstrip().startswith("{"):
            data = numbers.loads(text, parse_decimal=config_decimal)
        else:
            data = yaml.load(text, Loader=_DocumentLoader)
        _check_json(data)
        numbers.dumps(data).encode()
    except GatewayError as exc:
        raise invalid(exc.message) from None
    except (yaml.YAMLError, ValueError, TypeError, RecursionError, OverflowError):
        raise invalid("请检查文档语法、重复键、数值精度和嵌套深度。") from None
    paths(data)
    return data
