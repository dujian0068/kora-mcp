"""Registry record definitions and transactional SQL shared by single and batch writes."""

import hashlib
import os
from contextlib import aclosing
from dataclasses import dataclass
from uuid import UUID

from psycopg import errors
from psycopg.types.json import Jsonb

from kora_mcp.adapters.database import approval
from kora_mcp.core import numbers
from kora_mcp.core.config import config_decimal, validate_config
from kora_mcp.core.errors import GatewayError


@dataclass(frozen=True)
class Table:
    name: str
    key: str
    fields: tuple[str, ...]


# All SQL identifiers come from these constants. The order is also the lock order.
TABLES = {
    "sources": Table("kora_mcp.tool_source", "source_key", (
        "kind", "endpoint_ref", "secret_ref", "options",
    )),
    "groups": Table("kora_mcp.tool_group", "group_name", ("enabled",)),
    "tools": Table("kora_mcp.tool", "name", (
        "group_name", "kind", "source_key", "description", "enabled", "timeout_ms",
        "side_effects", "input_schema", "output_schema", "target",
    )),
}
_JSON_FIELDS = {"input_schema", "output_schema", "target", "options"}


def invalid(message):
    return GatewayError(422, "INVALID_CONFIG", message)


def conflict():
    return GatewayError(412, "PRECONDITION_FAILED", "记录已存在或已变更，请重新读取。")


def unavailable():
    return GatewayError(503, "STORE_UNAVAILABLE", "工具注册库不可用，请检查数据库连接和初始化状态。")


def load_record(raw):
    # PostgreSQL JSONB stores exact decimals. Apply the same check to legacy
    # records and direct database imports as to new configuration writes.
    try:
        return numbers.loads(raw, parse_decimal=config_decimal)
    except (ValueError, RecursionError):
        raise invalid("存量声明无法读取，请核对原始配置。") from None


def too_large():
    return GatewayError(413, "CATALOG_TOO_LARGE", "读取的工具声明或变更范围过大，请拆分清单。")


def read_budget():
    # Leave room for private routing fields while keeping the read-side bound
    # independent of the number of records in the registry.
    return int(os.getenv("MCP_MAX_RESPONSE_BYTES", "1048576")) + 65536


def table_for(resource: str) -> Table:
    if resource not in TABLES:
        raise invalid("资源类型无效。")
    return TABLES[resource]


def validate(resource: str, key: str, config: dict) -> dict:
    if not isinstance(key, str) or not isinstance(config, dict):
        raise invalid(f"{resource} 需要名称和配置对象。")
    config = validate_config(resource, key, config)
    if resource == "tools" and config["kind"] == "database":
        target = config["target"]
        digest = approval.query_digest(config["source_key"], target["query_id"])
        if not digest:
            raise invalid("查询未获批准。")
        config["target"] = {**target, approval.DIGEST: digest}
    return {field: config.get(field) for field in table_for(resource).fields}


def validate_edit(resource, key, config):
    """Only a managed tool edit can explicitly select its timeout policy."""
    if resource != "tools" or not isinstance(config, dict) or "inherit_timeout" not in config:
        return validate(resource, key, config)
    config = config.copy()
    inherit = config.pop("inherit_timeout")
    if config.get("kind") != "mcp" or type(inherit) is not bool:
        raise invalid("仅托管 MCP 工具可用布尔值 inherit_timeout 设置超时继承。")
    if not inherit and "timeout_ms" not in config:
        raise invalid("关闭超时继承时请指定 timeout_ms。")
    return {**validate(resource, key, config), "inherit_timeout": inherit}


def source_tag(key, kind, token, endpoint_ref):
    """Bind a review to the deployed HTTP destination, never to bearer tokens or DSNs."""
    if endpoint_ref is None:
        return token
    if kind == "database":
        return approval.source_tag(key, kind, token)
    endpoint = os.getenv(endpoint_ref.removeprefix("env:"), "")
    if not endpoint:
        return token
    digest = hashlib.sha256(f"endpoint\0{key}\0{token}\0{endpoint}".encode()).digest()
    return str(UUID(bytes=digest[:16]))


def public_record(resource, key, config, tag):
    """Keep approval metadata private and use the same tag on every source read."""
    if resource == "sources":
        tag = source_tag(key, config["kind"], tag, config["endpoint_ref"])
    if resource == "tools" and config["kind"] == "database":
        config["target"].pop(approval.DIGEST, None)
    return config, tag


