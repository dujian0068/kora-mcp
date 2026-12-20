"""Small bounded queries for the managed registry. No HTTP requests in transactions."""

from contextlib import asynccontextmanager
from datetime import timezone

from psycopg.types.json import Jsonb

from kora_mcp.core import numbers
from kora_mcp.core.config import Source
from kora_mcp.core.errors import GatewayError
from kora_mcp_store import records


@asynccontextmanager
async def transaction(store, *, snapshot=False):
    try:
        async with store._connection(timeout=20) as conn, conn.transaction():
            if snapshot:
                await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            await conn.execute("SET LOCAL search_path TO pg_catalog,kora_mcp,pg_temp")
            yield conn
    except GatewayError as exc:
        if exc.code == "STORE_UNAVAILABLE":
            raise GatewayError(503, "REGISTRY_UNAVAILABLE", exc.message) from None
        raise


async def one(db, sql, params=()):
    return await (await db.execute(sql, params)).fetchone()


async def page_total(db, tables, filters, params, include_total):
    """Count matching rows before adding the cursor. SQL fragments are internal constants."""
    if not include_total:
        return {}
    query = "SELECT count(*) AS n FROM " + tables + " WHERE " + " AND ".join(filters)
    return {"total": (await one(db, query, params))["n"]}


async def many(db, sql, params=()):
    return await (await db.execute(sql, params)).fetchall()


def blob(obj):
    return Jsonb(obj, dumps=numbers.dumps)


def legacy_source(row):
    """Only declarations supported by the shared-credential adapter can be adopted."""
    return Source(kind="mcp", endpoint_ref=row["endpoint_ref"], secret_ref=row["secret_ref"], options=row["options"])


def iso(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def tag(value):
    return f'"{value}"'


def missing():
    return GatewayError(404, "NOT_FOUND", "未找到对应记录。")


def conflict(code, message):
    return GatewayError(409, code, message)


def stale():
    return records.conflict()


def managed_only():
    return conflict("MANAGED_SOURCE", "请使用 MCP 服务器管理和发现确认接口。")


def required():
    return GatewayError(428, "PRECONDITION_REQUIRED", "缺少必要的写入或预览条件。")


async def lock_server(db, sid, expected=None):
    row = await one(db, "SELECT * FROM mcp_server WHERE id=%s FOR UPDATE", (sid,))
    if not row or (expected is not None and tag(row["write_token"]) != expected):
        raise stale()
    return row


async def state(db, sid):
    row = await one(db, """SELECT *, last_checked_at >= clock_timestamp()-interval '5 minutes' AS recent
                        FROM mcp_server_state WHERE server_id=%s FOR UPDATE""", (sid,))
    if not row:
        raise records.unavailable()
    return row


async def active_job(db, sid):
    return await one(db, """SELECT * FROM mcp_job WHERE server_id=%s AND status IN ('queued','running')
                         FOR UPDATE""", (sid,))


async def enqueue(db, server, kind, trigger):
    if kind == "discover" and not server["enabled"]:
        raise conflict("SERVER_DISABLED", "请先启用服务器。")
    current = await active_job(db, server["id"])
    if current and current["kind"] != kind:
        raise conflict("JOB_BUSY", "请等待当前任务完成。")
    job = current or await one(db, """
        INSERT INTO mcp_job(server_id,server_token,kind,trigger_kind) VALUES (%s,%s,%s,%s)
        RETURNING id,server_id,kind,status
    """, (server["id"], server["write_token"], kind, trigger))
    return {"id": str(job["id"]), "server_id": str(job["server_id"]), "kind": kind,
            "status": job["status"], "reused": bool(current)}


async def cancel(db, sid, *, running_only=False):
    # The active-job index guarantees at most one row. UPDATE can wait for a
    # page writer. A second statement sees the page it committed while we waited.
    stopped = await one(db, """
        UPDATE mcp_job SET status='cancelled',lease_id=NULL,lease_until=NULL,finished_at=clock_timestamp(),
            duration_ms=CASE WHEN started_at IS NOT NULL THEN
                greatest(0, floor(extract(epoch FROM clock_timestamp()-started_at)*1000)::bigint) END
        WHERE server_id=%s AND status IN ('queued','running') AND (status='running' OR NOT %s)
        RETURNING id
    """, (sid, running_only))
    if stopped:
        await db.execute("DELETE FROM mcp_scan_stage WHERE job_id=%s", (stopped["id"],))


async def secret_row(db, sid):
    return await one(db, """SELECT s.id,s.endpoint,s.auth_type,s.timeout_ms,s.write_token,
                         k.key_id,k.nonce,k.ciphertext FROM kora_mcp.mcp_server s
                         JOIN kora_mcp.mcp_server_secret k ON k.server_id=s.id WHERE s.id=%s""", (sid,))
