"""Validate HTTP mappings, encode tool arguments and project JSON responses."""

import os
import re
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError

from . import outbound
from .output import process_output

_Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+$", max_length=128)]
_SuccessCode = Annotated[int, Field(ge=200, le=299)]
_Placeholder = re.compile(r"\{([A-Za-z0-9_.-]+)\}")
_HEADER = re.compile(r"X-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", re.I | re.ASCII)
_STANDARD_HEADERS = {"accept-language", "content-language", "idempotency-key"}
_RESERVED = re.compile(
    r"auth|cookie|credential|token|secret|password|api-?key|forward|proxy|override|original|rewrite"
    r"|client-ip|real-ip|remote-(?:ip|user)|http-method|user-id|session|signature|^x-mcp-"
)


def _check_headers(mapping):
    seen = set()
    for key in mapping:
        name = key.lower()
        if name in seen or (name not in _STANDARD_HEADERS and
                            (not _HEADER.fullmatch(key) or _RESERVED.search(name))):
            raise ValueError("请求头名称重复或不允许映射")
        seen.add(name)


def _header_value(value):
    if type(value) not in (str, int, Decimal, bool):
        raise ToolError("INVALID_ARGUMENT", "请求头参数必须为字符串、布尔值或数字")
    text = str(value).lower() if type(value) is bool else str(value)
    if not (1 <= len(text) <= 4096 and text.isascii() and text.isprintable() and text == text.strip()):
        raise ToolError("INVALID_ARGUMENT", "请求头参数必须为无首尾空格的可见 ASCII，最多 4096 字符")
    return text


class HttpTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(pattern=r"^/[A-Za-z0-9_./{}~-]*$", max_length=2048)
    path_params: dict[_Name, _Name] = Field(default_factory=dict)
    query: dict[_Name, _Name] = Field(default_factory=dict)
    headers: dict[_Name, _Name] = Field(default_factory=dict, min_length=1, max_length=32)
    body: dict[_Name, _Name] = Field(default_factory=dict)
    # Existing hand-written mappings send {} when no body keys are provided.
    body_required: bool = True
    required_body_fields: list[_Name] = Field(default_factory=list)
    response_fields: list[_Name] | None = Field(None, min_length=1)
    # Legacy targets recognize an empty 204. OpenAPI supplies its own explicit
    # status list, including [] when the operation requires a JSON response.
    empty_response_statuses: list[_SuccessCode] | Literal["2XX"] = Field(default_factory=lambda: [204])

    @model_validator(mode="after")
    def check_mapping(self):
        _check_headers(self.headers)
        if "//" in self.path or any(part in (".", "..") for part in self.path.split("/")):
            raise ValueError("HTTP 路径不合法")
        if set(_Placeholder.findall(self.path)) != self.path_params.keys():
            raise ValueError("HTTP 路径变量与映射不匹配")
        if re.search(r"[{}]", _Placeholder.sub("", self.path)):
            raise ValueError("HTTP 路径模板不合法")
        if self.body and self.method not in ("POST", "PUT", "PATCH"):
            raise ValueError("该 HTTP 方法不支持请求体映射")
        if not self.body and {"body_required", "required_body_fields"} & self.model_fields_set:
            raise ValueError("请先声明请求体映射")
        required = set(self.required_body_fields)
        if len(required) != len(self.required_body_fields) or not required.issubset(self.body):
            raise ValueError("请求体的必填项须为不重复的映射字段")
        if "response_fields" in self.model_fields_set and self.response_fields is None:
            raise ValueError("响应字段必须是非空列表")
        statuses = self.empty_response_statuses
        if statuses != "2XX" and len(set(statuses)) != len(statuses):
            raise ValueError("允许空正文的响应状态码不能重复")
        return self