async def check_sources(conn, keys, enabling_groups=(), *, importing=False):
    """Check the actual parents under lock, including those created by this batch."""
    if not keys and not enabling_groups:
        return
    table = TABLES["sources"]
    query = f"SELECT source_key, server_id, {', '.join(table.fields)} FROM {table.name} WHERE source_key = ANY(%s::text[])"
    params = [list(keys)]
    if enabling_groups:
        # Reopening a group can expose an enabled tool even when the batch
        # contains no tool entries. Lock each credentialed parent only once.
        query += """ OR (secret_ref IS NOT NULL AND source_key IN (
            SELECT source_key FROM kora_mcp.tool WHERE enabled AND group_name = ANY(%s::text[])
        ))"""
        params.append(list(enabling_groups))
    query += " ORDER BY source_key FOR SHARE NOWAIT"
    async with conn.cursor() as cur, aclosing(cur.stream(query, params)) as stream:
        async for row in stream:
            if row.pop("server_id"):
                if importing:
                    from .upstreams.storage import managed_only
                    raise managed_only()
                continue
            if row["kind"] == "mcp" and not row["secret_ref"]:
                raise invalid("请先为存量 MCP 来源配置认证或接管该来源。")
            validate("sources", row.pop("source_key"), row)


def impact_stamps(rows):
    return {row["name"]: str(row["write_token"]) for row in rows}


async def lock_impact_sources(conn, keys):
    """Include sources of unchanged group members in an import confirmation."""
    if not keys:
        return {}
    result = await conn.execute("""
        SELECT source_key, kind, coalesce((SELECT write_token FROM kora_mcp.mcp_server
            WHERE id=server_id FOR SHARE NOWAIT), write_token) AS write_token, endpoint_ref FROM kora_mcp.tool_source
        WHERE source_key = ANY(%s::text[]) ORDER BY source_key FOR SHARE NOWAIT
    """, (list(keys),))
    return {("group_source", row["source_key"]): source_tag(
        row["source_key"], row["kind"], str(row["write_token"]), row["endpoint_ref"])
        for row in await result.fetchall()}


def _target(table, key, tool_id):
    if tool_id is not None:
        if table is not TABLES["tools"]:
            raise ValueError("Only tools have a tool ID")
        return "id", tool_id
    return table.key, key


async def read(conn, table, key, *, lock=False, tool_id=None):
    column, value = _target(table, key, tool_id)
    query = f"SELECT {', '.join(table.fields)}, write_token FROM {table.name} WHERE {column} = %s"
    if lock:
        query += " FOR UPDATE NOWAIT"
    result = await conn.execute(query, (value,))
    return await result.fetchone()


async def tool_state(conn, key, *, lock=False, tool_id=None):
    """Lock routing metadata without decoding legacy schemas or the full target."""
    column, value = _target(TABLES["tools"], key, tool_id)
    query = f"""
        SELECT group_name, kind, source_key, enabled, write_token, side_effects,
               CASE kind
                   WHEN 'local' THEN jsonb_build_object('handler', target->'handler')
                   WHEN 'database' THEN jsonb_build_object(
                       'query_id', target->>'query_id', '_query_digest', target->>'_query_digest'
                   )
               END AS target
        FROM kora_mcp.tool WHERE {column} = %s
    """
    if lock:
        query += " FOR UPDATE NOWAIT"
    result = await conn.execute(query, (value,))
    return await result.fetchone()


def check_published(key, current, config):
    """Compare the locked tool with its proposed replacement, including aliases."""
    if current["kind"] == "local" or config["kind"] == "local":
        if current["kind"] != config["kind"] or current["target"] != config.get("target"):
            raise invalid(f"tools.{key} 的本地工具绑定已固定，不能更换处理器或切换工具类型。")
    if current["side_effects"] != config["side_effects"]:
        raise invalid(f"tools.{key} 已发布，不能更改读写属性。")


def split_token(row):
    token = str(row.pop("write_token"))
    return row, token


async def write(conn, table, key, config, expected, *, skip_existing=False, enabled_only=False,
                tool_id=None, return_id=False):
    fields_to_write = ("enabled",) if enabled_only else table.fields
    if table is TABLES["tools"] and not enabled_only and "inherit_timeout" in config:
        fields_to_write = (*fields_to_write, "inherit_timeout")
    values = []
    for field in fields_to_write:
        value = config[field]
        values.append(Jsonb(value, dumps=numbers.dumps) if field in _JSON_FIELDS and value is not None else value)
    fields = ", ".join(table.fields)
    if expected == "*":
        marks = ", ".join(["%s"] * len(values))
        columns = ", ".join(fields_to_write)
        query = f"INSERT INTO {table.name} ({table.key}, {columns}) VALUES (%s, {marks})"
        if skip_existing:
            query += f" ON CONFLICT ({table.key}) DO NOTHING"
        params = [key, *values]
    else:
        try:
            token = UUID(expected)
        except (TypeError, ValueError, AttributeError):
            raise conflict() from None
        setters = ", ".join(f"{field} = %s" for field in fields_to_write)
        column, value = _target(table, key, tool_id)
        query = f"UPDATE {table.name} SET {setters} WHERE {column} = %s AND write_token = %s"
        params = [*values, value, token]
    try:
        returning = "enabled" if enabled_only else fields
        if return_id:
            returning += ", id::text AS id"
        result = await conn.execute(f"{query} RETURNING {returning}, write_token", params)
    except errors.ForeignKeyViolation:
        if table is TABLES["sources"]:
            raise invalid(f"sources.{key} 仍被工具引用，无法变更来源类型。") from None
        raise invalid(f"tools.{key} 的分组或来源未登记，或来源类型不匹配。") from None
    row = await result.fetchone()
    if not row:
        if skip_existing:
            return None
        raise conflict()
    written, next_token = split_token(row)
    if expected != "*" and next_token == str(token):
        # A missing or disabled trigger would silently break all future ETags.
        # Every write runs inside a transaction, so fail closed and roll back.
        raise unavailable()
    return written, next_token


