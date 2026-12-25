"""Server lifecycle and conditional takeover of existing registry sources."""

import hmac
import re
import time
from contextlib import aclosing
from datetime import datetime, timezone

from psycopg import errors

from kora_mcp.adapters.mcp import security
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError
from kora_mcp_store.records import source_tag

from .storage import (
    active_job,
    cancel,
    conflict,
    enqueue,
    iso,
    legacy_source,
    lock_server,
    missing,
    one,
    page_total,
    required,
    secret_row,
    stale,
    state,
    tag,
)

_SUMMARY = """
    SELECT s.id::text,s.name,s.auth_type,s.enabled,s.write_token,h.health,h.last_checked_at,
           h.last_discovered_at,
           (SELECT count(*) FROM mcp_item i WHERE i.server_id=s.id AND i.definition IS NOT NULL) discovered_count,
           (SELECT count(*) FROM mcp_item i WHERE i.server_id=s.id AND i.tool_id IS NOT NULL) registered_count
           {fields}
    FROM mcp_server s JOIN mcp_server_state h ON h.server_id=s.id
"""
_DETAIL = """, s.endpoint, s.prefix, s.timeout_ms,s.auto_discover,s.interval_seconds,
      h.verified AND coalesce(h.last_checked_at>=clock_timestamp()-interval '5 minutes',false) AS verified,
      h.auth_blocked,h.catalog_ready,h.last_error_code,
      (SELECT source_key FROM tool_source WHERE server_id=s.id) source_key,
      k.key_id,k.nonce,k.ciphertext,
      (SELECT id::text FROM mcp_job WHERE server_id=s.id AND status IN ('queued','running')) active_job_id
"""


def summary(row):
    row["etag"] = tag(row.pop("write_token"))
    for field in ("last_checked_at", "last_discovered_at"):
        row[field] = iso(row[field])
    return row


async def detail(db, sid):
    row = await one(db, _SUMMARY.format(fields=_DETAIL) +
                    " LEFT JOIN mcp_server_secret k ON k.server_id=s.id WHERE s.id=%s", (sid,))
    if not row:
        raise missing()
    # Keep the encrypted record out of the response. Only the private detail
    # form needs the previous keys when replacing a connection.
    encrypted = {k: row.pop(k) for k in ("key_id", "nonce", "ciphertext")}
    row["credential_configured"] = encrypted["key_id"] is not None
    row["extra_header_names"] = []
    if row["credential_configured"]:
        try:
            credential = security.credential({**row, **encrypted})
        except GatewayError:
            # An unavailable key must not prevent the operator from replacing it.
            row["extra_header_names"] = None
        else:
            if isinstance(credential, dict):
                row["extra_header_names"] = list(credential.get("extra_headers", {}))
    row["transport"] = "streamable_http"
    row["private_key_pattern"] = None  # Required nullable field in the v1 admin response.
    return summary(row)


async def servers(db, page, q, enabled, health, include_total=False):
    filters = ["true"]
    values = []
    for condition, value in (("strpos(lower(s.name),lower(%s))>0", q),
                             ("s.enabled=%s", enabled), ("h.health=%s", health)):
        if value is not None:
            filters.append(condition)
            values.append(value)
    total = await page_total(db, "mcp_server s JOIN mcp_server_state h ON h.server_id=s.id",
                             filters, values, include_total)
    if page.position:
        filters.append("s.id>%s")
        values.append(page.position)
    sql = _SUMMARY.format(fields="") + " WHERE " + " AND ".join(filters) + " ORDER BY s.id LIMIT %s"
    result = await db.execute(sql, (*values, page.limit + 1))
    rows = await result.fetchall()
    items = [summary(row) for row in rows[:page.limit]]
    return {"items": items, "next_cursor": page.cursor(items[-1]["id"] if len(rows) > page.limit else None), **total}


