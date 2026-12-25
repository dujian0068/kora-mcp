"""Deployment-owned TLS destinations and encrypted MCP service credentials."""

import asyncio
import base64
import errno
import ipaddress
import json
import os
import re
import secrets
import socket
from functools import lru_cache
from urllib.parse import quote, urlsplit

import httpcore
import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from kora_mcp.adapters import diagnostics
from kora_mcp.adapters.mcp.headers import validated_headers
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError

# A NUL prefix distinguishes structured static credentials from all visible-ASCII keys.
_BUNDLE = "\x00"
BEARER_PATTERN = r"[A-Za-z0-9._~+/-]+=*"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_IPV6_UNICAST = ipaddress.ip_network("2000::/3")
_PRIVATE_RANGES = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7",
)))
_METADATA = frozenset(map(ipaddress.ip_address, ("100.100.100.200", "168.63.129.16", "fd00:ec2::254")))


def key_error():
    return GatewayError(503, "KEY_UNAVAILABLE", "服务器凭据密钥不可用。")


def denied():
    return GatewayError(422, "TARGET_DENIED", "地址或解析结果不在允许的 HTTPS 目标内。")


def sensitive_values(credential):
    if isinstance(credential, dict):
        values = (credential.get("access_token"), credential.get("refresh_token"),
                  *credential.get("extra_headers", {}).values())
    else:
        values = (credential,)
    return tuple(dict.fromkeys(part for value in values if value for part in (value, quote(value, safe=""))))


def check_public_fields(credential, *fields):
    if any(secret in field for secret in sensitive_values(credential) for field in fields):
        raise GatewayError(422, "INVALID_CONFIG", "公开配置中不得包含上游凭据。")


def key_for(key_id):
    try:
        keys = numbers.loads(os.environ.get("MCP_UPSTREAM_KEYS") or "{}")
        if not isinstance(key_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key_id):
            raise ValueError
        key = base64.b64decode(keys[key_id], validate=True)
        if len(key) == 32:
            return key
    except (TypeError, ValueError, KeyError, RecursionError):
        pass
    raise key_error()


def _aad(server):
    return numbers.dumps(["mcp-credential/1", str(server["id"]), server["endpoint"], server["auth_type"]]).encode()


def encrypt(server, value, key_id=None):
    key_id = key_id or os.getenv("MCP_UPSTREAM_KEY_ID")
    if isinstance(value, dict):
        numbers.require_exact(value)
        value = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        if server["auth_type"] in ("bearer", "api_key", "query_token"):
            value = _BUNDLE + value
        if len(value) > 32768:
            raise GatewayError(422, "INVALID_CONFIG", "上游凭据过长。")
    nonce = secrets.token_bytes(12)
    return key_id, nonce, AESGCM(key_for(key_id)).encrypt(nonce, value.encode("ascii"), _aad(server))


def decrypt(server):
    try:
        return AESGCM(key_for(server["key_id"])).decrypt(
            server["nonce"], server["ciphertext"], _aad(server)
        ).decode("ascii")
    except (InvalidTag, ValueError, TypeError, KeyError):
        raise key_error() from None


def credential(server):
    value = decrypt(server)
    static = server["auth_type"] != "oauth2"
    if static and not value.startswith(_BUNDLE):
        return value
    try:
        tokens = numbers.loads(value[1:] if static else value)
        if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
            raise ValueError
        if static:
            pattern = BEARER_PATTERN if server["auth_type"] == "bearer" else r"[!-~]+"
            if set(tokens) != {"access_token", "extra_headers"} or not re.fullmatch(pattern, tokens["access_token"]):
                raise ValueError
        if "extra_headers" in tokens:
            validated_headers(tokens["extra_headers"], server["auth_type"])
        return tokens
    except (ValueError, RecursionError, TypeError):
        raise key_error() from None


