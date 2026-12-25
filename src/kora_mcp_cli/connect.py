"""Onboard a managed server directly through the private gateway API."""

import asyncio
import getpass
import os
import re
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.headers import validated_headers
from kora_mcp.adapters.mcp.profiles import PROFILES
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError

from .oauth_callback import authorize

_HINTS = {
    "TARGET_DENIED": "请检查 HTTPS 地址、DNS 解析和 MCP_UPSTREAM_TARGETS 配置。内网服务需要单独放行。",
    "UNAUTHORIZED": "请检查 MCP_ADMIN_TOKEN 或 MCP_ADMIN_TOKEN_FILE。",
    "AUTH_FAILED": "上游认证失败，请核对 Token 或重新授权。",
    "FORBIDDEN": "上游权限不足，请核对授权范围和账号权限。",
    "KEY_UNAVAILABLE": "请检查网关的库外密钥配置。",
    "ENDPOINT_CONFLICT": "此地址已登记。请在停用后使用 --replace UUID 更换凭据。",
    "NAME_CONFLICT": "名称重复，请核对已有服务器或使用 --name 指定名称。",
    "OAUTH_UNSUPPORTED": "上游未提供兼容的 OAuth 配置或授权范围。",
    "INVALID_SCHEMA": "工具声明无法导入，请核对上游清单。",
    "JOB_BUSY": "服务器还有进行中的任务，请稍后重试。",
    "OAUTH_FLOW_INVALID": "授权失效，请重新发起。",
    "INVALID_CONFIG": "请检查分组、公开工具名和说明。工具名和分组名可含上游标识，公开说明中请勿包含上游标识。",
    "NOT_FOUND": "未找到该记录，请检查服务版本、管理令牌和 UUID。",
    "PRECONDITION_FAILED": "配置或清单已变化，请先重新核对。",
}


def failure(code):
    safe = code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else "INVALID_RESPONSE"
    return GatewayError(422, safe, _HINTS.get(safe, "接入未完成，请核对网关配置、上游状态和任务记录。"))


def add_command(commands):
    parser = commands.add_parser("connect", help="连接托管 MCP 服务，测试并发现工具")
    parser.add_argument("provider", choices=(*PROFILES, "custom"), help="富途或自定义服务")
    parser.add_argument("--name", help="服务器名称")
    parser.add_argument("--prefix", help="新工具建议名前缀")
    parser.add_argument("--endpoint", help="自定义 HTTPS 地址，不能包含凭据")
    parser.add_argument("--auth", choices=("oauth2", "query_token", "bearer", "api_key"))
    parser.add_argument("--scope", action="append", help="自定义服务的 OAuth 权限，可多次指定")
    parser.add_argument("--with-headers", action="store_true", help="为自定义 MCP 添加请求头，值仅通过隐藏输入或标准输入提交")
    parser.add_argument("--stdin", action="store_true", help="读取原始凭据，配合 --with-headers 时读取包含 secret 和 extra_headers 的 JSON 对象")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--replace", type=UUID, metavar="UUID", help="为已停用的同地址服务器更换连接")
    actions.add_argument("--resume", type=UUID, metavar="UUID", help="使用现有连接重新测试并发现")


def _read_credential(stdin, prompt):
    if stdin:
        raw = sys.stdin.read(65537)
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                raw = getpass.getpass(prompt + "（输入隐藏） ")
            except (getpass.GetPassWarning, EOFError):
                raise GatewayError(400, "CREDENTIAL_REQUIRED", "请在终端输入凭据或使用 --stdin。") from None
    if len(raw) > 65536:
        raise failure("BODY_TOO_LARGE")
    return raw.strip()


def _secret(stdin):
    return _validate_secret(_read_credential(stdin, "上游凭据"))


def _validate_secret(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,4096}", value)
            or "://" in value or value.startswith(("{", "["))):
        raise failure("INVALID_CONFIG")
    return value


def _with_headers(auth, stdin):
    try:
        if stdin:
            data = numbers.loads(_read_credential(True, ""))
            if not isinstance(data, dict) or set(data) != {"secret", "extra_headers"}:
                raise ValueError
            _validate_secret(data["secret"])
        else:
            data = {} if auth == "oauth2" else {"secret": _secret(False)}
            headers = {}
            while len(headers) < 16:
                key = input("附加请求头 Key（留空结束） ").strip()
                if not key:
                    break
                if key in headers:
                    raise ValueError
                headers[key] = _read_credential(False, "Value")
            data["extra_headers"] = headers
        validated_headers(data["extra_headers"], auth)
        return data
    except (ValueError, EOFError, RecursionError):
        raise GatewayError(400, "INVALID_CONFIG", "请检查主凭据和附加请求头，不能重复或覆盖协议字段。") from None


