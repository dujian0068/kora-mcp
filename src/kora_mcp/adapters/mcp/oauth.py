"""Public OAuth clients for managed Streamable HTTP servers.

The manager coordinates the browser round-trip separately from MCP sessions.
Neither token exchange nor refresh can replay an MCP business request.
"""

import asyncio
import os
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
from mcp.client.auth.oauth2 import PKCEParameters
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    extract_resource_metadata_from_www_auth,
)
from mcp.shared.auth_utils import check_resource_allowed
from mcp.types import LATEST_PROTOCOL_VERSION

from kora_mcp.adapters import diagnostics
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError

from . import security
from .profiles import PROFILES

MAX_BYTES = 65536
SCOPE = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
FUTU_ACCOUNT = re.compile(r"accid:[1-9][0-9]{0,19}")


def invalid():
    return GatewayError(422, "OAUTH_UNSUPPORTED", "上游 OAuth 配置不兼容，请检查授权地址、权限范围和客户端注册方式。")


def rejected():
    return GatewayError(422, "AUTH_FAILED", "上游授权失败或已过期，请重新授权。")


def check_redirect(uri):
    # The CLI binds the exact port before requesting authorization.
    if re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{3,4}/oauth/callback", uri):
        if 1024 <= int(uri.split(":")[2].split("/")[0]) <= 65535:
            return
    if (uri.startswith("https://") and uri == os.getenv("MCP_UPSTREAM_OAUTH_REDIRECT_URI")
            and security.canonical(uri) == uri):
        return
    raise GatewayError(422, "OAUTH_REDIRECT_DENIED", "请使用本机回调或部署方指定的 HTTPS 回调地址。")


def _origin(url):
    return "https://" + urlsplit(url).netloc


def _checked(url, origin):
    if not isinstance(url, str) or _origin(security.canonical(url)) != origin:
        raise security.denied()
    security.check_host(url)
    return url


def _origins(endpoint):
    # Do not let arbitrary MCP metadata choose a different trusted provider.
    for profile in PROFILES.values():
        if profile.endpoint == endpoint:
            return profile.issuer, profile.oauth_origin
    return _origin(endpoint), _origin(endpoint)


async def _request(method, url, *, optional=False, challenge=False, **kwargs):
    """Use the same DNS pinning, allowlist and private CA as business calls."""
    security.check_host(url)
    try:
        async with asyncio.timeout(10), httpx.AsyncClient(
            transport=security.UpstreamTransport(), timeout=10, trust_env=False, follow_redirects=False,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        ) as client, client.stream(method, url, **kwargs) as response:
            if response.is_redirect:
                raise security.denied()
            if challenge:
                return extract_resource_metadata_from_www_auth(response)
            if optional and response.status_code in (404, 405):
                return None
            diagnostics.response_received(response)
            if response.status_code >= 500 or response.status_code == 429:
                raise GatewayError(503, "UNREACHABLE", "上游授权服务暂时不可用。")
            if response.status_code in (401, 403):
                raise rejected()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise invalid()
            raw = bytearray()
            async for block in response.aiter_bytes():
                if len(raw) + len(block) > MAX_BYTES:
                    raise invalid()
                raw.extend(block)
            obj = numbers.loads(raw)
            if not isinstance(obj, dict):
                raise invalid()
            if not response.is_success or "error" in obj:
                if obj.get("error") in ("invalid_grant", "invalid_token", "invalid_client", "access_denied"):
                    raise rejected()
                raise invalid()
            return obj
    except (TimeoutError, httpx.TimeoutException) as exc:
        diagnostics.failed(exc)
        raise GatewayError(503, "TIMEOUT", "上游授权服务超时。") from None
    except httpx.HTTPError as exc:
        diagnostics.failed(exc)
        raise GatewayError(503, "UNREACHABLE", "上游授权服务不可达。") from None
    except (ValueError, RecursionError, TypeError):
        raise invalid() from None


async def _first(urls, origin):
    for url in dict.fromkeys(urls):
        data = await _request("GET", _checked(url, origin), optional=True)
        if data is not None:
            return data
    raise invalid()


