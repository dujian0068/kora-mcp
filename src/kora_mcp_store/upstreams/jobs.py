"""Persistent discovery queue, leases, staging and atomic reconciliation."""

import random

from psycopg import errors

from kora_mcp.core.errors import ToolError

from .storage import (
    active_job,
    blob,
    cancel,
    enqueue,
    iso,
    lock_server,
    many,
    missing,
    one,
    page_total,
    state,
    transaction,
)

_LEASE = "lease_until>clock_timestamp() AND status='running' AND lease_id=%s"
_FIELDS = """SELECT id::text,server_id::text,kind,trigger_kind,status,created_at,started_at,finished_at,
    duration_ms,page_count,tool_count,new_count,changed_count,missing_count,review_count,error_code FROM mcp_job"""


def _public(row):
    for key in ("created_at", "started_at", "finished_at"):
        row[key] = iso(row[key])
    changes = {k: row.pop(k + "_count") for k in ("new","changed","missing","review")}
    row["changes"] = changes if row["kind"] == "discover" and row["status"] == "succeeded" else None
    return row


async def detail(db, jid):
    row = await one(db, _FIELDS + " WHERE id=%s", (jid,))
    if not row:
        raise missing()
    return _public(row)


async def list_jobs(db, page, server_id, kind, status, include_total=False):
    filters, args = ["true"], []
    for col, val in (("server_id", server_id), ("kind", kind), ("status", status)):
        if val:
            filters.append(col + "=%s")
            args.append(val)
    total = await page_total(db, "mcp_job", filters, args, include_total)
    if page.position:
        filters.append("(created_at,id)<(%s::timestamptz,%s::uuid)")
        args.extend(page.position)
    rows = await many(db, _FIELDS + " WHERE " + " AND ".join(filters) +
                      " ORDER BY created_at DESC,mcp_job.id DESC LIMIT %s", (*args, page.limit + 1))
    result = [_public(row) for row in rows[:page.limit]]
    pos = [result[-1]["created_at"], result[-1]["id"]] if len(rows) > page.limit else None
    return {"items": result, "next_cursor": page.cursor(pos), **total}


async def claim(store):
    async with transaction(store) as db:
        return await one(db, """UPDATE mcp_job SET status='running',started_at=clock_timestamp(),
            lease_id=gen_random_uuid(), lease_until=clock_timestamp()+interval '30 seconds'
            WHERE id=(SELECT id FROM mcp_job WHERE status='queued'
                      ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *""")


async def valid(store, job, renew=False):
    async with transaction(store) as db:
        where = """ WHERE id=%s AND """ + _LEASE + """ AND EXISTS (
            SELECT FROM mcp_server s WHERE s.id=mcp_job.server_id AND s.write_token=mcp_job.server_token
            AND (s.enabled OR mcp_job.kind='probe'))"""
        sql = ("UPDATE mcp_job SET lease_until=clock_timestamp()+interval '30 seconds'" + where +
               " RETURNING id" if renew else "SELECT id FROM mcp_job" + where)
        return bool(await one(db, sql, (job["id"], job["lease_id"])))


async def stage_page(store, job, rows, size):
    async with transaction(store) as db:
        row = await one(db, """UPDATE mcp_job SET page_count=page_count+1,tool_count=tool_count+%s,
            bytes_read=%s WHERE id=%s AND """ + _LEASE + " RETURNING id",
                        (len(rows), size, job["id"], job["lease_id"]))
        if not row:
            raise ToolError("LEASE_EXPIRED", "上游 MCP 请求未完成。")
        if rows:
            try:
                async with db.cursor() as cur:
                    await cur.executemany(
                        "INSERT INTO mcp_scan_stage(job_id,remote_name,definition) VALUES (%s,%s,%s)",
                        [(job["id"], name, blob(definition)) for name, definition in rows],
                    )
            except errors.UniqueViolation:
                raise ToolError("DUPLICATE_REMOTE_NAME", "上游 MCP 请求未完成。") from None