async def _source(db, sid, legacy, expected, *, lock):
    if legacy:
        source = await one(db, """SELECT * FROM tool_source WHERE source_key=%s"""
                           + (" FOR UPDATE" if lock else ""), (legacy,))
        if not source or source["kind"] != "mcp" or source["server_id"] is not None:
            raise stale()
        original = source_tag(legacy, "mcp", str(source["write_token"]), source["endpoint_ref"])
        if tag(original) != expected:
            raise stale()
        try:
            legacy_source(source)
        except ValueError:
            raise conflict("BINDING_CONFLICT", "旧来源配置不支持共享凭据接管。") from None
        return legacy
    server = await one(db, """SELECT t.source_key,s.write_token FROM mcp_server s JOIN tool_source t
                            ON t.server_id=s.id WHERE s.id=%s""", (sid,))
    if not server or tag(server["write_token"]) != expected:
        raise stale()
    return server["source_key"]


async def impact(db, signing_key, action, expected, *, sid=None, legacy=None, target=None,
                 page=None, token=None, credential=None):
    """Hash the full ordered membership while retaining just the requested page."""
    commit = page is None
    key = await _source(db, sid, legacy, expected, lock=commit)
    if target and await one(db, "SELECT id FROM mcp_server WHERE endpoint=%s AND id IS DISTINCT FROM %s::uuid",
                            (target["endpoint"], sid)):
        raise conflict("ENDPOINT_CONFLICT", "服务地址已登记。")
    now = int(time.time())
    expiry, after, previous = now + 300, None, None
    if commit:
        if not token:
            raise required()
        if not re.fullmatch(r"[0-9]{1,12}\.[a-f0-9]{64}", token):
            raise stale()
        expiry = int(token.split(".")[0])
    elif page.position:
        expiry, after, previous = page.position
    if expiry <= now:
        raise stale()
    mac = hmac.digest(signing_key, b"mcp-impact-v1", "sha256")
    digest = hmac.new(mac, numbers.dumps([str(sid), key, action, expected, expiry, target]).encode(), "sha256")
    total, items, conflicts = 0, [], []
    query = """SELECT id::text AS tool_id,name,enabled,group_name,target->>'remote_name' remote_name,
                      write_token::text FROM tool WHERE source_key=%s ORDER BY tool.id"""
    if commit:
        query += " FOR UPDATE"
    async with db.cursor() as cur, aclosing(cur.stream(query, (key,))) as stream:
        async for row in stream:
            if credential:
                security.check_public_fields(credential, row["name"], row["group_name"], row["remote_name"] or "")
            total += 1
            digest.update(numbers.dumps([row["tool_id"], row.pop("write_token")]).encode())
            if not commit and len(items) < page.limit and (not after or row["tool_id"] > after):
                items.append((total, row))
    if legacy:
        result = await db.execute("""
            SELECT target->>'remote_name' remote_name, array_agg(id::text ORDER BY id) tool_ids
            FROM tool WHERE source_key=%s GROUP BY target->>'remote_name'
            HAVING count(*)>1 OR coalesce(target->>'remote_name','') !~ '^[^[:space:]]{1,128}$'
                OR bool_or(jsonb_typeof(target->'remote_name') IS DISTINCT FROM 'string'
                           OR target - 'remote_name' <> '{}'::jsonb)
            ORDER BY 1 LIMIT 201
        """, (key,))
        for row in await result.fetchall():
            conflicts.append({"code": "BINDING_CONFLICT", **row})
        if len(conflicts) > 200:
            raise GatewayError(413, "CATALOG_TOO_LARGE", "旧来源映射冲突过多，请先整理。")
    signed = f"{expiry}.{digest.hexdigest()}"
    if commit:
        if conflicts:
            raise conflict("BINDING_CONFLICT", "请先处理重复或无效的旧工具映射。")
        if not hmac.compare_digest(signed, token):
            raise stale()
        return key
    if previous and previous != signed:
        raise stale()
    following = [expiry, items[-1][1]["tool_id"], signed] if items and items[-1][0] < total else None
    reply = {"action": action, "affected_count": total, "items": [r for _, r in items],
             "next_cursor": page.cursor(following), "impact_token": None if conflicts else signed,
             "expires_at": iso(datetime.fromtimestamp(expiry, timezone.utc))}
    if legacy:
        reply["conflicts"] = conflicts
    return reply


