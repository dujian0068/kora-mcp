"""Operator-only preflight and bounded re-encryption, never print URLs or key material."""

import os
from contextlib import aclosing

import httpx

from kora_mcp.adapters.mcp import security
from kora_mcp.core.config import resolve_source
from kora_mcp.core.errors import GatewayError

from .storage import legacy_source, many, one, stale, transaction


def _legacy_target(row):
    source = legacy_source(row)
    if source.secret_ref:
        endpoint, token = resolve_source(row["source_key"], source)
        return security.public_endpoint(endpoint, token)
    return None


async def _conflicts(db, targets, page_keys, more_pages):
    conflicts = {target for target, rows in targets.items() if len(rows) > 1}
    if targets and await one(db, "SELECT 1 WHERE to_regclass('kora_mcp.mcp_server') IS NOT NULL"):
        occupied = await many(db, "SELECT endpoint FROM mcp_server WHERE endpoint=ANY(%s::text[])",
                              (list(targets),))
        conflicts.update(row["endpoint"] for row in occupied)
    if more_pages and len(conflicts) < len(targets):
        # Stream only binding fields outside this page. Retain at most one
        # conflict per page target and never make DNS calls for other pages.
        query = """SELECT source_key,endpoint_ref,secret_ref,options FROM tool_source s
                   WHERE kind='mcp' AND to_jsonb(s)->>'server_id' IS NULL AND secret_ref IS NOT NULL
                     AND NOT (source_key=ANY(%s::text[]))"""
        async with db.cursor() as cur, aclosing(cur.stream(query, (page_keys,))) as stream:
            async for row in stream:
                try:
                    target = _legacy_target(row)
                except (ValueError, TypeError, httpx.InvalidURL, GatewayError):
                    continue  # Report invalid bindings on their own page.
                if target in targets:
                    conflicts.add(target)
                    if len(conflicts) == len(targets):
                        break
    return conflicts


async def audit(store, after, limit):
    # to_jsonb is intentional. 1.4.3 has no server_id column yet.
    async with transaction(store, snapshot=True) as db:
        records = await many(db, """
            SELECT s.source_key,s.endpoint_ref,s.secret_ref,s.options,
                ARRAY(SELECT t.id::text FROM tool t WHERE t.source_key=s.source_key ORDER BY t.id) AS tool_ids,
                (SELECT count(*) FROM tool t JOIN tool_group g USING(group_name)
                    WHERE t.source_key=s.source_key AND t.enabled AND g.enabled) AS enabled,
                EXISTS(SELECT FROM tool t WHERE t.source_key=s.source_key GROUP BY t.target->>'remote_name'
                     HAVING count(*)>1 OR coalesce(t.target->>'remote_name','') !~ '^[^[:space:]]{1,128}$'
                         OR bool_or(jsonb_typeof(t.target->'remote_name') IS DISTINCT FROM 'string'
                                    OR t.target - 'remote_name' <> '{}'::jsonb)) AS conflict
            FROM tool_source s WHERE kind='mcp' AND to_jsonb(s)->>'server_id' IS NULL AND source_key>%s
            ORDER BY source_key LIMIT %s
        """, (after, limit + 1))
        items, targets = [], {}
        for row in records[:limit]:
            issues = [] if row["secret_ref"] else ["AUTH_REQUIRED"]
            try:
                target = _legacy_target(row)
                if target:
                    targets.setdefault(target, []).append(issues)
            except (ValueError, TypeError, httpx.InvalidURL):
                issues.append("INVALID_BINDING")
            except GatewayError:
                issues.append("TARGET_DENIED")
            if row["conflict"]:
                issues.append("BINDING_CONFLICT")
            items.append({"source_key": row["source_key"], "issues": issues, "tool_ids": row["tool_ids"],
                          "tool_count": len(row["tool_ids"]), "enabled_count": row["enabled"]})
        conflicts = await _conflicts(db, targets, [r["source_key"] for r in items], bool(after) or len(records) > limit)

    # Resolve only the requested page, outside the registry snapshot. A DNS
    # outage must not hide an independent endpoint conflict.
    for target, entries in targets.items():
        try:
            await security.addresses(*security.check_host(target))
        except GatewayError as exc:
            for issues in entries:
                issues.append(exc.code if exc.code in ("UNREACHABLE", "TIMEOUT") else "TARGET_DENIED")
        if target in conflicts:
            for issues in entries:
                issues.append("ENDPOINT_CONFLICT")
    return {"items": items, "next_after": items[-1]["source_key"] if len(records) > limit else None}


async def rekey(store, limit):
    current = os.getenv("MCP_UPSTREAM_KEY_ID")
    security.key_for(current)
    async with transaction(store) as db:
        rows = await many(db, """
            SELECT s.id,s.endpoint,s.auth_type,k.key_id,k.nonce,k.ciphertext
            FROM mcp_server s JOIN mcp_server_secret k ON s.id=k.server_id
            WHERE k.key_id<>%s ORDER BY s.id LIMIT %s FOR UPDATE OF s,k SKIP LOCKED
        """, (current, limit))
        for row in rows:
            encrypted = security.encrypt(row, security.decrypt(row), current)
            update = await db.execute("""
                UPDATE mcp_server_secret SET key_id=%s,nonce=%s,ciphertext=%s,rotated_at=clock_timestamp()
                WHERE server_id=%s AND key_id=%s AND nonce=%s
            """, (*encrypted, row["id"], row["key_id"], row["nonce"]))
            if update.rowcount != 1:
                raise stale()
        count = await one(db, "SELECT count(*) AS n FROM mcp_server_secret WHERE key_id<>%s", (current,))
        return {"updated": len(rows), "remaining": count["n"]}


async def run(store, args):
    if not 1 <= args.limit <= 200:
        raise GatewayError(400, "INVALID_LIMIT", "单批数量应为 1 到 200。")
    await store.open()
    try:
        if args.command == "audit-mcp":
            return await audit(store, args.after, args.limit)
        return await rekey(store, args.limit)
    finally:
        await store.close()
