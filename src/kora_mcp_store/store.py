"""PostgreSQL registry with bounded queries by tool ID or public name."""

import asyncio
import hmac
import os
from contextlib import aclosing, asynccontextmanager

import psycopg
from psycopg import errors
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import set_json_loads
from psycopg_pool import AsyncConnectionPool

from kora_mcp.adapters.database import approval
from kora_mcp.adapters.mcp import security
from kora_mcp.core.config import json_equal, valid_name
from kora_mcp.core.errors import GatewayError

from . import records, routes
from .conditions import policy_changed, signature
from .imports import RegistryImporter
from .upstreams import authorization, routing
from .upstreams.storage import managed_only, secret_row, transaction


class _RegistryConnection(psycopg.AsyncConnection):
    """The pool logs connection errors and repr(conn) while retrying."""

    @classmethod
    async def connect(cls, *args, **kwargs):
        try:
            conn = await super().connect(*args, **kwargs)
            set_json_loads(records.load_record, conn)
            return conn
        except (psycopg.Error, OSError, ValueError):
            raise psycopg.OperationalError("工具注册库连接失败") from None

    def __repr__(self):
        return "<kora-mcp registry connection>"


async def _lock_tool(conn, key, config, expected, source_etag, *, stopping=False, full=False, tool_id=None,
                     timeout_omitted=False):
    """Lock both sides of a move in the same order as batch imports."""
    source = config["source_key"]
    if source and source_etag is None:
        raise GatewayError(428, "SOURCE_REQUIRED", "非本地工具需要来源 ETag，请先核对来源。")
    pending = [("tools", key, config)]
    stamps, groups = await records.lock_references(conn, pending, update=expected != "*", tool_id=tool_id)
    if tool_id is not None and stamps.get(("tool_id", key)) != tool_id:
        raise records.conflict()
    managed = any(kind == "managed" for kind, _ in stamps)
    if managed and (expected == "*" or ("managed", source) not in stamps):
        raise managed_only()
    if not managed and "inherit_timeout" in config:
        raise records.invalid("仅托管 MCP 工具可跟随服务器超时。")
    if source_etag is not None:
        if stamps.get(("deployed", source)) != source_etag:
            raise GatewayError(412, "PRECONDITION_FAILED", "来源或查询范围已变化，请重新核对。")
        if not stopping:
            await records.check_sources(conn, {source})
    current = None
    if expected != "*":
        current = (await records.read(conn, records.TABLES["tools"], key, lock=True, tool_id=tool_id)
                   if full or (managed and not stopping) else await records.tool_state(conn, key, lock=True, tool_id=tool_id))
        if (not current or str(current.pop("write_token")) != expected
                or stamps.get(("tools", key)) != expected):
            raise records.conflict()
        if not stopping:
            if managed:
                if any(not json_equal(current[field], value) for field, value in config.items()
                       if field not in {"enabled", "group_name", "timeout_ms", "inherit_timeout"}):
                    raise managed_only()
                if config.get("inherit_timeout"):
                    config["timeout_ms"] = stamps[("server_timeout", source)]
                elif timeout_omitted:
                    config["timeout_ms"] = current["timeout_ms"]
                elif config["timeout_ms"] != current["timeout_ms"]:
                    # A direct PUT changing the duration is also an explicit override.
                    config["inherit_timeout"] = False
            if managed and current["group_name"] != config["group_name"]:
                # Both preview and commit hold the server lock. The destination
                # group will become public through agent resolution.
                server = await secret_row(conn, stamps[("managed", source)])
                if not server:
                    raise security.key_error()
                security.check_public_fields(security.credential(server), config["group_name"])
            records.check_published(key, current, config)
    return current, stamps, groups


def _move_review(secret, key, config, current, groups, stamps):
    was_visible = current["enabled"] and groups[current["group_name"]] and not policy_changed(current)
    visible = config["enabled"] and groups.get(config["group_name"])
    enabled = [key] if visible and not was_visible else []
    token = signature(secret, None, "tool-move", [("tools", key, config), enabled], stamps)
    return {"will_enable": enabled, "move_token": token}


