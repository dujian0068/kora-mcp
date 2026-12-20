"""Return only explicitly approved and readable scalar columns."""

from collections.abc import Iterable
from typing import NamedTuple

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from .connection import connection
from .declarations import Policy, Query

# No custom casts, operators, views or arbitrary SQL snippets in a data binding.
_SUPPORTED = {
    "boolean", "smallint", "integer", "bigint", "numeric",
    "text", "character", "character varying", "uuid", "date",
    "time with time zone", "time without time zone",
    "timestamp with time zone", "timestamp without time zone",
}

_SQL = """
    SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, NULL), c.relkind, a.atttypmod
      FROM jsonb_to_recordset(%s) AS w(s text, t text, col text)
      JOIN pg_namespace n ON n.nspname = w.s
      JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = w.t
      JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = w.col
      JOIN pg_type t ON t.oid = a.atttypid
     WHERE c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
       AND t.typnamespace = 'pg_catalog'::regnamespace
       AND has_schema_privilege(n.oid, 'USAGE')
       AND has_column_privilege(c.oid, a.attnum, 'SELECT')
"""


class Column(NamedTuple):
    kind: str
    relkind: str
    typmod: int


async def inspect_columns(conn: AsyncConnection, queries: Iterable[Query]) -> dict[tuple[str, str, str], Column]:
    requested = {(q.schema_name, q.table, col) for q in queries for col in q.columns}
    names = Jsonb([{"s": s, "t": t, "col": col} for s, t, col in requested])
    result = await conn.execute(_SQL, (names,))
    return {(s, t, col): Column(kind, relkind, typmod)
            for s, t, col, kind, relkind, typmod in await result.fetchall() if kind in _SUPPORTED}


async def catalog(policy: Policy) -> dict:
    binding = policy.binding
    async with connection(policy) as conn:
        metadata = await inspect_columns(conn, binding.queries.values())
    items = []
    for key, query in binding.queries.items():
        columns = []
        for col in query.columns:
            info = metadata.get((query.schema_name, query.table, col))
            columns.append({"name": col, "type": info.kind if info else None, "available": bool(info)})
        items.append({
            "query_id": key, "schema": query.schema_name, "table": query.table,
            "columns": columns, "filters": query.filters, "available": all(c["available"] for c in columns),
        })
    return {"max_rows": binding.max_rows, "timeout_ms": binding.timeout_ms, "queries": items}