def _duplicate(exc):
    if exc.diag.constraint_name == "mcp_server_endpoint_key":
        return conflict("ENDPOINT_CONFLICT", "服务地址已登记。")
    return conflict("NAME_CONFLICT", "服务器名称或来源键已登记。")


async def save_secret(db, server, value):
    encrypted = security.encrypt(server, value)
    await db.execute("""INSERT INTO mcp_server_secret(server_id,key_id,nonce,ciphertext)
        VALUES (%s,%s,%s,%s) ON CONFLICT (server_id) DO UPDATE SET key_id=excluded.key_id,
        nonce=excluded.nonce,ciphertext=excluded.ciphertext,rotated_at=clock_timestamp(),
        refresh_id=NULL,refresh_until=NULL""",
                     (server["id"], *encrypted))


async def create(db, data, signing_key, expected, token):
    connection = data.pop("connection")
    secret = connection.pop("secret")
    legacy = data.pop("adopt_source_key", None)
    if legacy:
        await impact(db, signing_key, "adopt", expected, legacy=legacy, target=connection, token=token,
                     credential=secret)
    try:
        server = await one(db, """INSERT INTO mcp_server(name,prefix,timeout_ms,auto_discover,
            interval_seconds,endpoint,auth_type) VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (endpoint) DO NOTHING RETURNING *""",
            (data["name"], data["prefix"], data["timeout_ms"], data["auto_discover"],
             data["interval_seconds"], connection["endpoint"], connection["auth_type"]))
    except errors.UniqueViolation as exc:
        raise _duplicate(exc) from None
    if not server:
        raise conflict("ENDPOINT_CONFLICT", "服务地址已登记。")
    sid = server["id"]
    await save_secret(db, server, secret)
    await db.execute("INSERT INTO mcp_server_state(server_id) VALUES (%s)", (sid,))
    if legacy:
        await db.execute("""UPDATE tool_source SET endpoint_ref=NULL,secret_ref=NULL,
            options='{"binding_mode":"shared"}',server_id=%s WHERE source_key=%s""", (sid, legacy))
        await db.execute("""INSERT INTO mcp_item(server_id,remote_name,tool_id,status)
            SELECT %s,target->>'remote_name',id,'review' FROM tool WHERE source_key=%s""", (sid, legacy))
    else:
        await db.execute("""INSERT INTO tool_source(source_key,kind,server_id,options)
            VALUES (%s,'mcp',%s,'{"binding_mode":"shared"}')""", ("mcp_" + sid.hex, sid))
    return await detail(db, sid)


