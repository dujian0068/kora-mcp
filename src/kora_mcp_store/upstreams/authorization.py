"""One-use OAuth attempts and cross-process refresh leases. No network I/O here."""

import hmac
from uuid import uuid4

from kora_mcp.adapters.mcp import security
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError

from .storage import iso, lock_server, one, stale, transaction


def _binding(flow_id, endpoint):
    return {"id": flow_id, "endpoint": endpoint, "auth_type": "oauth2-flow"}


def bad_flow():
    return GatewayError(422, "OAUTH_FLOW_INVALID", "授权已失效或与当前连接不匹配，请重新发起。")


async def save_flow(store, endpoint, flow):
    flow_id = str(uuid4())
    encrypted = security.encrypt(_binding(flow_id, endpoint), flow)
    async with transaction(store) as db:
        row = await one(db, """INSERT INTO mcp_oauth_flow(flow_key,key_id,nonce,ciphertext)
                           VALUES (%s,%s,%s,%s) RETURNING expires_at""", (flow_id, *encrypted))
    return {"flow_id": flow_id, "expires_at": iso(row["expires_at"])}


async def consume_flow(store, endpoint, flow_id, state, iss=None):
    # Commit the deletion before sending an authorization code. A concurrent
    # request cannot exchange the same code even if the first one times out.
    async with transaction(store) as db:
        row = await one(db, """DELETE FROM mcp_oauth_flow WHERE flow_key=%s AND expires_at>clock_timestamp()
                           RETURNING key_id,nonce,ciphertext""", (flow_id,))
        if not row:
            raise bad_flow()
        try:
            flow = numbers.loads(security.decrypt({**_binding(flow_id, endpoint), **row}))
        except (GatewayError, ValueError):
            raise bad_flow() from None
        if not hmac.compare_digest(flow["state"], state) or (iss is not None and iss != flow["issuer"]):
            raise bad_flow()
        return flow


async def claim_refresh(store, server):
    async with transaction(store) as db:
        row = await one(db, """
            UPDATE mcp_server_secret k SET refresh_id=gen_random_uuid(),
                refresh_until=clock_timestamp()+interval '20 seconds'
            FROM mcp_server s WHERE s.id=k.server_id AND s.id=%s AND s.write_token=%s
                AND k.nonce=%s AND k.key_id=%s AND (refresh_until IS NULL OR refresh_until<=clock_timestamp())
            RETURNING k.refresh_id
        """, (server["id"], server["write_token"], server["nonce"], server["key_id"]))
        return row["refresh_id"] if row else None


async def finish_refresh(store, server, lease, bundle):
    async with transaction(store) as db:
        if bundle is None:
            await db.execute("""UPDATE mcp_server_secret SET refresh_id=NULL,refresh_until=NULL
                                WHERE server_id=%s AND refresh_id=%s""", (server["id"], lease))
            return
        current = await lock_server(db, server["id"])
        # An unrelated edit or a disable can occur while a provider rotates
        # a token. Preserve the new token only if the binding is still intact.
        if any(current[k] != server[k] for k in ("endpoint", "auth_type")):
            raise stale()
        encrypted = security.encrypt(current, bundle)
        result = await db.execute("""
            UPDATE mcp_server_secret SET key_id=%s,nonce=%s,ciphertext=%s,rotated_at=clock_timestamp(),
               refresh_id=NULL,refresh_until=NULL
            WHERE server_id=%s AND refresh_id=%s AND refresh_until>clock_timestamp()
        """, (*encrypted, server["id"], lease))
        if result.rowcount != 1:
            raise stale()
        if current["write_token"] != server["write_token"]:
            return False
        return True