class Store:
    def __init__(self, dsn: str, *, workers_enabled=True):
        self._workers_enabled = workers_enabled
        self.importer = RegistryImporter(self._connection)
        self._pool = None
        if not dsn or not dsn.strip():
            return
        try:
            # Reject invalid connection strings before the pool can log parser details.
            conninfo_to_dict(dsn)
        except psycopg.Error:
            return
        self._pool = AsyncConnectionPool(
            dsn, connection_class=_RegistryConnection, open=False, min_size=0,
            max_size=8, max_waiting=64, timeout=2, reconnect_timeout=4,
            kwargs={
                "autocommit": True, "row_factory": dict_row, "connect_timeout": 2,
                "options": "-c statement_timeout=5000 -c lock_timeout=2000",
            },
        )

    @property
    def configured(self) -> bool:
        """Whether a registry pool exists. Use ready() to check actual database access."""
        return self._pool is not None

    async def open(self):
        if self._pool is not None:
            await self._pool.open(wait=False)

    async def close(self):
        if self._pool is not None:
            await self._pool.close(timeout=3)

    @asynccontextmanager
    async def _connection(self, timeout=5):
        if self._pool is None:
            raise records.unavailable()
        try:
            async with asyncio.timeout(timeout), self._pool.connection() as conn:
                yield conn
        except (errors.UniqueViolation, errors.SerializationFailure,
                errors.LockNotAvailable, errors.DeadlockDetected):
            raise records.conflict() from None
        except (psycopg.IntegrityError, psycopg.DataError):
            raise records.invalid("配置未通过数据库约束校验。") from None
        except (psycopg.Error, TimeoutError):
            raise records.unavailable() from None

    async def ready(self) -> bool:
        from .deployment import verify_runtime
        try:
            async with self._connection() as conn:
                await verify_runtime(conn, workers_enabled=self._workers_enabled)
                # Verify table and column access without reading any rows.
                await conn.execute(routes.query(by_id=True) + " LIMIT 0", ([], None, None))
            return True
        except GatewayError:
            return False

    async def load_upstream(self, server_id):
        """Return the encrypted connection only for a pending call or background job."""
        async with transaction(self) as db:
            return await secret_row(db, server_id)

    async def block_upstream(self, snapshot, code):
        await routing.block(self, snapshot, code)

    async def claim_upstream_refresh(self, server):
        return await authorization.claim_refresh(self, server)

    async def finish_upstream_refresh(self, server, lease, bundle):
        return await authorization.finish_refresh(self, server, lease, bundle)

    async def resolve(self, names: list[str], group: str | None = None, *, execution=False) -> dict[str, dict]:
        return await routes.lookup(self, names, group, by_id=False, execution=execution)

    async def resolve_ids(self, ids: list[str], group: str | None = None, *, execution=False) -> dict[str, dict]:
        return await routes.lookup(self, ids, group, by_id=True, execution=execution)

    async def reviewed_route(self, tool_id: str, expected: str, source_etag: str | None) -> dict | None:
        rows = await routes.lookup(self, [tool_id], None, by_id=True, execution=True, review=(expected, source_etag))
        return rows.get(tool_id)

    async def preview_records(self, groups: set[str], names: set[str]) -> tuple[set[str], dict]:
        """Read only the definitions on this OpenAPI preview page, including disabled rows."""
        remaining, known = records.read_budget(), {}
        async with self._connection() as conn:
            rows = await conn.execute(
                "SELECT group_name FROM kora_mcp.tool_group WHERE group_name = ANY(%s::text[])",
                (list(groups),),
            )
            present = {row["group_name"] for row in await rows.fetchall()}
            # Only compare importable configuration. Managed MCP settings are private to the editor.
            fields = ", ".join(records.TABLES["tools"].fields)
            query = f"""SELECT t.name, row_to_json(t)::text AS body FROM (
                          SELECT id, name, write_token, {fields}
                          FROM kora_mcp.tool WHERE name = ANY(%s::text[])
                        ) t"""
            async with conn.cursor() as cur, aclosing(cur.stream(query, (list(names),))) as stream:
                async for record in stream:
                    remaining -= len(record["body"].encode())
                    if remaining < 0:
                        raise records.too_large()
                    try:
                        row = records.load_record(record["body"])
                    except GatewayError as exc:
                        if exc.code != "INVALID_CONFIG":
                            raise
                        # A broken declaration still occupies its name. Never
                        # offer a create or a conditional update without a tag.
                        known[record["name"]] = None
                        continue
                    known[row.pop("name")] = records.split_token(row)
        return present, known

    async def configs_for_tools(self, names: list[str]) -> dict[str, dict]:
        """Return identity and publication flags without loading full tool schemas."""
        if not names:
            return {}
        async with self._connection() as conn:
            result = await conn.execute(
                """SELECT id::text AS id, name, source_key, side_effects,
                          CASE WHEN kind = 'mcp' THEN jsonb_build_object('remote_name', target->>'remote_name')
                               ELSE '{}'::jsonb END AS target
                   FROM kora_mcp.tool WHERE name = ANY(%s::text[])""",
                (names,),
            )
            return {row.pop("name"): row for row in await result.fetchall()}

    async def get(self, resource: str, key: str, *, tool_id=None) -> tuple[dict, str]:
        table = records.table_for(resource)
        async with self._connection() as conn:
            row = await records.read(conn, table, key, tool_id=tool_id)
            if not row:
                if tool_id is not None:
                    raise records.conflict()
                raise GatewayError(404, "NOT_FOUND", "未找到该记录。")
            if resource == "sources" and row["endpoint_ref"] is None:
                result = await conn.execute("""SELECT s.server_id::text, ms.write_token
                    FROM kora_mcp.tool_source s JOIN kora_mcp.mcp_server ms ON ms.id=s.server_id
                    WHERE s.source_key=%s""", (key,))
                server = await result.fetchone()
                if not server:
                    raise records.unavailable()
                return {"kind": "mcp", "server_id": server["server_id"]}, str(server["write_token"])
            return records.public_record(resource, key, *records.split_token(row))

    async def tool_name_for_update(self, tool_id, expected):
        # The name is needed for validation and the response only. All subsequent
        # locks and writes still use the supplied UUID and original condition.
        async with self._connection() as conn:
            result = await conn.execute(
                "SELECT name FROM kora_mcp.tool WHERE id = %s AND write_token = %s", (tool_id, expected)
            )
            row = await result.fetchone()
            if not row:
                raise records.conflict()
            return row["name"]

    async def create_tool(self, name, config, *, source_etag=None):
        config = await asyncio.to_thread(records.validate, "tools", name, config)
        async with self._connection() as conn, conn.transaction():
            await _lock_tool(conn, name, config, "*", source_etag)
            try:
                saved, tag = await records.write(conn, records.TABLES["tools"], name, config, "*", return_id=True)
            except errors.UniqueViolation:
                raise GatewayError(409, "NAME_CONFLICT", "工具名称已登记。") from None
            tool_id = saved.pop("id")
            config, tag = records.public_record("tools", name, saved, tag)
            return config, tag, {"id": tool_id}

    async def tool_detail(self, key: str, *, by_id=False) -> tuple[dict, str, dict]:
        """A single statement binds the editor to the source it actually displays."""
        column = "id" if by_id else "name"
        fields = ", ".join("t." + field for field in records.TABLES["tools"].fields)
        async with self._connection() as conn:
            result = await conn.execute(f"""
                SELECT t.id::text AS id, t.name, {fields}, t.write_token,
                       t.inherit_timeout, ms.timeout_ms AS server_timeout_ms,
                       coalesce(ms.write_token, s.write_token) AS source_token, s.endpoint_ref, {routing.ADMIN}
                FROM kora_mcp.tool t LEFT JOIN kora_mcp.tool_source s USING (source_key, kind)
                {routing.JOINS}
                WHERE t.{column} = %s
            """, (key,))
            row = await result.fetchone()
        if not row:
            raise GatewayError(404, "NOT_FOUND", "未找到该记录。")
        source, kind = row["source_key"], row["kind"]
        token, endpoint = row.pop("source_token"), row.pop("endpoint_ref")
        tool_id, name = row.pop("id"), row.pop("name")
        details = {"id": tool_id, "name": name} if by_id else {}
        details.update(routing.admin_fields(row))
        timeout = {k: row.pop(k) for k in ("inherit_timeout", "server_timeout_ms")}
        if details.get("server_id"):
            details.update(timeout)
        if source:
            tag = records.source_tag(source, kind, str(token), endpoint)
            details.update(source_etag=f'"{tag}"')
            if endpoint is not None:
                details["source_endpoint_ref"] = endpoint
        if kind == "database":
            target = row["target"]
            query_id = target.get("query_id")
            if info := approval.query_info(source, query_id):
                details["database_query"] = info
            if policy_changed(row):
                details["policy_changed"] = True
        config, tag = records.public_record("tools", name, *records.split_token(row))
        return config, tag, details

    async def source_impact(self, key: str) -> dict[str, str]:
        async with self._connection() as conn:
            return records.impact_stamps(await records.impact(conn, [key], lock=False))

    @staticmethod
    async def _group_impact(conn, key, tag, signing_key, *, lock):
        rows = await records.impact(conn, (), [key], lock=lock)
        members = [{k: row[k] for k in ("name", "source_key", "side_effects")} for row in rows]
        stamps = {("tools", row["name"]): str(row["write_token"]) for row in rows}
        stamps[("groups", key)] = tag
        sources = {row["source_key"] for row in rows if row["source_key"]}
        stamps.update(await records.lock_impact_sources(conn, sources))
        token = signature(signing_key, None, "group-enable", members, stamps) if signing_key else None
        return {"affected_tools": members, "impact_token": token}

    async def group_detail(self, key, *, signing_key):
        """Read the switch, members and their source versions from one snapshot."""
        async with self._connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            row = await records.read(conn, records.TABLES["groups"], key)
            if not row:
                raise GatewayError(404, "NOT_FOUND", "未找到该记录。")
            config, tag = records.split_token(row)
            details = await self._group_impact(conn, key, tag, signing_key, lock=False)
            return config, tag, details

    async def preview_move(self, key, config, expected, *, signing_key, source_etag=None, tool_id=None):
        if expected == "*" or not signing_key:
            raise GatewayError(428, "PRECONDITION_REQUIRED", "移动工具需要当前 ETag。")
        timeout_omitted = isinstance(config, dict) and "timeout_ms" not in config
        config = await asyncio.to_thread(records.validate_edit, "tools", key, config)
        async with self._connection() as conn, conn.transaction():
            current, stamps, groups = await _lock_tool(conn, key, config, expected, source_etag, tool_id=tool_id,
                                                       timeout_omitted=timeout_omitted)
            old, new = current["group_name"], config["group_name"]
            if old == new or new not in groups:
                raise records.invalid("请选择其他已登记的目标分组。")
            # A preview never reaches the FK check performed on an actual write.
            source = config["source_key"]
            if source:
                parent = await records.read(conn, records.TABLES["sources"], source)
                if (not parent or parent["kind"] != config["kind"]
                        or stamps.get(("sources", source)) != str(parent["write_token"])):
                    raise records.invalid("目标来源未登记或与工具类型不匹配。")
            return {
                "name": key, "from_group": old, "to_group": new,
                "from_enabled": groups[old], "to_enabled": groups[new],
                **_move_review(signing_key, key, config, current, groups, stamps),
            }

    async def delete_tool(self, tool_id, expected, *, source_etag=None):
        """Keep a discovered operation available for review without retaining the old binding."""
        async with self._connection() as conn, conn.transaction():
            row = await (await conn.execute("""
                SELECT name, source_key, group_name FROM kora_mcp.tool
                WHERE id = %s AND write_token = %s
            """, (tool_id, expected))).fetchone()
            if not row:
                raise records.conflict()
            # Use the same parent locks and deployed-source condition as a stop.
            # A broken declaration should not prevent its own removal.
            await _lock_tool(conn, row["name"], row, expected, source_etag, stopping=True, tool_id=tool_id)
            result = await conn.execute("SELECT kora_mcp.withdraw_tool(%s, %s) AS deleted", (tool_id, expected))
            if not (await result.fetchone())["deleted"]:
                raise records.conflict()

    async def set_tool_enabled(self, key, enabled, expected, *, source_etag=None, tool_id=None):
        """Use the stored declaration and update only the switch, preserving JSONB exactly."""
        if expected == "*" or type(enabled) is not bool:
            raise records.invalid("工具启停需要当前 ETag 和布尔型 enabled。")
        if enabled:
            config, tag = await self.get("tools", key, tool_id=tool_id)
            if tag != expected:
                raise records.conflict()
            config["enabled"] = True
            await asyncio.to_thread(records.validate, "tools", key, config)
        async with self._connection() as conn, conn.transaction():
            if not enabled:
                config = await records.tool_state(conn, key, tool_id=tool_id)
                if not config and tool_id is not None:
                    raise records.conflict()
                if not config:
                    raise GatewayError(404, "NOT_FOUND", "未找到该记录。")
                if str(config.pop("write_token")) != expected:
                    raise records.conflict()
                config["enabled"] = False
            row, _, _ = await _lock_tool(conn, key, config, expected, source_etag, stopping=not enabled,
                                         tool_id=tool_id)
            if enabled and policy_changed(row):
                raise GatewayError(412, "PRECONDITION_FAILED", "查询范围已变化，请先核对并完整保存工具。")
            table = records.TABLES["tools"]
            _, tag = await records.write(conn, table, key, config, expected, enabled_only=True, tool_id=tool_id)
            if not enabled:
                # Returning a full representation is optional for a stop. A
                # decoder failure must not roll back the checked switch update.
                try:
                    config = await records.read(conn, table, key, tool_id=tool_id)
                except GatewayError as exc:
                    if exc.code != "INVALID_CONFIG":
                        raise
                    return None, tag
                if not config or str(config.pop("write_token")) != tag:
                    raise records.conflict()
            return records.public_record("tools", key, config, tag)

    async def put(
        self, resource: str, key: str, config: dict, expected: str, *,
        source_etag: str | None = None, confirmed_tools: dict[str, str] | None = None,
        move_token: str | None = None, signing_key: bytes | None = None,
        group_impact_token: str | None = None, tool_id: str | None = None,
    ) -> tuple[dict, str]:
        table = records.table_for(resource)
        if source_etag is not None and (
            resource != "tools" or not isinstance(config, dict) or not config.get("source_key")
        ):
            raise records.conflict()
        disable_only = False
        if resource == "sources" and expected == "*" and isinstance(config, dict) and config.get("kind") == "mcp":
            raise managed_only()
        timeout_omitted = isinstance(config, dict) and "timeout_ms" not in config
        try:
            config = await asyncio.to_thread(records.validate_edit, resource, key, config)
        except GatewayError as exc:
            # A retired or incompatible local handler must still be stoppable.
            # Accept only a full, unchanged declaration with its switch turned off.
            if not (exc.status == 422 and resource == "tools" and expected != "*" and valid_name(key)
                    and isinstance(config, dict) and config.get("kind") == "local"
                    and config.get("enabled") is False and valid_name(config.get("group_name"))
                    and config.get("source_key") is None):
                raise
            config = {"output_schema": None, "source_key": None, **config}
            disable_only = True
        async with self._connection() as conn, conn.transaction():
            if resource == "tools":
                row, stamps, groups = await _lock_tool(conn, key, config, expected, source_etag, full=disable_only,
                                                       tool_id=tool_id, timeout_omitted=timeout_omitted)
                if disable_only:
                    if not row["enabled"] or not json_equal(config, {**row, "enabled": False}):
                        raise records.invalid("本地处理器不可用或声明已失效，仅允许单独停用已启用的工具。")
                if row and row["group_name"] != config["group_name"]:
                    if not move_token or not signing_key:
                        raise GatewayError(428, "MOVE_PREVIEW_REQUIRED", "跨组保存前请预览并确认工具可见性。")
                    review = _move_review(signing_key, key, config, row, groups, stamps)
                    if not move_token.isascii() or not hmac.compare_digest(move_token, review["move_token"]):
                        raise GatewayError(412, "PRECONDITION_FAILED", "工具、分组或来源已变化，请重新预览。")
                elif move_token is not None:
                    raise records.conflict()
            if resource == "sources" and expected != "*":
                row = await records.read(conn, table, key, lock=True)
                if not row:
                    raise records.conflict()
                if row["endpoint_ref"] is None or (config["kind"] == "mcp" and (
                        row["kind"] != "mcp" or not config["secret_ref"])):
                    raise managed_only()
                token = str(row.pop("write_token"))
                if records.source_tag(key, row["kind"], token, row["endpoint_ref"]) != expected:
                    raise records.conflict()
                expected = token
                if not json_equal(row, config):
                    impacted = records.impact_stamps(await records.impact(conn, [key]))
                    if impacted and row["kind"] != config["kind"]:
                        raise records.invalid(f"sources.{key} 仍被工具引用，无法变更来源类型。")
                    if impacted != (confirmed_tools or {}):
                        raise GatewayError(412, "PRECONDITION_FAILED", "请重新核对受此来源变更影响的启用工具。")
            if resource == "groups" and config["enabled"] and expected != "*":
                # Every member write takes a share lock on its old and new groups.
                # Lock this group first so the confirmed set cannot grow before commit.
                row = await records.read(conn, table, key, lock=True)
                if not row or str(row["write_token"]) != expected:
                    raise records.conflict()
                if not row["enabled"]:
                    impact = await self._group_impact(conn, key, expected, signing_key, lock=True)
                    if group_impact_token is None:
                        if impact["affected_tools"]:
                            raise GatewayError(428, "IMPACT_REQUIRED", "启用分组前请预览并确认组内已启用的工具。")
                    elif (not signing_key or not group_impact_token.isascii()
                          or not hmac.compare_digest(group_impact_token, impact["impact_token"])):
                        raise GatewayError(412, "PRECONDITION_FAILED", "分组、成员或来源已变化，请重新核对。")
                    await records.check_sources(conn, (), [key])
            written = await records.write(conn, table, key, config, expected, enabled_only=disable_only,
                                          tool_id=tool_id)
            if disable_only:
                return config, written[1]
            return records.public_record(resource, key, *written)

    async def page(
        self, resource: str, limit: int, after: str | None = None,
        group: str | None = None, source: str | None = None, *, q=None, include_id=False,
        enabled: bool | None = None, include_total=False,
    ) -> tuple[list[dict], str | None, int | None]:
        table = records.table_for(resource)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise GatewayError(400, "INVALID_LIMIT", "limit 应在 1 到 200 之间。")
        if resource != "tools" and any(value is not None for value in (group, source, q, enabled)):
            raise GatewayError(400, "INVALID_FILTER", "分组和来源筛选只适用于工具。")
        if resource == "tools":
            # The switch must apply to precisely the tool and source displayed
            # in this snapshot, even when the description and switch stay equal.
            # Read both immutable fields from the row even when a tool is
            # disabled or its full configuration cannot be decoded.
            identity = "t.id, t.side_effects, " if include_id else ""
            query = f"""
                SELECT {identity}t.name, t.group_name, t.kind, t.enabled, t.description,
                       t.write_token AS etag, coalesce(ms.write_token,s.write_token) AS source_etag,
                       t.source_key, s.endpoint_ref, {routing.ADMIN},
                       CASE WHEN t.kind = 'database' THEN t.target->>'query_id' END AS query_id,
                       CASE WHEN t.kind = 'database' THEN t.target->>'_query_digest' END AS digest
                FROM kora_mcp.tool AS t
                LEFT JOIN kora_mcp.tool_source AS s USING (source_key, kind)
                {routing.JOINS}
                WHERE true"""
        else:
            token = (""", server_id, coalesce((SELECT write_token FROM kora_mcp.mcp_server
                       WHERE id=server_id),write_token) AS write_token""" if resource == "sources" else "")
            query = f"SELECT {table.key}, {', '.join(table.fields)}{token} FROM {table.name} WHERE true"
        params = []
        sort_key = "t.name" if resource == "tools" else table.key
        where = ""
        if enabled is not None:
            where += " AND t.enabled = %s"
            params.append(enabled)
        if group is not None:
            where += " AND t.group_name = %s"
            params.append(group)
        if source is not None:
            where += " AND t.source_key = %s"
            params.append(source)
        if q:
            where += " AND (strpos(lower(t.name), lower(%s)) > 0 OR strpos(lower(t.description), lower(%s)) > 0)"
            params.extend((q, q))
        query += where
        count_params = tuple(params)
        if after is not None:
            query += f" AND {sort_key} > %s"
            params.append(after)
        query += f" ORDER BY {sort_key} LIMIT %s"
        query = f"SELECT row_to_json(item)::text AS body FROM ({query}) AS item"
        remaining = int(os.getenv("MCP_MAX_RESPONSE_BYTES", "1048576"))
        rows, next_key = [], None
        total = None
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            if include_total:
                # The count is for the entire filter, independent of the keyset cursor.
                await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await cur.execute(f"SELECT count(*) AS n FROM {table.name} t WHERE true{where}", count_params)
                total = (await cur.fetchone())["n"]
            async with aclosing(cur.stream(query, [*params, limit + 1])) as stream:
                async for record in stream:
                    if len(rows) == limit:
                        # The lookahead row belongs to the next page's budget.
                        next_key = rows[-1][table.key]
                        break
                    remaining -= len(record["body"].encode())
                    if remaining < 0:
                        raise GatewayError(413, "CATALOG_TOO_LARGE", "管理列表过大，请减小 limit。")
                    row = records.load_record(record["body"])
                    if resource == "tools":
                        row.update(routing.admin_fields(row))
                        row["etag"] = f'"{row["etag"]}"'
                        source_tag = row.pop("source_etag")
                        endpoint = row.pop("endpoint_ref")
                        key = row.pop("source_key")
                        query_id, digest = row.pop("query_id"), row.pop("digest")
                        if row["kind"] == "database" and not approval.matches(key, query_id, digest):
                            row["policy_changed"] = True
                        if source_tag is not None:
                            tag = records.source_tag(key, row["kind"], source_tag, endpoint)
                            row["source_etag"] = f'"{tag}"'
                    elif resource == "sources":
                        key = row.pop(table.key)
                        tag = records.source_tag(key, row["kind"], row.pop("write_token"), row["endpoint_ref"])
                        if sid := row.pop("server_id"):
                            row = {table.key: key, "kind": "mcp", "server_id": sid, "source_etag": f'"{tag}"'}
                        else:
                            row = {table.key: key, "etag": f'"{tag}"', "config": row}
                    else:
                        row = {table.key: row.pop(table.key), "config": row}
                    rows.append(row)
        return rows, next_key, total

    async def import_config(
        self, data: dict, *, update: bool = False, dry_run: bool = False, skip_existing: bool = False,
        preview_key: bytes | None = None, preview_token: str | None = None, preview_body: bytes | None = None,
    ) -> dict:
        return await self.importer.import_config(
            data, update=update, dry_run=dry_run, skip_existing=skip_existing,
            preview_key=preview_key, preview_token=preview_token, preview_body=preview_body,
        )

    async def discover(self, data: dict, *, dry_run: bool = False) -> dict:
        return await self.importer.discover(data, dry_run=dry_run)
