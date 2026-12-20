"""Shared input checks and signed pagination for deployment-only APIs."""

import base64
import hmac
import json
import re

from starlette.requests import Request
from starlette.responses import JSONResponse

from kora_mcp.core import numbers
from kora_mcp.core.config import valid_name
from kora_mcp.core.errors import GatewayError

ROW_TAG = re.compile(r'"([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})"')


class ExactJSONResponse(JSONResponse):
    """Keep Decimal schema constraints as JSON numbers on every control API."""

    def render(self, content):
        return numbers.dumps(content).encode()


def bad_request(message):
    return GatewayError(400, "INVALID_REQUEST", message)


def boolean_filter(params, name):
    if name not in params:
        return None
    if params[name] not in ("true", "false"):
        raise bad_request(f"{name} 只接受 true 或 false。")
    return params[name] == "true"


def resource_key(name):
    if not valid_name(name):
        raise bad_request("名称无效。")
    return name


def check_preview_source(request: Request, tag: str):
    """A list-driven preview must not silently replace the selected endpoint."""
    values = request.headers.getlist("If-Source-Match")
    if not values:
        return
    if len(values) != 1 or not (match := ROW_TAG.fullmatch(values[0])):
        raise bad_request("请原样提交一个来源 ETag。")
    if match[1] != tag:
        raise GatewayError(412, "PRECONDITION_FAILED", "来源或查询范围已变化，请刷新并核对来源。")


def query_params(request, allowed):
    params = request.query_params
    if set(params) - set(allowed) or len(params.multi_items()) != len(params):
        raise bad_request("查询参数重复或不支持。")
    return params


class Page:
    """Bind the opaque keyset or upstream position to its original query."""

    def __init__(self, request, context):
        params = request.query_params
        size = params.get("limit", "50")
        if not re.fullmatch(r"[0-9]{1,3}", size) or not 1 <= int(size) <= 200:
            raise bad_request("limit 应在 1 到 200 之间。")
        self.limit = int(size)
        self.key = request.app.state.cursor_key
        self.context = json.dumps(context, sort_keys=True).encode()
        self.position = None
        if "cursor" in params:
            try:
                token = params["cursor"]
                if not re.fullmatch(r"[-_A-Za-z0-9=]{1,8192}", token):
                    raise ValueError
                raw = base64.urlsafe_b64decode(token)
                if base64.urlsafe_b64encode(raw).decode() != token:
                    raise ValueError
                payload, signature = raw[:-32], raw[-32:]
                if not hmac.compare_digest(self._sign(payload), signature):
                    raise ValueError
                self.position = json.loads(payload)
            except ValueError:
                raise bad_request("游标无效或筛选条件已变化，请从第一页开始。") from None

    def _sign(self, payload):
        return hmac.digest(self.key, self.context + b"\0" + payload, "sha256")

    def cursor(self, position):
        if position is None:
            return None
        data = json.dumps(position).encode()
        token = base64.urlsafe_b64encode(data + self._sign(data)).decode()
        if len(token) > 8192:
            raise GatewayError(502, "INVALID_CURSOR", "上游游标过长。")
        return token


def page_response(request: Request, payload: dict, *, too_large="单页数据过大，请减小 limit。") -> JSONResponse:
    # Include the signed cursor, errors and all wrapper fields in the byte count.
    response = ExactJSONResponse(payload)
    if len(response.body) > request.app.state.max_response:
        raise GatewayError(413, "CATALOG_TOO_LARGE", too_large)
    return response