def _host_name(value):
    """Compare DNS A-labels or canonical IP literals, never resolver-specific numeric aliases."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        labels = value.split(".")
        if (len(value) > 253 or not all(_LABEL.fullmatch(label) for label in labels)
                or all(re.fullmatch(r"0x[0-9a-f]+|[0-9]+", label) for label in labels)):
            raise ValueError from None
        return value
    if getattr(address, "scope_id", None):
        raise ValueError
    return str(address)


def canonical(raw: str) -> str:
    try:
        if not raw or len(raw) > 2048 or re.search(r"[\s?#@\\%\x00-\x1f\x7f]", raw):
            raise ValueError
        parsed = urlsplit(raw)
        if (parsed.scheme != "https" or parsed.netloc.endswith(":") or "//" in parsed.path
                or set(parsed.path.split("/")) & {".", ".."}):
            raise ValueError
        url = httpx.URL(raw)
        if not url.host or url.host.endswith(".") or url.userinfo or (
                url.port is not None and not 1 <= url.port <= 65535):
            raise ValueError
        host = _host_name(url.raw_host.decode("ascii"))
        result = str(url.copy_with(host=host, path=url.path or "/"))
        if len(result) > 2048 or "%" in result:
            raise ValueError
        return result
    except (ValueError, httpx.InvalidURL, TypeError):
        raise denied() from None


@lru_cache(maxsize=1)
def _rules(raw):
    rules = numbers.loads(raw or "[]")
    # A bare list retains the existing restrict-to-rules policy. Public access is opt-in.
    public_https = False
    if isinstance(rules, dict):
        if set(rules) - {"public_https", "rules"} or type(rules.get("public_https")) is not bool:
            raise ValueError
        public_https = rules["public_https"]
        rules = rules.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError
    values = []
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"host", "port", "cidrs"}:
            raise ValueError
        host, port, networks = rule["host"], rule["port"], rule["cidrs"]
        if (not isinstance(host, str) or not host or type(port) is not int or not 0 < port <= 65535
                or not isinstance(networks, list) or not networks or not all(isinstance(n, str) for n in networks)):
            raise ValueError
        pattern = host.lower()
        if "*" in pattern and not re.fullmatch(r"\*\.[a-z0-9.-]+\.[a-z0-9-]+", pattern):
            raise ValueError
        if pattern.startswith("*."):
            suffix = _host_name(pattern[2:])
            if suffix.replace(".", "").isdigit():
                raise ValueError
        else:
            pattern = _host_name(pattern)
        values.append((pattern, port, tuple(ipaddress.ip_network(n) for n in networks)))
    return public_https, tuple(values)


def _policy(host, port):
    try:
        public_https, rules = _rules(os.getenv("MCP_UPSTREAM_TARGETS", ""))
    except (ValueError, TypeError, RecursionError):
        raise denied() from None
    matched = [net for pat, p, nets in rules if p == port and (
        pat == host or pat.startswith("*.") and host.endswith(pat[1:])) for net in nets]
    if not public_https and not matched:
        raise denied()
    return public_https, matched


def check_host(endpoint):
    url = httpx.URL(canonical(endpoint))
    host, port = url.raw_host.decode("ascii"), url.port or 443
    public_https, ranges = _policy(host, port)
    # A literal can be checked even during preflight without performing DNS.
    try:
        ip = _ip(host)
    except ValueError:
        return host, port
    if not _permitted(ip, ranges, public_https=public_https):
        raise denied()
    return host, port


def _ip(value):
    ip = ipaddress.ip_address(value)
    return getattr(ip, "ipv4_mapped", None) or ip


def _permitted(ip, ranges, *, public_https=False):
    if (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved
            or ip in _METADATA or ip in ipaddress.ip_network("0.0.0.0/8")):
        return False
    if ip.version == 6 and (ip.scope_id or ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96")):
        return False
    # Public catch-all rules must not silently authorize the private network too.
    private = next((block for block in _PRIVATE_RANGES if ip in block), None)
    if public_https and private is None:
        return ip.is_global and (ip.version == 4 or ip in _IPV6_UNICAST)
    return any(ip in net and (private is None or net.subnet_of(private)) for net in ranges)


async def addresses(host, port):
    public_https, ranges = _policy(host, port)
    try:
        async with asyncio.timeout(5):
            rows = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            )
        if not rows:
            raise OSError
    except TimeoutError:
        diagnostics.dns_failure(timeout=True)
        raise GatewayError(503, "TIMEOUT", "上游地址解析超时。") from None
    except OSError:
        diagnostics.dns_failure(timeout=False)
        raise GatewayError(503, "UNREACHABLE", "上游地址暂时无法解析。") from None
    try:
        ips = list(dict.fromkeys(_ip(row[4][0]) for row in rows))
        if not all(_permitted(ip, ranges, public_https=public_https) for ip in ips):
            raise denied()
        # A successful bind to a local interface means this address belongs to us.
        for ip in ips:
            with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET) as sock:
                try:
                    sock.bind((str(ip), 0))
                except OSError as exc:
                    if exc.errno == errno.EADDRNOTAVAIL:
                        continue
                raise denied()
        return [str(ip) for ip in ips]
    except (OSError, ValueError):
        raise denied() from None


def public_endpoint(raw, credential):
    endpoint = canonical(raw)
    check_public_fields(credential, raw, endpoint)
    return endpoint


async def check_destination(raw, credential=None):
    endpoint = public_endpoint(raw, credential)
    await addresses(*check_host(endpoint))
    return endpoint


class ApprovedNetwork(httpcore.AnyIOBackend):
    """Preserve the original host for SNI, but never resolve it again at dial time."""

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ips = await addresses(host, port)
        return await super().connect_tcp(ips[0], port, timeout, local_address, socket_options)


@lru_cache(maxsize=2)
def _trust(ca):
    context = httpx.create_ssl_context(trust_env=False)
    if ca:
        context.load_verify_locations(cafile=ca)
    return context


class UpstreamTransport(httpx.AsyncHTTPTransport):
    def __init__(self):
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=ApprovedNetwork(), ssl_context=_trust(os.getenv("MCP_UPSTREAM_CA")),
            retries=0, max_keepalive_connections=0,
        )