async def change(db, sid, expected, values, signing_key, token=None):
    server = await lock_server(db, sid, expected)
    if await active_job(db, sid):
        raise conflict("JOB_BUSY", "请等待当前任务完成。")
    if "secret" in values:
        if server["enabled"]:
            raise conflict("SERVER_ENABLED", "更换凭据或连接前请先停用。")
        secret = values.pop("secret")
        security.check_public_fields(secret, server["name"], server["prefix"])
        await impact(db, signing_key, "connection", expected, sid=sid, target=values, token=token,
                     credential=secret)
        if server["endpoint"] != values["endpoint"]:
            current = await secret_row(db, sid)
            if not current:
                raise security.key_error()
            previous = security.credential(current)
            if any(hmac.compare_digest(a, b) for a in security.sensitive_values(secret)
                   for b in security.sensitive_values(previous)):
                raise GatewayError(422, "INVALID_CONFIG", "更换服务地址时请提供不同的上游凭据。")
            security.check_public_fields(previous, values["endpoint"])
        if any(server[k] != v for k, v in values.items()):
            await db.execute("DELETE FROM mcp_item WHERE server_id=%s AND tool_id IS NULL", (sid,))
            await db.execute("""UPDATE mcp_item SET status='review',definition=NULL,updated_at=now()
                                WHERE server_id=%s""", (sid,))
        await save_secret(db, {**server, **values}, secret)
        await db.execute("""UPDATE mcp_server_state SET health='unknown',verified=false,catalog_ready=false,
            last_checked_at=NULL,last_discovered_at=NULL,last_error_code=NULL WHERE server_id=%s""", (sid,))
    else:
        current = await secret_row(db, sid)
        if not current:
            raise security.key_error()
        if values.keys() & {"name", "prefix"}:
            security.check_public_fields(security.credential(current), values.get("name", ""), values.get("prefix", ""))
        else:
            security.key_for(current["key_id"])
        if values.get("timeout_ms", server["timeout_ms"]) < server["timeout_ms"]:
            # The previous probe only proved the connection within the old deadline.
            await db.execute("UPDATE mcp_server_state SET verified=false WHERE server_id=%s", (sid,))
        auto = values.get("auto_discover", server["auto_discover"])
        interval = values.get("interval_seconds", server["interval_seconds"])
        if server["enabled"] and (auto, interval) != (server["auto_discover"], server["interval_seconds"]):
            await db.execute("""UPDATE mcp_server_state SET next_discovery_at=
                CASE WHEN %s THEN now()+make_interval(secs=>%s) END WHERE server_id=%s""",
                (auto, interval, sid))
    # Keys are whitelisted by the API schema.
    if values.keys() - {"name","prefix","auto_discover","interval_seconds","timeout_ms","endpoint","auth_type"}:
        raise ValueError("unsupported update")
    setters = ",".join(k + "=%s" for k in values)
    try:
        await db.execute(f"UPDATE mcp_server SET {setters},updated_at=now() WHERE id=%s", (*values.values(), sid))
    except errors.UniqueViolation as exc:
        raise _duplicate(exc) from None
    if values.get("timeout_ms", server["timeout_ms"]) != server["timeout_ms"]:
        # Publication and tool edits also lock this server. Keep the stored deadline
        # and tool ETags consistent, including disabled tools awaiting reactivation.
        await db.execute("""
            UPDATE tool t SET timeout_ms=%s FROM tool_source s
            WHERE s.server_id=%s AND t.source_key=s.source_key AND t.kind='mcp'
              AND t.inherit_timeout AND t.timeout_ms<>%s
        """, (values["timeout_ms"], sid, values["timeout_ms"]))
    return await detail(db, sid)


async def switch(db, sid, expected, enabled, signing_key, token):
    server = await lock_server(db, sid, expected)
    health = await state(db, sid)
    job_id = None
    if enabled:
        await impact(db, signing_key, "enable", expected, sid=sid, token=token)
        if not server["enabled"]:
            if await active_job(db, sid):
                raise conflict("JOB_BUSY", "请等待测试完成。")
            if not health["verified"] or not health["recent"]:
                raise conflict("TEST_REQUIRED", "请先通过连接测试。")
            secret = await one(db, "SELECT key_id FROM mcp_server_secret WHERE server_id=%s", (sid,))
            if not secret:
                raise security.key_error()
            security.key_for(secret["key_id"])
            security.check_host(server["endpoint"])
    else:
        await cancel(db, sid)
    if server["enabled"] != enabled or not enabled:
        server = await one(db, """UPDATE mcp_server SET enabled=%s,updated_at=now()
                             WHERE id=%s RETURNING *""", (enabled, sid))
        await db.execute("""UPDATE mcp_server_state SET catalog_ready=false,verified=false,
            next_probe_at=NULL,next_discovery_at=NULL WHERE server_id=%s""", (sid,))
        if enabled:
            job_id = (await enqueue(db, server, "discover", "enable"))["id"]
    return {"id": str(sid), "enabled": enabled, "etag": tag(server["write_token"]), "job_id": job_id}