def _admin():
    url = os.getenv("MCP_ADMIN_URL", "http://127.0.0.1:8765/admin/v1").rstrip("/")
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or re.search(r"[?#\\\s]", url)
            or not (parsed.scheme == "https" or parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1"))):
        raise GatewayError(400, "TARGET_DENIED", "管理地址仅支持本机回环 HTTP 或 HTTPS。")
    token_file = os.getenv("MCP_ADMIN_TOKEN_FILE")
    token = Path(token_file).read_text().strip() if token_file else os.getenv("MCP_ADMIN_TOKEN")
    if not token or not re.fullmatch(r"[!-~]+", token):
        raise failure("UNAUTHORIZED")
    return httpx.AsyncClient(base_url=url + "/", headers={"Authorization": "Bearer " + token},
                             follow_redirects=False, trust_env=False, timeout=60)


class Admin:
    def __init__(self, client):
        self.client = client

    async def __call__(self, method, path, body=None, headers=None, **kwargs):
        response = await self.client.request(method, path, json=body, headers=headers, **kwargs)
        if response.status_code == 204:
            return {}
        data = numbers.loads(response.content)
        if not response.is_success:
            raise failure(data.get("code"))
        return data

    async def wait(self, job_id):
        async with asyncio.timeout(330):
            while True:
                job = await self("GET", "mcp-jobs/" + job_id)
                if job["status"] == "succeeded":
                    return job
                if job["status"] not in ("queued", "running"):
                    raise failure(job.get("error_code") or "CANCELLED")
                await asyncio.sleep(0.5)


async def onboard(args, api):
    profile = PROFILES.get(args.provider)
    if profile:
        if args.endpoint or args.scope or (args.auth and args.auth != profile.auth_type):
            raise GatewayError(400, "INVALID_CONFIG", "预设服务固定地址和权限。其他配置请使用 custom。")
        endpoint, auth, scopes = profile.endpoint, profile.auth_type, list(profile.scopes)
        origin, name = profile.oauth_origin, args.name or profile.name
    else:
        if not args.endpoint or not args.auth or not args.name:
            raise GatewayError(400, "INVALID_CONFIG", "自定义服务需指定 --endpoint、--auth 和 --name。")
        endpoint, auth, scopes = security.canonical(args.endpoint), args.auth, args.scope
        origin, name = "https://" + urlsplit(endpoint).netloc, args.name
    with_headers = getattr(args, "with_headers", False)
    if with_headers and (profile or args.resume):
        raise failure("INVALID_CONFIG")
    if (args.stdin and (auth == "oauth2" or args.resume)) or (auth != "oauth2" and args.scope):
        raise failure("INVALID_CONFIG")
    if args.resume or args.replace:
        path = "mcp-servers/" + str(args.resume or args.replace)
        server = await api("GET", path)
        if server["endpoint"] != endpoint or server["enabled"]:
            raise GatewayError(409, "BINDING_CONFLICT", "请确认服务器地址一致且服务器已停用。")
    if not args.resume:
        target = {"endpoint": endpoint, "auth_type": auth}
        if auth == "oauth2":
            if not scopes:
                raise GatewayError(400, "INVALID_CONFIG", "请用 --scope 明确申请的权限范围。")
            options = _with_headers(auth, False) if with_headers else {}
            proof = await authorize(api, endpoint, scopes, origin, **options)
        elif with_headers:
            proof = _with_headers(auth, args.stdin)
        else:
            proof = {"secret": _secret(args.stdin)}
        if args.replace:
            headers = {"If-Match": server["etag"]}
            preview = await api("POST", path + "/impact", {"action": "connection", **target}, headers)
            headers["X-Impact-Token"] = preview["impact_token"]
            server = await api("PUT", path + "/connection", {**target, **proof}, headers)
        else:
            prefix = args.prefix or ""
            server = await api("POST", "mcp-servers", {"name": name, "prefix": prefix, "connection": {**target, **proof}})
    path = "mcp-servers/" + server["id"]
    print("服务器 " + server["id"] + " 已保存，正在测试连接。", file=sys.stderr)
    headers = {"If-Match": server["etag"]}
    probe = await api("POST", path + "/jobs", {"kind": "probe"}, headers)
    await api.wait(probe["id"])
    impact = await api("POST", path + "/impact", {"action": "enable"}, headers)
    if impact["affected_count"]:
        print("服务器已有关联工具。请用 upstream tools 核对影响，再用 upstream enable 启用。", file=sys.stderr)
        return {"server_id": server["id"], "enabled": False, "affected_count": impact["affected_count"]}
    enabled = await api("PATCH", path + "/enabled", {"enabled": True},
                        {**headers, "X-Impact-Token": impact["impact_token"]})
    job = await api.wait(enabled["job_id"])
    page = await api("GET", "mcp-items", params={"server_id": server["id"], "limit": 20})
    return {"server_id": server["id"], "enabled": True, "discovered_count": job["tool_count"],
            "registered_count": 0, "sample": [{"item_id": item["id"], "name": item["remote_name"]}
                                              for item in page["items"]]}


async def connect(args):
    from .upstream import operate

    try:
        async with _admin() as client:
            operation = operate if args.command == "upstream" else onboard
            return await operation(args, Admin(client))
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        raise GatewayError(503, "CONNECT_FAILED", "连接未完成，请检查管理地址、任务状态和网关版本。") from None
