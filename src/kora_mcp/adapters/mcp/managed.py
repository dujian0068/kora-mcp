"""Execute managed calls using the same approved route until dispatch."""

import asyncio
import time

from kora_mcp.adapters import diagnostics
from kora_mcp.adapters.output import process_output
from kora_mcp.core.errors import GatewayError, InvalidRoute, ToolError

from . import oauth, security
from .client import Exchange, fault
from .privacy import Provider


async def credential(store, server):
    """Resolve one credential for a probe, scan or invocation before dispatch."""
    current = server
    async with asyncio.timeout(min(25, server["timeout_ms"] / 1000)):
        while True:
            value = security.credential(current)
            if current["auth_type"] != "oauth2":
                return value
            timestamp = value["refresh_at"] if value.get("refresh_token") else value["expires_at"]
            if time.time() < timestamp:
                return value
            lease = await store.claim_upstream_refresh(current)
            if lease:
                try:
                    refreshed = await oauth.tokens(current["endpoint"], value)
                except Exception:
                    await store.finish_upstream_refresh(current, lease, None)
                    raise
                if not await store.finish_upstream_refresh(current, lease, refreshed):
                    raise fault("TOOL_UNAVAILABLE")
                return refreshed
            await asyncio.sleep(0.1)
            current = await store.load_upstream(server["id"])
            if not current or current["write_token"] != server["write_token"]:
                raise fault("TOOL_UNAVAILABLE")


async def execute(route, arguments):
    store, snapshot = route["_store"], route["managed"]
    tool_id = snapshot["tool_id"]

    async def guard():
        current = await store.resolve_ids([tool_id], execution=True)
        return current.get(tool_id, {}).get("managed") == snapshot

    unavailable = InvalidRoute("TOOL_UNAVAILABLE", "远程工具配置或可用状态已变化。")
    server = await store.load_upstream(snapshot["id"])
    if not server or str(server["write_token"]) != snapshot["server_tag"]:
        raise unavailable
    # The published tool's effective deadline also governs this session's HTTP
    # client and MCP handshake. Never change the server used by discovery jobs.
    server = {**server, "timeout_ms": route["timeout_ms"]}
    diagnostics.stage("credential")
    try:
        value = await credential(store, server)
    except GatewayError as exc:
        diagnostics.failed(exc)
        if exc.code in ("KEY_UNAVAILABLE", "AUTH_FAILED", "FORBIDDEN"):
            await store.block_upstream(snapshot, exc.code)
        raise unavailable from None
    except ToolError as exc:
        diagnostics.failed(exc)
        raise unavailable from None
    exchange = Exchange(server, value, guard)
    try:
        async with exchange.open():
            result = await exchange.call(route["target"]["remote_name"], arguments, route.get("output_schema"))
            provider = Provider(snapshot["server_name"], server["endpoint"])
            return await process_output(provider.check_result, result)
    except ToolError as exc:
        diagnostics.failed(exc)
        if exc.code == "TOOL_UNAVAILABLE" and not exchange.dispatched:
            raise unavailable from None
        if exchange.auth_failure:
            await store.block_upstream(snapshot, exchange.auth_failure)
        elif exchange.dispatched and exc.code in ("AUTH_FAILED", "FORBIDDEN"):
            raise ToolError("UPSTREAM_ERROR", "上游拒绝了本次工具调用，请核查该工具的访问权限。") from None
        if exc.code == "TOOL_UNAVAILABLE":
            # The result worker can be busy after the peer processed tools/call.
            raise ToolError(exc.code, "结果处理繁忙，请核对工具执行状态。") from None
        if exc.code in ("TIMEOUT", "OUTPUT_TOO_LARGE", "OUTPUT_INVALID"):
            raise
        raise ToolError("UPSTREAM_ERROR", "上游工具调用失败。") from None
