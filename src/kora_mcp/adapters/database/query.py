"""Build one equality-filtered SELECT from deployment identifiers and bound values."""

import re
from contextlib import aclosing

import psycopg
from psycopg import sql

from kora_mcp.adapters.output import process_output, response_limit, too_large
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from kora_mcp.core.schema import validator

from .catalog import inspect_columns
from .connection import connection
from .declarations import DatabaseTarget, Policy, Query
from .temporal import temporal_parameter

_DECIMAL = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


def _arguments(target: DatabaseTarget, arguments: dict, schema: dict) -> dict:
    if not isinstance(arguments, dict) or arguments.keys() != set(target.params.values()):
        raise ToolError("INVALID_ARGUMENT", "请提供且仅提供查询所需的参数。")
    # JSON Schema considers 1.0 an integer. Database filters require the
    # original integer token or an explicit decimal string, even for zero.
    for value in arguments.values():
        if type(value) not in (str, bool, int) or isinstance(value, str) and "\x00" in value:
            raise ToolError("INVALID_ARGUMENT", "查询参数只接受字符串、布尔值或整数。小数请用十进制字符串。")
    try:
        valid = validator(schema).is_valid(arguments)
    except Exception:
        raise ToolError("TOOL_UNAVAILABLE", "查询工具输入声明不可用。") from None
    if not valid:
        raise ToolError("INVALID_ARGUMENT", "查询参数不符合工具的输入声明。")
    return {col: arguments[name] for col, name in target.params.items()}


def _parameter(value, kind: str, typmod: int = -1) -> str:
    if kind == "boolean":
        expected = bool
    elif kind in ("smallint", "integer", "bigint"):
        expected = int
    else:
        expected = str
    if type(value) is not expected:
        raise ToolError("INVALID_ARGUMENT", "查询参数类型与字段不匹配。")
    if kind == "numeric" and not _DECIMAL.fullmatch(value):
        raise ToolError("INVALID_ARGUMENT", "精确小数必须使用十进制字符串。")
    if kind == "date" or kind.startswith("time"):
        return temporal_parameter(value, kind, typmod)
    # Bind text and let PostgreSQL infer the type from the column. In particular,
    # pass decimal digits verbatim without ever converting through binary floats.
    return str(value)


async def _select(conn, query: Query, values: dict, max_rows: int) -> dict:
    table = sql.Identifier(query.schema_name, query.table)
    # Hold an ACCESS SHARE lock through inspection and execution. An explicit
    # LOCK TABLE would require wider privileges than column-level SELECT.
    names = sql.SQL(", ").join(sql.Identifier(c) for c in query.columns)
    await conn.execute(sql.SQL("SELECT {} FROM ONLY {} LIMIT 0").format(names, table))
    metadata = await inspect_columns(conn, [query])
    if len(metadata) != len(query.columns):
        raise ToolError("UPSTREAM_ERROR", "查询字段不可用。")
    info = {col: column for (_, _, col), column in metadata.items()}
    if next(iter(info.values())).relkind == "r":
        # Normal tables must not implicitly include inherited child tables.
        table = sql.SQL("ONLY {}").format(table)

    columns = []
    numeric = []
    fields = {}
    for index, name in enumerate(query.columns):
        field = sql.Identifier(name)
        # PostgreSQL timetz equality includes the stored offset. Compare and
        # return UTC clock times, even when the row uses another offset.
        if info[name].kind == "time with time zone":
            field = sql.SQL("({} AT TIME ZONE 'UTC')").format(field)
        fields[name] = field
        # Preserve exact numeric values regardless of JSON float precision.
        if info[name].kind == "numeric":
            numeric.append(index)
            field = sql.SQL("{}::text").format(field)
        columns.append(field)
    where = sql.SQL("")
    args = []
    if query.filters:
        tests = [sql.SQL("{} = %s").format(fields[c]) for c in query.filters]
        where = sql.SQL("WHERE ") + sql.SQL(" AND ").join(tests)
        args = [_parameter(values[col], info[col].kind, info[col].typmod) for col in query.filters]

    # Bound an individual row in PostgreSQL before transferring it, then charge
    # the aggregate as rows stream in. Never materialize a full oversized result.
    statement = sql.SQL("""
        SELECT CASE WHEN octet_length(payload) <= %s THEN payload END
        FROM (
            SELECT json_build_array({})::text AS payload FROM {} {} LIMIT %s
        ) AS page
    """).format(sql.SQL(", ").join(columns), table, where)
    rows = []
    more = False
    remaining = response_limit()
    async with conn.cursor() as cur:
        stream = cur.stream(statement, (remaining, *args, max_rows + 1))
        async with aclosing(stream):
            async for (raw,) in stream:
                if len(rows) == max_rows:
                    more = True
                    break
                if raw is None or (remaining := remaining - len(raw.encode())) < 0:
                    raise too_large()
                row = numbers.loads(raw)
                if any(row[index] is not None and not _DECIMAL.fullmatch(row[index]) for index in numeric):
                    raise ToolError("OUTPUT_INVALID", "查询结果的精确小数列包含非有限值。")
                rows.append(row)
    return {"columns": query.columns, "rows": rows, "row_count": len(rows), "truncated": more}


async def invoke(policy: Policy, target: DatabaseTarget, arguments: dict, schema: dict) -> str:
    try:
        query = policy.binding.query(target)
    except ValueError:
        raise ToolError("TOOL_UNAVAILABLE", "查询配置不可用。") from None
    values = await process_output(_arguments, target, arguments, schema)
    async with connection(policy) as conn:
        try:
            result = await _select(conn, query, values, target.max_rows)
        except psycopg.DataError:
            raise ToolError("INVALID_ARGUMENT", "查询参数格式无效或超出字段范围。") from None
    return await process_output(numbers.dumps, result)