async def discover(endpoint, scopes, *, extra_headers=None):
    """Follow the resource challenge and bind the issuer to the approved MCP service."""
    issuer_origin, auth_origin = _origins(endpoint)
    # Extra credentials belong solely to the MCP URL, never the OAuth endpoints.
    headers = {"Accept": "application/json, text/event-stream", **(extra_headers or {})}
    challenge = await _request("POST", endpoint, challenge=True, headers=headers,
                               json={"jsonrpc": "2.0", "method": "initialize", "id": 1, "params": {
                                   "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                                   "clientInfo": {"name": "kora-mcp", "version": "1"}}})
    if extra_headers and challenge:
        security.check_public_fields({"extra_headers": extra_headers}, str(challenge))
    resource_data = await _first(build_protected_resource_metadata_discovery_urls(challenge, endpoint),
                                 _origin(endpoint))
    resource = _checked(resource_data.get("resource"), _origin(endpoint))
    issuers = resource_data.get("authorization_servers")
    if not check_resource_allowed(endpoint, resource) or not isinstance(issuers, list) or len(issuers) != 1:
        raise invalid()
    issuer = _checked(issuers[0], issuer_origin)
    metadata = await _first(build_oauth_authorization_server_metadata_discovery_urls(issuer, endpoint),
                            issuer_origin)
    if _checked(metadata.get("issuer"), issuer_origin).rstrip("/") != issuer.rstrip("/"):
        raise invalid()
    for field, required in (("code_challenge_methods_supported", "S256"),
                            ("response_types_supported", "code"), ("token_endpoint_auth_methods_supported", "none")):
        if not isinstance(metadata.get(field), list) or required not in metadata[field]:
            raise invalid()
    grants = metadata.get("grant_types_supported", ["authorization_code", "refresh_token"])
    if not isinstance(grants, list) or not all(g in grants for g in ("authorization_code", "refresh_token")):
        raise invalid()
    supported = metadata.get("scopes_supported")
    if supported is not None and (not isinstance(supported, list) or any(s not in supported for s in scopes)):
        raise invalid()
    urls = {key: _checked(metadata.get(key), auth_origin)
            for key in ("authorization_endpoint", "registration_endpoint", "token_endpoint")}
    return dict(issuer=issuer, resource=resource, **urls)


def _visible(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and re.fullmatch(r"[!-~]+", value)


async def begin(endpoint, redirect_uri, scopes, *, extra_headers=None):
    check_redirect(redirect_uri)
    if not scopes or len(scopes) > 16 or len(set(scopes)) != len(scopes) or not all(SCOPE.fullmatch(s) for s in scopes):
        raise invalid()
    async with asyncio.timeout(45):
        urls = await discover(endpoint, scopes, extra_headers=extra_headers)
        if extra_headers:
            security.check_public_fields({"extra_headers": extra_headers}, *urls.values())
        registration = await _request("POST", urls["registration_endpoint"], json={
            "client_name": "kora-mcp", "redirect_uris": [redirect_uri], "response_types": ["code"],
            "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none",
            "scope": " ".join(scopes),
        })
    client_id = registration.get("client_id")
    if (not _visible(client_id, 512) or registration.get("token_endpoint_auth_method", "none") != "none"
            or registration.get("redirect_uris", [redirect_uri]) != [redirect_uri]):
        raise invalid()
    pkce = PKCEParameters.generate()
    state = secrets.token_urlsafe(32)
    params = dict(client_id=client_id, redirect_uri=redirect_uri, state=state, resource=urls["resource"],
                  scope=" ".join(scopes), response_type="code", code_challenge=pkce.code_challenge,
                  code_challenge_method="S256")
    url = urls["authorization_endpoint"] + "?" + urlencode(params)
    flow = dict(issuer=urls["issuer"], token_endpoint=urls["token_endpoint"], resource=urls["resource"],
                client_id=client_id, redirect_uri=redirect_uri, state=state, verifier=pkce.code_verifier,
                scopes=scopes)
    if extra_headers:
        security.check_public_fields({"extra_headers": extra_headers}, url, client_id)
        flow["extra_headers"] = extra_headers
    return url, flow


def _granted_scopes(endpoint, expected, raw, *, refreshing):
    """Validate effective permissions. Never put the provider's scope string in an error."""
    parts = raw.split() if isinstance(raw, str) else []
    if not parts or len(parts) > 16:
        raise GatewayError(422, "FORBIDDEN", "上游令牌的授权范围为空或格式不受支持，网关已拒绝该令牌。")

    # Futu can qualify the selected account in the token response. Accept only
    # one concrete account alongside the exact read-only preset, never accid:*.
    # Keep the qualifier in the encrypted scope list so refresh cannot change it.
    futu = PROFILES["futu"]
    if endpoint == futu.endpoint:
        requested = set(expected)
        quote_only = set(futu.scopes)
        if refreshing and any(s.startswith("accid:") for s in expected):
            if len(parts) != len(expected) or set(parts) != requested:
                raise GatewayError(422, "FORBIDDEN", "富途续期返回的账户或权限发生变化，请重新授权。")
            return parts
        if not refreshing and requested == quote_only:
            if "accid:*" in parts:
                raise GatewayError(422, "FORBIDDEN", "富途返回了全部账户授权。请只选择一个账户和行情查询。")
            if not quote_only.issubset(parts):
                raise GatewayError(422, "FORBIDDEN", "富途令牌缺少行情查询权限，请在授权页勾选行情查询。")
            extra = [s for s in parts if s not in quote_only]
            if extra:
                if len(parts) == 2 and len(extra) == 1 and FUTU_ACCOUNT.fullmatch(extra[0]):
                    return parts
                raise GatewayError(422, "FORBIDDEN", "富途返回了额外权限或无法识别的账户范围，网关已拒绝该令牌。")

    if not set(parts) <= set(expected):
        raise GatewayError(422, "FORBIDDEN", "上游返回的授权范围与申请范围不符。")
    return parts


async def tokens(endpoint, context, *, code=None):
    issuer_origin, auth_origin = _origins(endpoint)
    _checked(context["issuer"], issuer_origin)
    target = _checked(context["token_endpoint"], auth_origin)
    if not check_resource_allowed(endpoint, context["resource"]):
        raise security.denied()
    params = dict(client_id=context["client_id"], resource=context["resource"])
    if code is None:
        if not context.get("refresh_token"):
            raise rejected()
        params.update(grant_type="refresh_token", refresh_token=context["refresh_token"])
    else:
        check_redirect(context["redirect_uri"])
        params.update(grant_type="authorization_code", code=code, code_verifier=context["verifier"],
                      redirect_uri=context["redirect_uri"])
    started = int(time.time())
    response = await _request("POST", target, data=params)
    token = response.get("access_token")
    refresh = response.get("refresh_token", context.get("refresh_token"))
    ttl = response.get("expires_in")
    if isinstance(ttl, str) and re.fullmatch(r"[0-9]{1,10}", ttl):
        ttl = int(ttl)
    if (not _visible(token, 8192) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
            or str(response.get("token_type")).lower() != "bearer" or type(ttl) is not int or not 0 < ttl <= 2**31
            or (refresh is not None and not _visible(refresh, 8192))):
        raise invalid()
    scopes = _granted_scopes(endpoint, context["scopes"], response.get("scope", " ".join(context["scopes"])),
                             refreshing=code is None)
    bundle = {key: context[key] for key in ("client_id", "issuer", "resource", "token_endpoint")}
    bundle.update(access_token=token, refresh_token=refresh, scopes=scopes,
                  refresh_at=started + ttl - min(60, ttl // 5), expires_at=started + ttl)
    if "extra_headers" in context:
        bundle["extra_headers"] = context["extra_headers"]
        security.check_public_fields(bundle, *bundle["extra_headers"])
    if len(numbers.dumps(bundle)) > 32768:
        raise invalid()
    security.check_public_fields(bundle, endpoint)
    return bundle
