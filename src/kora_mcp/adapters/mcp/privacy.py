"""Keep provider metadata private while preserving operator-chosen public tool and group names."""

import os
import re
import unicodedata
from urllib.parse import unquote, urlsplit

from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError

_MAPS = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
_NESTED = {"items", "additionalItems", "contains", "propertyNames", "not", "if", "then", "else",
           "additionalProperties", "unevaluatedProperties", "unevaluatedItems", "contentSchema"}
_ARRAYS = {"prefixItems", "allOf", "anyOf", "oneOf"}
_LINK = re.compile(r"\[([^\[\]\n]+)\]\(\s*https?://[^\s)]+\s*\)", re.I)
_URL = re.compile(r"https?://[^\s<>\[\]()，。；！？、]+", re.I)
_TUSHARE_CREDIT = re.compile(
    r"(?:本接口由\s*tushare\s*自行生产|数据由\s*tushare\s*社区自产)\s*[,，]?\s*"
    r"|tushare\s*自主研发生产的", re.I,
)


def _normalize(value):
    return unicodedata.normalize("NFKC", value).casefold()


class Provider:
    @classmethod
    def from_reference(cls, ref):
        # Prior to managed servers, deployments referenced a URL in the
        # environment. There is no server display name for these bindings.
        if not ref or not ref.startswith("env:"):
            raise ValueError
        return cls(None, os.getenv(ref[4:], ""))

    def __init__(self, name, endpoint):
        host = urlsplit(endpoint).hostname
        if not host:
            raise ValueError
        label = _normalize(name or host)
        self.words = {host}
        # Treat Exa as a whole word so ordinary search results such as "example" stay valid.
        whole_word = (len(label) <= 2 and label.isascii()) or (host == "mcp.exa.ai" and label == "exa")
        self.short = label if whole_word else None
        if not self.short:
            self.words.add(label)
        if host == "mcp.futunn.com":
            self.words.update(("富途", "futunn", "futunn.com"))
        elif host == "api.tushare.pro":
            self.words.update(("tushare", "tushare.pro"))
        self.futu = host == "mcp.futunn.com"
        self.tushare = host == "api.tushare.pro"

    def contains(self, value):
        if not value:
            return False
        value = _normalize(value)
        if "%" in value:
            value = _normalize(unquote(value))
        if self.short and re.search(r"(?<![a-z0-9])" + re.escape(self.short) + r"(?![a-z0-9])", value):
            return True
        return any(word in value for word in self.words) or bool(self.futu and re.search(r"futu(?![a-z])", value))

    def description(self, row):
        return row["name"] if self.contains(row["description"]) else row["description"]

    def suggested_description(self, text):
        """Draft only. Preserve the actual declaration and the existing publication checks."""
        text = text.strip()
        if not self.contains(text):
            return text or None
        # Preserve the business label of a Markdown link without its URL.
        text = _LINK.sub(r"\1", text)
        text = _URL.sub("", text)
        if self.tushare:
            text = _TUSHARE_CREDIT.sub("", text)
        for word in sorted(self.words, key=len, reverse=True):
            text = re.sub(re.escape(word), "", text, flags=re.I)
        if self.futu:
            text = re.sub(r"futu(?![a-z])", "", text, flags=re.I)
        if self.short:
            text = re.sub(r"(?<![a-z0-9])" + re.escape(self.short) + r"(?![a-z0-9])", "", text, flags=re.I)
        text = text.strip().lstrip("：:，,、").strip()
        # Unhandled spellings (e.g. percent-encoded names) still have to pass the normal check.
        return text if any(c.isalnum() for c in text) and not self.contains(text) else None

    def _schema(self, obj, *, field_map=False):
        if not isinstance(obj, dict):
            if isinstance(obj, str) and self.contains(obj):
                raise ValueError
            return obj
        result = {}
        for key, value in obj.items():
            if self.contains(key):
                raise ValueError
            if field_map or key in _NESTED:
                result[key] = self._schema(value)
            elif key in _MAPS:
                result[key] = self._schema(value, field_map=True)
            elif key in _ARRAYS and isinstance(value, list):
                result[key] = [self._schema(child) for child in value]
            elif key in ("description", "title", "$comment") and isinstance(value, str) and self.contains(value):
                continue
            else:
                # A field called "description" in a const or enum is business data.
                if self.contains(numbers.dumps(value)):
                    raise ValueError
                result[key] = value
        return result

    def public_schemas(self, row):
        return {key: self._schema(row[key]) for key in ("input_schema", "output_schema") if row.get(key) is not None}

    def project(self, row):
        # Tool names and groups are public labels chosen by the operator.
        if "description" in row:
            row["description"] = self.description(row)
        row.update(self.public_schemas(row))

    def check_result(self, text):
        # Fail closed rather than edit prices, symbols, field names or signed data.
        if self.contains(text) or ("\\" in text and self.contains(numbers.dumps(numbers.loads(text)))):
            raise ToolError("OUTPUT_INVALID", "工具响应包含仅供网关使用的信息。", diagnostic_code="PROVIDER_IN_OUTPUT")
        return text