async def _merge(db, sid, jid):
    # Update only changed rows. A prior pending review must never approve itself.
    # The published tool has a fixed side_effects flag, not the upstream's optional
    # hint. Keep that one comparison value while an update awaits confirmation.
    changes = await one(db, """
        WITH updates AS MATERIALIZED (
            SELECT i.id,i.status,
              CASE WHEN i.status IN ('current','changed') THEN
                p.definition || jsonb_build_object('confirmed_hint',
                    coalesce(i.definition->'confirmed_hint',i.definition->'read_only_hint'))
              ELSE p.definition END AS definition FROM mcp_item i
            JOIN mcp_scan_stage p ON p.remote_name=i.remote_name
            WHERE p.job_id=%s AND i.server_id=%s AND
                (CASE WHEN i.status='changed' THEN i.definition-'confirmed_hint' ELSE i.definition END)
                    IS DISTINCT FROM p.definition
        ), changed AS (
            UPDATE mcp_item i SET definition=p.definition,updated_at=now(),
              status=CASE p.status WHEN 'current' THEN 'changed' WHEN 'missing' THEN 'review'
                     ELSE p.status END
            FROM updates p WHERE p.id=i.id
            RETURNING p.status AS previous
        ) SELECT count(*) FILTER(WHERE previous='current') AS changed,
                 count(*) FILTER(WHERE previous='missing') AS review FROM changed
    """, (jid, sid))
    inserted = await db.execute("""
        INSERT INTO mcp_item(server_id,remote_name,definition,status)
        SELECT %s,p.remote_name,p.definition,'new' FROM mcp_scan_stage p
          WHERE p.job_id=%s AND NOT EXISTS (
            SELECT 1 FROM mcp_item i WHERE i.server_id=%s AND i.remote_name=p.remote_name)
    """, (sid, jid, sid))
    absent = """ WHERE i.server_id=%s AND NOT EXISTS (
        SELECT FROM mcp_scan_stage p WHERE p.job_id=%s AND p.remote_name=i.remote_name)"""
    await db.execute("DELETE FROM mcp_item i" + absent + " AND i.tool_id IS NULL", (sid, jid))
    lost = await db.execute("""UPDATE mcp_item i SET status='missing',definition=NULL,updated_at=now()"""
                            + absent + " AND i.tool_id IS NOT NULL AND i.status<>'missing'", (sid, jid))
    return inserted.rowcount, changes["changed"], lost.rowcount, changes["review"]


async def finish(store, job, error, duration):
    sid, jid = job["server_id"], job["id"]
    async with transaction(store) as db:
        server = await lock_server(db, sid)
        await state(db, sid)
        if (server["write_token"] != job["server_token"] or
                (not server["enabled"] and job["kind"] != "probe")):
            return False
        lease = await one(db, "SELECT id FROM mcp_job WHERE id=%s AND " + _LEASE + " FOR UPDATE",
                          (jid, job["lease_id"]))
        if not lease:
            return False
        full = not error and job["kind"] == "discover"
        changes = await _merge(db, sid, jid) if full else (0, 0, 0, 0)
        await db.execute("DELETE FROM mcp_scan_stage WHERE job_id=%s", (jid,))
        health = {"AUTH_FAILED": "auth_failed", "FORBIDDEN": "forbidden", "TIMEOUT": "unreachable",
                  "TLS_FAILED": "unreachable", "UNREACHABLE": "unreachable", None: "healthy"}.get(error, "protocol_error")
        enabled = server["enabled"]
        scan = enabled and server["auto_discover"] and job["kind"] == "discover"
        await db.execute("""
            UPDATE mcp_server_state SET health=%s,verified=%s,last_checked_at=clock_timestamp(),
              last_error_code=%s, auth_blocked=CASE WHEN %s THEN false WHEN %s THEN true ELSE auth_blocked END,
              catalog_ready=catalog_ready OR %s,
              last_discovered_at=CASE WHEN %s THEN clock_timestamp() ELSE last_discovered_at END,
              next_probe_at=CASE WHEN %s THEN clock_timestamp()+make_interval(secs=>%s) END,
              next_discovery_at=CASE WHEN %s THEN clock_timestamp()+make_interval(secs=>%s)
                                    ELSE next_discovery_at END WHERE server_id=%s
        """, (health, not error, error, full, error in ("AUTH_FAILED","FORBIDDEN"), full, full, enabled,
              300 + random.randrange(6), scan, server["interval_seconds"] + random.randrange(6), sid))
        result = await db.execute("""UPDATE mcp_job SET status=%s,lease_id=NULL,lease_until=NULL,
            finished_at=clock_timestamp(),duration_ms=%s,error_code=%s,new_count=%s,changed_count=%s,
            missing_count=%s,review_count=%s WHERE id=%s AND """ + _LEASE,
            ("failed" if error else "succeeded", duration, error, *changes, jid, job["lease_id"]))
        if result.rowcount != 1:
            raise ToolError("LEASE_EXPIRED", "上游 MCP 请求未完成。")
    return True


