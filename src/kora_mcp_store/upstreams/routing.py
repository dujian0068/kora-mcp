"""Fail closed on stale bindings. A registry lookup never decrypts a credential."""

from kora_mcp.adapters.mcp import security
from kora_mcp.core.errors import GatewayError

from .storage import cancel, one, transaction

JOINS = """
    LEFT JOIN kora_mcp.mcp_server ms ON ms.id=s.server_id
    LEFT JOIN kora_mcp.mcp_server_state mh ON mh.server_id=ms.id
    LEFT JOIN kora_mcp.mcp_server_secret mk ON mk.server_id=ms.id
    LEFT JOIN kora_mcp.mcp_item mi ON mi.server_id=ms.id AND mi.tool_id=t.id
      AND mi.remote_name=t.target->>'remote_name'
"""
ADMIN = """
    s.server_id::text AS server_id, t.target->>'remote_name' AS remote_name,
    mi.status AS discovery_status, mk.key_id AS managed_key, ms.endpoint AS managed_endpoint,
    CASE WHEN NOT ms.enabled THEN 'SERVER_DISABLED'
         WHEN mh.last_error_code='KEY_UNAVAILABLE' THEN 'KEY_UNAVAILABLE'
         WHEN mh.auth_blocked THEN 'AUTH_BLOCKED'
         WHEN NOT mh.catalog_ready THEN 'DISCOVERY_REQUIRED'
         WHEN mh.server_id IS NULL OR mi.status IS NULL THEN 'BINDING_CONFLICT'
         WHEN mi.status='missing' THEN 'REMOTE_MISSING'
         WHEN mi.definition->'read_only_hint'=to_jsonb(t.side_effects) THEN 'SIDE_EFFECTS_CONFLICT'
         WHEN mi.status='changed' THEN 'UPDATE_REQUIRED'
         WHEN mi.status='review' THEN 'REVIEW_REQUIRED'
    END AS blocked_reason
"""


def connection_error(endpoint, key_id):
    try:
        security.key_for(key_id)
        security.check_host(endpoint)
    except GatewayError as exc:
        return exc.code
    return None


def admin_fields(row):
    fields = {key: row.pop(key) for key in ("server_id", "remote_name", "discovery_status", "blocked_reason")}
    endpoint, key_id = row.pop("managed_endpoint"), row.pop("managed_key")
    if not fields["server_id"]:
        return {}
    fields["blocked_reason"] = fields["blocked_reason"] or connection_error(endpoint, key_id)
    return fields


async def block(store, snapshot, code):
    async with transaction(store) as db:
        row = await one(db, "SELECT write_token FROM mcp_server WHERE id=%s FOR UPDATE", (snapshot["id"],))
        if row and str(row["write_token"]) == snapshot["server_tag"]:
            await db.execute("""
                UPDATE mcp_server_state SET auth_blocked=auth_blocked OR %s, verified=false, health=%s,
                    last_error_code=%s,last_checked_at=clock_timestamp() WHERE server_id=%s
            """, (code in ("AUTH_FAILED", "FORBIDDEN"),
                  "protocol_error" if code == "KEY_UNAVAILABLE" else code.lower(), code, snapshot["id"]))
            # Serialize with finish() on the same server lock. Invalidate any
            # earlier observations, even if the worker already read its last page.
            await cancel(db, snapshot["id"], running_only=True)
