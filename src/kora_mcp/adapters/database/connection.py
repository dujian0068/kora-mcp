"""Each call owns its transaction and socket, separate from the registry pool."""

import asyncio
import os
from contextlib import asynccontextmanager, contextmanager
from threading import Lock

import psycopg

from kora_mcp.core.errors import ToolError

from .declarations import Policy

_active: dict[str, int] = {}
_lock = Lock()


@contextmanager
def _slot(key: str):
    # Never queue work behind a stalled data source.
    with _lock:
        if _active.get(key, 0) >= 2 or sum(_active.values()) >= 8:
            raise ToolError("TOOL_UNAVAILABLE", "业务数据库连接繁忙。")
        _active[key] = _active.get(key, 0) + 1
    try:
        yield
    finally:
        with _lock:
            _active[key] -= 1
            if _active[key] == 0:
                del _active[key]


@asynccontextmanager
async def connection(policy: Policy):
    timeout_ms = policy.binding.timeout_ms
    with _slot(policy.source_key):
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                # libpq treats a missing passfile option as permission to
                # consult ~/.pgpass. Use a path that cannot name a file.
                conn = await psycopg.AsyncConnection.connect(
                    policy.dsn, client_encoding="UTF8", passfile=os.path.join(os.devnull, "pgpass"),
                )
                try:
                    await conn.set_read_only(True)
                    await conn.execute("SET LOCAL search_path TO pg_catalog")
                    await conn.execute(
                        "SELECT set_config('statement_timeout', %s, true), "
                        "set_config('TimeZone', 'UTC', true), set_config('DateStyle', 'ISO, YMD', true)",
                        (str(timeout_ms),),
                    )
                    yield conn
                finally:
                    # A one-shot read uses no commit or additional network round trip.
                    await conn.close()
        except (TimeoutError, psycopg.errors.QueryCanceled, psycopg.errors.ConnectionTimeout):
            raise ToolError("TIMEOUT", "业务数据库查询超时。") from None
        except ToolError:
            raise
        except (psycopg.Error, OSError, ValueError, OverflowError):
            raise ToolError("UPSTREAM_ERROR", "业务数据库不可用或查询失败。") from None