async def lock_references(conn, pending, *, update=False, tool_id=None):
    """Lock source and group dependencies before locking individual tools."""
    refs = {"sources": set(), "groups": set()}
    targets = {resource: set() for resource in TABLES}
    stamps, groups = {}, {}

    def include(tool):
        refs["groups"].add(tool["group_name"])
        if tool["source_key"]:
            refs["sources"].add(tool["source_key"])

    for resource, key, config in pending:
        targets[resource].add(key)
        if resource == "tools":
            include(config)
    if update and targets["tools"]:
        # The first read only identifies old dependencies. Verify each token
        # after acquiring the tool lock so a concurrent move cannot change them.
        query = "SELECT id, name, group_name, source_key, write_token FROM kora_mcp.tool WHERE "
        if tool_id is not None:
            result = await conn.execute(query + "id = %s", (tool_id,))
        else:
            result = await conn.execute(query + "name = ANY(%s::text[])", (list(targets["tools"]),))
        for row in await result.fetchall():
            include(row)
            stamps[("tool_id", row["name"])] = str(row["id"])
            stamps[("tools", row["name"])] = str(row["write_token"])

    for resource, keys in refs.items():
        table = TABLES[resource]
        fields = f"{table.key}, write_token" + (", enabled" if resource == "groups" else ", kind, endpoint_ref, server_id")
        # In an update batch lock the explicit parents in the same order as
        # shared references, even if the batch does not modify any of their tools.
        locks = [(keys - targets[resource], "SHARE")]
        if update:
            locks.append((targets[resource], "UPDATE"))
        for names, lock in locks:
            if not names:
                continue
            result = await conn.execute(
                f"SELECT {fields} FROM {table.name} WHERE {table.key} = ANY(%s::text[]) "
                f"ORDER BY {table.key} FOR {lock} NOWAIT", (list(names),),
            )
            for row in await result.fetchall():
                stamps[(resource, row[table.key])] = str(row["write_token"])
                if resource == "groups":
                    groups[row[table.key]] = row["enabled"]
                else:
                    # The old source matters even when the edit selects a new one.
                    key = row["source_key"]
                    if row["server_id"]:
                        server = await (await conn.execute(
                            "SELECT write_token,timeout_ms FROM kora_mcp.mcp_server WHERE id=%s FOR SHARE NOWAIT",
                            (row["server_id"],))).fetchone()
                        stamps[("managed", key)] = str(row["server_id"])
                        stamps[("server_timeout", key)] = server["timeout_ms"]
                        stamps[("deployed", key)] = str(server["write_token"])
                        continue
                    stamps[("deployed", key)] = source_tag(
                        key, row["kind"], str(row["write_token"]), row["endpoint_ref"])
    return stamps, groups


async def impact(conn, sources, groups=(), *, lock=True):
    """Find enabled dependents, including those in a temporarily disabled group."""
    if not sources and not groups:
        return []
    query = """
        SELECT name, source_key, group_name, side_effects, write_token FROM kora_mcp.tool
        WHERE enabled AND (source_key = ANY(%s::text[]) OR group_name = ANY(%s::text[]))
        ORDER BY name LIMIT 4097
    """
    if lock:
        query += " FOR SHARE NOWAIT"
    remaining, rows = read_budget(), []
    async with conn.cursor() as cur, aclosing(cur.stream(query, (list(sources), list(groups)))) as records:
        async for row in records:
            remaining -= 41 + sum(len(row[field] or "") for field in ("name", "group_name", "source_key"))
            if remaining < 0 or len(rows) >= 4096:
                raise GatewayError(413, "CATALOG_TOO_LARGE", "影响的工具过多，请分批停用或调整后再修改。")
            rows.append(row)
    return rows