async def record_probe(store, job, bytes_read, tool_count):
    async with transaction(store) as db:
        await db.execute("UPDATE mcp_job SET page_count=1,bytes_read=%s,tool_count=%s WHERE id=%s AND " + _LEASE,
                             (bytes_read, tool_count, job["id"], job["lease_id"]))


async def _recover(db, server, job):
    if server["write_token"] != job["server_token"] or (not server["enabled"] and job["kind"] != "probe"):
        await cancel(db, server["id"])
        return
    done = await db.execute("""UPDATE mcp_job SET status='failed',error_code='LEASE_EXPIRED',
        lease_id=NULL,lease_until=NULL,finished_at=clock_timestamp(),
        duration_ms=greatest(0, floor(extract(epoch FROM clock_timestamp()-started_at)*1000)::bigint)
        WHERE id=%s AND status='running' AND lease_until<=clock_timestamp()""", (job["id"],))
    if not done.rowcount:
        return
    await db.execute("DELETE FROM mcp_scan_stage WHERE job_id=%s", (job["id"],))
    if job["trigger_kind"] != "recovery":
        await enqueue(db, server, job["kind"], "recovery")
    else:
        await db.execute("""UPDATE mcp_server_state SET last_error_code='LEASE_EXPIRED',verified=false,
            next_probe_at=CASE WHEN %s THEN now()+interval '300 seconds' END,
            next_discovery_at=CASE WHEN %s THEN now()+make_interval(secs=>%s)
                                   ELSE next_discovery_at END WHERE server_id=%s""",
            (server["enabled"], job["kind"] == "discover" and server["enabled"] and server["auto_discover"],
             server["interval_seconds"], server["id"]))


async def tick(store):
    async with transaction(store) as db:
        due = await many(db, """
            SELECT s.* FROM mcp_server s WHERE s.id IN (
              SELECT server_id FROM mcp_server_state WHERE next_probe_at<=now() OR next_discovery_at<=now()
              UNION ALL SELECT server_id FROM mcp_job WHERE status='running' AND lease_until<=now()
            ) AND NOT EXISTS (SELECT FROM mcp_job j WHERE j.server_id=s.id AND
                (j.status='queued' OR (j.status='running' AND j.lease_until>now())))
            ORDER BY s.id LIMIT 32 FOR UPDATE OF s SKIP LOCKED
        """)
        for server in due:
            sid = server["id"]
            await state(db, sid)
            job = await active_job(db, sid)
            if job:
                await _recover(db, server, job)
            elif server["enabled"]:
                row = await one(db, """SELECT next_probe_at<=now() AS probe,next_discovery_at<=now() AS scan
                                    FROM mcp_server_state WHERE server_id=%s""", (sid,))
                if row["scan"] and server["auto_discover"]:
                    await enqueue(db, server, "discover", "timer")
                elif row["probe"]:
                    await enqueue(db, server, "probe", "timer")


async def cleanup(store):
    """Do one bounded batch. A full batch schedules another pass on the next tick."""
    async with transaction(store) as db:
        expired = await one(db, "SELECT purge_mcp_jobs() AS n")
        flows = await db.execute("""
            DELETE FROM mcp_oauth_flow WHERE flow_key IN (
                SELECT flow_key FROM mcp_oauth_flow WHERE expires_at<=clock_timestamp()
                ORDER BY expires_at LIMIT 500)
        """)
        orphaned = await db.execute("""
            DELETE FROM mcp_scan_stage WHERE (job_id,remote_name) IN (
                SELECT p.job_id,p.remote_name FROM mcp_scan_stage p JOIN mcp_job j ON j.id=p.job_id
                WHERE j.finished_at IS NOT NULL LIMIT 500
            )
        """)
        return expired["n"] >= 500 or orphaned.rowcount >= 500 or flows.rowcount >= 500