def _path_value(value: object) -> str:
    if type(value) not in (str, int, Decimal) or not str(value):
        raise ToolError("INVALID_ARGUMENT", "路径参数必须为非空字符串或数字")
    text = str(value)
    if re.search(r"[%\\\x00-\x1f]", text) or any(part in (".", "..") for part in text.split("/")):
        raise ToolError("INVALID_ARGUMENT", "路径参数不合法")
    return quote(text, safe="")


def _mapped_request(endpoint: str, mapping: HttpTarget, arguments: dict) -> tuple[str, bytes | None, dict]:
    # Repeated mappings can amplify a small input. Charge each encoded field
    # before concatenating the URL or materialising the complete JSON document.
    remaining = int(os.getenv("MCP_MAX_OUTBOUND_BYTES", "1048576"))

    def charge(size):
        nonlocal remaining
        remaining -= size
        if remaining < 0:
            raise ToolError("INVALID_ARGUMENT", "映射后的请求超出字节限制")

    def substitute(match):
        key = mapping.path_params[match[1]]
        if key not in arguments:
            raise ToolError("INVALID_ARGUMENT", f"缺少路径参数 {key}")
        encoded = _path_value(arguments[key])
        charge(len(encoded))
        return encoded

    endpoint = endpoint.rstrip("/")
    charge(len(endpoint.encode()) + len(_Placeholder.sub("", mapping.path)))
    path = _Placeholder.sub(substitute, mapping.path)
    query = []
    for key, field in mapping.query.items():
        if field not in arguments:
            continue
        value = arguments[field]
        if type(value) not in (bool, str, int, Decimal):
            raise ToolError("INVALID_ARGUMENT", "查询参数必须为字符串、布尔值或数字")
        item = str(httpx.QueryParams({key: value}))
        charge(1 + len(item))
        query.append(item)
    url = endpoint + path + (("?" + "&".join(query)) if query else "")
    headers = {"Accept": "application/json"}
    for key, field in mapping.headers.items():
        if field in arguments:
            text = _header_value(arguments[field])
            charge(len(key) + len(text) + 4)  # name, ": ", value and CRLF
            headers[key] = text
    if not mapping.body or (not mapping.body_required and arguments.keys().isdisjoint(mapping.body.values())):
        return url, None, headers
    if any(mapping.body[key] not in arguments for key in mapping.required_body_fields):
        raise ToolError("INVALID_ARGUMENT", "缺少请求体必填字段")

    charge(2)
    fields = []
    for key, field in mapping.body.items():
        if field not in arguments:
            continue
        value = numbers.dumps(arguments[field]).encode()
        # Mapping keys are restricted to ASCII letters, digits and ._-, so
        # their lengths are exact and no JSON escapes are needed.
        charge(len(key) + 3 + len(value) + bool(fields))
        fields.append(b'"' + key.encode() + b'":' + value)
    headers["Content-Type"] = "application/json"
    return url, b"{" + b",".join(fields) + b"}", headers


def _response_text(raw: bytes, fields: list[str] | None) -> str:
    text = raw.decode("utf-8")
    if fields is None:
        return text
    data = numbers.loads(text)
    if not isinstance(data, dict):
        raise ToolError("OUTPUT_INVALID", "上游未返回预期对象")
    return numbers.dumps({key: data[key] for key in fields if key in data})


async def invoke(endpoint: str, token: str | None, mapping: HttpTarget, arguments: dict) -> str:
    url, body, headers = _mapped_request(endpoint, mapping, arguments)
    async with outbound.client(token, mcp=False) as client:
        try:
            request = client.build_request(mapping.method, url, content=body, headers=headers)
        except httpx.InvalidURL:
            raise ToolError("INVALID_ARGUMENT", "映射后的请求地址无效或过长") from None
        response = await client.send(request)
        response.raise_for_status()
        statuses = mapping.empty_response_statuses
        if not response.content and (statuses == "2XX" or response.status_code in statuses):
            return "{}"
    return await process_output(_response_text, response.content, mapping.response_fields)
