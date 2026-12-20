"""One-time database provisioning. The server process never needs the owner DSN."""

import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import tuple_row

from kora_mcp.core.errors import GatewayError

ROLE = "kora_mcp_runtime"
_MIGRATION = Path(__file__).resolve().parent / "migrations" / "001_gateway.sql"
_GROUP_INDEX = _MIGRATION.with_name("003_group_listing.sql")
_IDENTITY = _MIGRATION.with_name("004_tool_identity.sql")
_SERVERS = _MIGRATION.with_name("005_mcp_servers.sql")
_AUTH = _MIGRATION.with_name("006_upstream_auth.sql")
_WITHDRAW = _MIGRATION.with_name("007_withdraw_tool.sql")
_INHERIT_TIMEOUT = _MIGRATION.with_name("008_inherit_timeout.sql")
_COLUMNS = {
    "tool_group": ("group_name", "enabled"),
    "tool_source": ("source_key", "kind", "endpoint_ref", "secret_ref", "options"),
    "tool": ("name", "group_name", "kind", "source_key", "description", "enabled",
             "timeout_ms", "side_effects", "input_schema", "output_schema", "target", "inherit_timeout"),
}


_COLUMN_TYPES = {
    "enabled": "bool", "side_effects": "bool", "timeout_ms": "int4", "write_token": "uuid",
    "options": "jsonb", "input_schema": "jsonb", "output_schema": "jsonb", "target": "jsonb",
    "inherit_timeout": "bool",
}
_NULLABLE = {("tool", "source_key"), ("tool", "output_schema"), ("tool_source", "secret_ref")}
_FOREIGN_KEYS = {
    (("group_name",), "tool_group", ("group_name",)),
    (("source_key", "kind"), "tool_source", ("source_key", "kind")),
}


async def init_db(dsn: str) -> dict:
    # The migration owns BEGIN/COMMIT and creates a fresh schema. Never replace a
    # partial or incompatible schema, even if init-db is run more than once.
    try:
        async with await psycopg.AsyncConnection.connect(
            dsn, autocommit=True, connect_timeout=3, options="-c statement_timeout=10000"
        ) as conn:
            # Session lock spans the independently committed, restartable migration steps.
            await conn.execute("SELECT pg_advisory_lock(hashtext('kora_mcp.init-db'))")
            result = await conn.execute("SELECT to_regnamespace('kora_mcp') IS NULL")
            created = (await result.fetchone())[0]
            if created:
                await conn.execute(_MIGRATION.read_text(encoding="utf-8"))
            result = await conn.execute("""
                SELECT count(*) FROM pg_class WHERE relnamespace='kora_mcp'::regnamespace
                AND relname=ANY(%s::text[])
            """, (list(_SERVERS_005),))
            installed = (await result.fetchone())[0]
            if installed not in (0, len(_SERVERS_005)):
                raise _schema_conflict("005 结构不完整")
            await _verify_base(conn, managed=bool(installed), before_timeout=True)
            await _ensure_group_index(conn)
            result = await conn.execute("""
                SELECT FROM pg_attribute WHERE attrelid = 'kora_mcp.tool'::regclass
                  AND attname = 'id' AND NOT attisdropped
            """)
            if await result.fetchone() is None:
                await conn.execute(_IDENTITY.read_text(encoding="utf-8"))
            await _verify_identity(conn)
            if not installed:
                await conn.execute(_SERVERS.read_text(encoding="utf-8"))
            auth = await conn.execute("SELECT to_regclass('kora_mcp.mcp_oauth_flow') IS NOT NULL")
            if not (await auth.fetchone())[0]:
                await verify_managed(conn, before_auth=True)
                await conn.execute(_AUTH.read_text(encoding="utf-8"))
            await verify_managed(conn)
            installed = await conn.execute("SELECT to_regprocedure('kora_mcp.withdraw_tool(uuid,uuid)') IS NOT NULL")
            if not (await installed.fetchone())[0]:
                await conn.execute(_WITHDRAW.read_text(encoding="utf-8"))
            await _verify_withdraw(conn)
            installed = await conn.execute("""
                SELECT FROM pg_attribute WHERE attrelid='kora_mcp.tool'::regclass
                AND attname='inherit_timeout' AND NOT attisdropped
            """)
            if await installed.fetchone() is None:
                await conn.execute(_INHERIT_TIMEOUT.read_text(encoding="utf-8"))
            await _verify_base(conn)
            return {"created": created}
    except (psycopg.Error, TimeoutError):
        raise GatewayError(503, "INIT_FAILED", "初始化失败，请检查数据库连接、权限和已有结构。") from None


def _schema_conflict(reason):
    return GatewayError(409, "SCHEMA_CONFLICT", f"注册库结构不兼容（{reason}），请先核对迁移。")


async def _ensure_group_index(conn):
    """Upgrade old installations without rebuilding indexes on repeated init."""
    result = await conn.execute("SELECT to_regclass('kora_mcp.tool_group_name_idx') IS NULL")
    if (await result.fetchone())[0]:
        await conn.execute(_GROUP_INDEX.read_text(encoding="utf-8"))
    result = await conn.execute("""
        SELECT i.indisvalid AND i.indpred IS NULL AND i.indnkeyatts = 2 AND am.amname = 'btree'
               AND pg_get_indexdef(i.indexrelid, 1, true) = 'group_name'
               AND pg_get_indexdef(i.indexrelid, 2, true) = 'name'
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
        JOIN pg_catalog.pg_am am ON am.oid = c.relam
        WHERE i.indrelid = 'kora_mcp.tool'::regclass
          AND i.indexrelid = to_regclass('kora_mcp.tool_group_name_idx')
    """)
    current = await result.fetchone()
    if not current or not current[0]:
        raise _schema_conflict("tool_group_name_idx 需要覆盖全部工具的 (group_name, name)")


async def _verify_base(conn, *, managed=True, before_timeout=False):
    """Check the routing invariants without scanning or changing any user records."""
    result = await conn.execute("""
        SELECT c.relname, a.attname, ty.typname, a.attnotnull, a.atthasdef
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
        JOIN pg_catalog.pg_type ty ON ty.oid = a.atttypid
        WHERE c.relnamespace = 'kora_mcp'::regnamespace AND c.relkind = 'r'
          AND c.relname = ANY(%s::text[]) AND ty.typnamespace = 'pg_catalog'::regnamespace
          AND a.attnum > 0 AND NOT a.attisdropped
          AND EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t
                      WHERE t.tgrelid = c.oid AND t.tgenabled IN ('O', 'A')
                        AND t.tgfoid = to_regprocedure('kora_mcp.rotate_write_token()')
                        AND t.tgtype = 19 AND t.tgqual IS NULL AND t.tgattr = ''::int2vector)
    """, (list(_COLUMNS),))
    columns = {(table, name): (kind, required, default)
               for table, name, kind, required, default in await result.fetchall()}
    for table, fields in _COLUMNS.items():
        for field in (*fields, "write_token"):
            if before_timeout and field == "inherit_timeout":
                continue
            kind, required, default = columns.get((table, field), (None, None, None))
            if (kind != _COLUMN_TYPES.get(field, "text")
                    or required != ((table, field) not in _NULLABLE and
                                    not (managed and table == "tool_source" and field == "endpoint_ref"))
                    or (field in ("write_token", "inherit_timeout") and not default)):
                raise _schema_conflict(f"{table}.{field} 或写入令牌触发器")

    if not before_timeout:
        result = await conn.execute("""
            SELECT FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE a.attrelid='kora_mcp.tool'::regclass AND a.attname='inherit_timeout'
              AND pg_get_expr(d.adbin, d.adrelid)='false'
              AND EXISTS (SELECT FROM pg_constraint WHERE conrelid=a.attrelid AND contype='c'
                          AND conname='tool_inherit_mcp_timeout' AND convalidated)
        """)
        if await result.fetchone() is None:
            raise _schema_conflict("008 工具超时继承字段默认值或约束")

    primary, references = {}, set()
    for table, constraint, fields, target, foreign, _ in await _registry_keys(conn, _COLUMNS):
        if constraint == "p":
            primary[table] = fields
        elif table == "tool" and constraint == "f":
            references.add((tuple(fields), target, tuple(foreign)))
    for table, fields in _COLUMNS.items():
        if primary.get(table) != [fields[0]]:
            raise _schema_conflict(f"{table} 主键应为 {fields[0]}")
    if not _FOREIGN_KEYS.issubset(references):
        raise _schema_conflict("tool 的分组外键或来源复合外键")


async def _registry_keys(conn, tables):
    # Compare keys by their ordered column names, independent of deployment-specific
    # constraint names. A foreign key to a namesake in another schema is not valid.
    result = await conn.execute("""
        SELECT src.relname, c.contype,
               ARRAY(SELECT a.attname::text
                     FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, pos)
                     JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
                     ORDER BY k.pos),
               dst.relname,
               ARRAY(SELECT a.attname::text
                     FROM unnest(c.confkey) WITH ORDINALITY AS k(attnum, pos)
                     JOIN pg_catalog.pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.attnum
                     ORDER BY k.pos), c.confdeltype
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class src ON src.oid = c.conrelid
        LEFT JOIN pg_catalog.pg_class dst ON dst.oid = c.confrelid AND dst.relnamespace = src.relnamespace
        JOIN pg_catalog.pg_index i ON i.indexrelid = c.conindid AND i.indisvalid
        WHERE src.relnamespace = 'kora_mcp'::regnamespace AND src.relname = ANY(%s::text[])
          AND c.contype IN ('p', 'f', 'u') AND c.convalidated
          AND (NOT c.condeferrable OR (src.relname='mcp_item' AND c.contype='f'
               AND dst.relname='tool' AND NOT c.condeferred))
          AND (c.contype <> 'f' OR c.confupdtype='a')
    """, (list(tables),))
    return await result.fetchall()


async def _verify_identity(conn):
    result = await conn.execute("""
        SELECT a.atttypid = 'uuid'::regtype AND a.attnotnull
               AND pg_get_expr(d.adbin, d.adrelid) = 'gen_random_uuid()'
               AND EXISTS (
                   SELECT FROM pg_index i
                   WHERE i.indrelid = a.attrelid AND i.indisunique AND i.indisvalid
                     AND i.indimmediate AND i.indpred IS NULL
                     AND i.indnkeyatts = 1 AND i.indkey[0] = a.attnum
               )
               AND EXISTS (
                   SELECT FROM pg_trigger t
                   WHERE t.tgrelid = a.attrelid AND t.tgenabled IN ('O','A')
                     AND t.tgfoid = to_regprocedure('kora_mcp.keep_tool_identity()')
                     AND t.tgtype = 19 AND t.tgqual IS NULL
                     AND (t.tgattr = ''::int2vector OR
                          (a.attnum = ANY(t.tgattr) AND e.attnum = ANY(t.tgattr)))
               )
        FROM pg_attribute a
        JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        JOIN pg_attribute e ON e.attrelid = a.attrelid AND e.attname = 'side_effects'
        WHERE a.attrelid = 'kora_mcp.tool'::regclass AND a.attname = 'id' AND NOT a.attisdropped
    """)
    row = await result.fetchone()
    if not row or not row[0]:
        raise _schema_conflict("工具 UUID、唯一索引、默认值或读写属性保护触发器")


async def _verify_withdraw(conn):
    result = await conn.execute("""
        SELECT 1 FROM pg_proc p
        WHERE p.oid=to_regprocedure('kora_mcp.withdraw_tool(uuid,uuid)')
          AND p.prosecdef AND p.prorettype='boolean'::regtype
          AND 'search_path=pg_catalog, pg_temp'=ANY(p.proconfig)
          AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) acl
                          WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE')
          AND EXISTS (SELECT FROM pg_constraint WHERE conrelid='kora_mcp.mcp_item'::regclass
                      AND contype='f' AND confrelid='kora_mcp.tool'::regclass
                      AND condeferrable AND NOT condeferred)
    """)
    if await result.fetchone() is None:
        raise _schema_conflict("007 工具删除函数或发现项约束")


async def verify_registry(conn):
    # Deployment connections return tuples, pooled runtime connections return dicts.
    async with conn.cursor(row_factory=tuple_row) as cur:
        await _verify_base(cur)
        await _verify_identity(cur)
    await verify_managed(conn)
    await _verify_withdraw(conn)


async def provision_runtime(dsn: str):
    password = os.getenv("MCP_RUNTIME_PASSWORD", "")
    owner_password = conninfo_to_dict(dsn).get("password") or os.getenv("PGPASSWORD")
    if not password or password == owner_password:
        raise GatewayError(400, "RUNTIME_PASSWORD", "请为运行账户设置独立的 MCP_RUNTIME_PASSWORD。")
    try:
        async with await psycopg.AsyncConnection.connect(dsn, connect_timeout=4) as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('kora_mcp.runtime'))")
            await verify_registry(conn)
            marker = "kora-mcp runtime for " + conn.info.dbname
            existing = await conn.execute("""
                SELECT shobj_description(oid, 'pg_authid'), rolsuper OR rolcreatedb
                    OR rolcreaterole OR rolreplication OR rolbypassrls
                    OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
                    OR EXISTS (SELECT 1 FROM pg_database d WHERE d.datdba = r.oid)
                    OR EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspowner = r.oid)
                    OR EXISTS (SELECT 1 FROM pg_class c WHERE c.relowner = r.oid)
                FROM pg_roles r WHERE rolname = %s
            """, (ROLE,))
            row = await existing.fetchone()
            if row is None:
                await conn.execute("CREATE ROLE kora_mcp_runtime NOLOGIN NOINHERIT")
                await conn.execute(sql.SQL("COMMENT ON ROLE kora_mcp_runtime IS {}").format(sql.Literal(marker)))
            elif row != (marker, False):
                raise GatewayError(409, "ROLE_CONFLICT", "运行账户已被其他用途占用或拥有额外权限，拒绝接管。")

            # Send a SCRAM verifier instead of a plaintext password in the DDL.
            verifier = conn.pgconn.encrypt_password(password.encode(), ROLE.encode(), b"scram-sha-256")
            await conn.execute(sql.SQL("ALTER ROLE kora_mcp_runtime LOGIN NOINHERIT PASSWORD {}").format(
                sql.Literal(verifier.decode("ascii"))))
            await conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO kora_mcp_runtime").format(
                sql.Identifier(conn.info.dbname)))
            await conn.execute("REVOKE ALL ON SCHEMA kora_mcp FROM kora_mcp_runtime")
            await conn.execute("GRANT USAGE ON SCHEMA kora_mcp TO kora_mcp_runtime")
            for table, columns in _COLUMNS.items():
                # The key is insert-only. PostgreSQL alone rotates write_token.
                await conn.execute(f"REVOKE ALL ON kora_mcp.{table} FROM kora_mcp_runtime")
                await conn.execute(f"""
                    GRANT SELECT, INSERT ({', '.join(columns)}), UPDATE ({', '.join(columns[1:])})
                    ON kora_mcp.{table} TO kora_mcp_runtime
                """)
                result = await conn.execute("""
                    SELECT has_table_privilege(%s, %s, 'DELETE, TRUNCATE, TRIGGER')
                        OR has_schema_privilege(%s, 'kora_mcp', 'CREATE')
                        OR has_column_privilege(%s, %s, 'write_token', 'INSERT,UPDATE')
                        OR has_column_privilege(%s, %s, %s::text, 'UPDATE')
                """, (ROLE, "kora_mcp." + table, ROLE, ROLE, "kora_mcp." + table,
                      ROLE, "kora_mcp." + table, columns[0]))
                if (await result.fetchone())[0]:
                    raise GatewayError(409, "ROLE_CONFLICT", "运行账户继承了过多权限，请检查数据库授权。")
            result = await conn.execute("""
                SELECT has_column_privilege(%s, 'kora_mcp.tool', 'id', 'INSERT,UPDATE')
            """, (ROLE,))
            if (await result.fetchone())[0]:
                raise GatewayError(409, "ROLE_CONFLICT", "运行账户不得写入工具 ID。")
            await _grant_managed(conn)
    except (psycopg.Error, TimeoutError):
        raise GatewayError(503, "PROVISION_FAILED", "运行账户配置失败，请检查迁移账户权限。") from None

# Columns which can be set at creation, columns allowed on later updates.
_CONFIG = "name endpoint auth_type prefix timeout_ms auto_discover interval_seconds"
_STATE = ("health verified auth_blocked catalog_ready last_checked_at last_discovered_at "
          "last_error_code next_probe_at next_discovery_at")
_SERVERS_005 = {
    "mcp_server": (_CONFIG, _CONFIG + " enabled updated_at"),
    "mcp_server_secret": ("server_id key_id nonce ciphertext", "key_id nonce ciphertext rotated_at"),
    "mcp_server_state": ("server_id", _STATE),
    "mcp_job": ("server_id server_token kind trigger_kind",
                "status lease_id lease_until started_at finished_at duration_ms page_count tool_count "
                "bytes_read new_count changed_count missing_count review_count error_code"),
    "mcp_scan_stage": ("job_id remote_name definition", ""),
    "mcp_item": ("server_id remote_name tool_id status definition", "tool_id status definition updated_at"),
}
_MANAGED = {
    **_SERVERS_005,
    "mcp_server_secret": ("server_id key_id nonce ciphertext", "key_id nonce ciphertext rotated_at refresh_id refresh_until"),
    "mcp_oauth_flow": ("flow_key key_id nonce ciphertext", ""),
}
_DELETABLE = ("mcp_item", "mcp_scan_stage", "mcp_oauth_flow")
# Exact defaults used by the registration and worker INSERTs in migration 005.
_MANAGED_DEFAULTS = {
    "mcp_server": {
        "id": "gen_random_uuid()", "write_token": "gen_random_uuid()", "created_at": "now()",
        "updated_at": "now()", "prefix": "''::text", "timeout_ms": "30000", "enabled": "false",
        "auto_discover": "false", "interval_seconds": "600",
    },
    "mcp_server_secret": {"rotated_at": "now()"},
    "mcp_server_state": {
        "health": "'unknown'::text", "verified": "false", "auth_blocked": "false", "catalog_ready": "false",
    },
    "mcp_job": {
        "id": "gen_random_uuid()", "created_at": "now()", "status": "'queued'::text",
        "page_count": "0", "tool_count": "0", "bytes_read": "0", "new_count": "0",
        "changed_count": "0", "missing_count": "0", "review_count": "0",
    },
    "mcp_item": {"id": "gen_random_uuid()", "write_token": "gen_random_uuid()", "updated_at": "now()"},
}
_MANAGED_INDEXES = {
    # Table, ordered key columns, partial predicate. Only the active-job index is unique.
    "mcp_probe_due_idx": ("mcp_server_state", "next_probe_at,server_id", "(next_probe_at IS NOT NULL)"),
    "mcp_discovery_due_idx": ("mcp_server_state", "next_discovery_at,server_id", "(next_discovery_at IS NOT NULL)"),
    "mcp_job_active_uk": ("mcp_job", "server_id", "(status = ANY (ARRAY['queued'::text, 'running'::text]))"),
    "mcp_job_queue_idx": ("mcp_job", "created_at,id", "(status = 'queued'::text)"),
    "mcp_job_expiry_idx": ("mcp_job", "lease_until,id", "(status = 'running'::text)"),
    "mcp_job_server_idx": ("mcp_job", "server_id,created_at DESC,id DESC", None),
    "mcp_job_recent_idx": ("mcp_job", "created_at DESC,id DESC", None),
    "mcp_job_cleanup_idx": ("mcp_job", "finished_at,id", "(finished_at IS NOT NULL)"),
    "mcp_item_status_idx": ("mcp_item", "server_id,status,remote_name,id", None),
    "mcp_item_global_status_idx": ("mcp_item", "status,server_id,remote_name,id", None),
}
_MANAGED_TYPES = {
    field: kind for kind, fields in (
        ("uuid", "id write_token server_id server_token lease_id tool_id job_id flow_key refresh_id"),
        ("timestamp with time zone", "created_at updated_at started_at finished_at lease_until rotated_at "
                                     "next_probe_at next_discovery_at last_checked_at last_discovered_at refresh_until"),
        ("integer", "timeout_ms interval_seconds page_count tool_count new_count changed_count missing_count review_count"),
        ("bigint", "bytes_read duration_ms"), ("bytea", "nonce ciphertext"), ("jsonb", "definition"),
        ("boolean", "enabled auto_discover verified auth_blocked catalog_ready"),
    ) for field in fields.split()
}
_OPTIONAL = set(("lease_id lease_until refresh_id refresh_until started_at finished_at duration_ms error_code last_checked_at "
                 "last_discovered_at last_error_code next_probe_at next_discovery_at tool_id").split())


async def _verify_managed_keys(cur):
    keys, foreign_keys = set(), set()
    for table, kind, fields, target, foreign, on_delete in await _registry_keys(cur, [*_MANAGED, "tool_source"]):
        if kind == "f":
            foreign_keys.add((table, tuple(fields), target, tuple(foreign), on_delete))
        else:
            keys.add((table, kind, tuple(fields)))
    required = {
        ("mcp_server", "p", ("id",)), ("mcp_server_secret", "p", ("server_id",)),
        ("mcp_server_state", "p", ("server_id",)), ("mcp_job", "p", ("id",)),
        ("mcp_scan_stage", "p", ("job_id", "remote_name")), ("mcp_item", "p", ("id",)),
        ("tool_source", "u", ("server_id",)), ("mcp_server", "u", ("endpoint",)),
        ("mcp_server", "u", ("name",)), ("mcp_server_secret", "u", ("key_id", "nonce")),
        ("mcp_item", "u", ("tool_id",)), ("mcp_item", "u", ("server_id", "remote_name")),
    }
    server_refs = ("tool_source", "mcp_item", "mcp_job", "mcp_server_state", "mcp_server_secret")
    references = {
        *((table, ("server_id",), "mcp_server", ("id",), "a") for table in server_refs),
        ("mcp_item", ("tool_id",), "tool", ("id",), "a"),
        ("mcp_scan_stage", ("job_id",), "mcp_job", ("id",), "c"),
    }
    if not required.issubset(keys) or not references.issubset(foreign_keys):
        raise _schema_conflict("005 主键、外键或唯一约束")
    await cur.execute("""
        SELECT FROM pg_constraint c WHERE c.conrelid='kora_mcp.tool_source'::regclass
          AND c.contype='c' AND c.convalidated AND c.conname='tool_source_connection_check'
          AND (SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_attribute a
               WHERE a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey))
              = ARRAY['endpoint_ref','kind','options','secret_ref','server_id']
    """)
    if await cur.fetchone() is None:
        raise _schema_conflict("005 来源连接约束")


async def verify_managed(conn, *, before_auth=False):
    """Check the migration, guards and indexed invariants without reading credentials."""
    async with conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute("""
            SELECT c.relname, a.attname, a.atttypid::regtype::text, a.attnotnull,
                   pg_get_expr(d.adbin,d.adrelid)
            FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
            LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE c.relnamespace='kora_mcp'::regnamespace AND c.relkind='r'
              AND c.relname=ANY(%s::text[]) AND a.attnum>0 AND NOT a.attisdropped
        """, ([*_MANAGED, "tool_source"],))
        rows = await cur.fetchall()
        cols = {(t, k): (typ, req) for t, k, typ, req, _ in rows}
        defaults = {(t, k): default for t, k, _, _, default in rows}
        for table, (insert, update) in (_SERVERS_005 if before_auth else _MANAGED).items():
            expected = _MANAGED_DEFAULTS.get(table, {})
            for name in dict.fromkeys([*expected, *insert.split(), *update.split()]):
                required = name not in _OPTIONAL and (table, name) != ("mcp_item", "definition")
                if (cols.get((table, name)) != (_MANAGED_TYPES.get(name, "text"), required)
                        or defaults.get((table, name)) != expected.get(name)):
                    raise _schema_conflict(f"{table}.{name}")
        if (cols.get(("tool_source", "server_id")) != ("uuid", False)
                or cols.get(("tool_source", "endpoint_ref")) != ("text", False)):
            raise _schema_conflict("005 来源列")
        await _verify_managed_keys(cur)
        if not before_auth:
            await cur.execute("""
                SELECT to_regclass('kora_mcp.mcp_oauth_flow_expiry_idx') IS NOT NULL
                AND EXISTS (SELECT FROM pg_constraint WHERE conrelid='kora_mcp.mcp_oauth_flow'::regclass
                            AND contype='p' AND pg_get_constraintdef(oid)='PRIMARY KEY (flow_key)')
                AND EXISTS (SELECT FROM pg_constraint WHERE conrelid='kora_mcp.mcp_server'::regclass
                            AND conname='mcp_server_auth_methods' AND convalidated)
                AND EXISTS (SELECT FROM pg_constraint WHERE conrelid='kora_mcp.mcp_server_secret'::regclass
                            AND conname='mcp_refresh_lease' AND convalidated)
            """)
            if (not (await cur.fetchone())[0] or cols.get(("mcp_oauth_flow", "expires_at")) !=
                    ("timestamp with time zone", True) or not defaults.get(("mcp_oauth_flow", "expires_at"))):
                raise _schema_conflict("006 上游认证")
        await cur.execute("""
            SELECT t.tgname, c.relname, p.proname, t.tgtype FROM pg_trigger t
            JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_proc p ON p.oid=t.tgfoid
            WHERE c.relnamespace='kora_mcp'::regnamespace AND p.pronamespace=c.relnamespace
            AND t.tgenabled IN ('O','A') AND t.tgqual IS NULL AND NOT t.tgisinternal
            AND (t.tgattr = ''::int2vector OR (p.proname='guard_mcp_route' AND
                 ARRAY(SELECT a.attname::text FROM pg_attribute a
                       WHERE a.attrelid=c.oid AND a.attnum=ANY(t.tgattr))
                 @> ARRAY['kind','source_key','target']))
        """)
        if not {
            ("mcp_item_guard", "mcp_item", "guard_mcp_item", 31),
            ("mcp_route_guard", "tool", "guard_mcp_route", 19),
            ("managed_source_guard", "tool_source", "guard_managed_source", 19),
            ("mcp_item_update", "mcp_item", "rotate_write_token", 19),
            ("mcp_server_update", "mcp_server", "rotate_write_token", 19),
        }.issubset(set(await cur.fetchall())):
            raise _schema_conflict("005 触发器")
        await cur.execute("""
            SELECT idx.relname, tbl.relname, i.indisunique,
                   ARRAY(SELECT pg_get_indexdef(idx.oid,n,true) ||
                            CASE WHEN pg_index_column_has_property(idx.oid,n,'desc') THEN ' DESC' ELSE '' END
                         FROM generate_series(1,i.indnkeyatts) n ORDER BY n),
                   pg_get_expr(i.indpred,i.indrelid)
            FROM pg_index i JOIN pg_class idx ON idx.oid=i.indexrelid
            JOIN pg_class tbl ON tbl.oid=i.indrelid JOIN pg_am am ON am.oid=idx.relam
            WHERE idx.relnamespace='kora_mcp'::regnamespace AND idx.relname=ANY(%s::text[])
              AND i.indisvalid AND i.indisready AND am.amname='btree'
        """, (list(_MANAGED_INDEXES),))
        indexes = {name: (table, unique, columns, predicate)
                   for name, table, unique, columns, predicate in await cur.fetchall()}
        for name, (table, keys, predicate) in _MANAGED_INDEXES.items():
            if indexes.get(name) != (table, name == "mcp_job_active_uk", keys.split(","), predicate):
                raise _schema_conflict(f"005 索引 {name}")
        await cur.execute("SELECT to_regprocedure('kora_mcp.purge_mcp_jobs()') IS NOT NULL")
        if not (await cur.fetchone())[0]:
            raise _schema_conflict("005 清理函数")


def _runtime_grants(workers_enabled):
    """Reuse the provisioning lists and omit worker-only operations on API instances."""
    for table, fields in _COLUMNS.items():
        if table == "tool_source":
            fields = (*fields, "server_id")
        yield table, None, "SELECT"
        for field in fields:
            yield table, field, "INSERT"
        for field in fields[1:]:
            yield table, field, "UPDATE"
    for table, (insert, update) in _MANAGED.items():
        if table in _DELETABLE:
            yield table, None, "DELETE"
        if not workers_enabled:
            if table == "mcp_scan_stage":
                # Cancelling a task deletes its staged rows by job ID.
                yield table, "job_id", "SELECT"
                continue
            if table == "mcp_job":
                update = "status lease_id lease_until finished_at duration_ms"
            if table == "mcp_item":
                insert = "server_id remote_name tool_id status"
        yield table, None, "SELECT"
        for field in insert.split():
            yield table, field, "INSERT"
        for field in update.split():
            yield table, field, "UPDATE"


async def verify_runtime(conn, *, workers_enabled):
    """Test the effective role in one read-only privilege query, without attempting writes."""
    await verify_registry(conn)
    tables, fields, actions = zip(*_runtime_grants(workers_enabled))
    result = await conn.execute("""
        SELECT 1 WHERE NOT EXISTS (
            SELECT FROM unnest(%s::text[], %s::text[], %s::text[]) AS grants(tbl, field, action)
            WHERE (CASE WHEN field IS NULL THEN has_table_privilege('kora_mcp.' || tbl, action)
                        ELSE has_column_privilege('kora_mcp.' || tbl, field, action) END) IS NOT TRUE
        ) AND has_function_privilege('kora_mcp.withdraw_tool(uuid,uuid)', 'EXECUTE')
          AND (NOT %s OR has_function_privilege('kora_mcp.purge_mcp_jobs()', 'EXECUTE'))
    """, (list(tables), list(fields), list(actions), workers_enabled))
    if await result.fetchone() is None:
        raise GatewayError(503, "REGISTRY_UNAVAILABLE", "注册库运行账户缺少必要权限。")


async def _grant_managed(conn):
    await conn.execute("GRANT EXECUTE ON FUNCTION kora_mcp.withdraw_tool(uuid,uuid) TO kora_mcp_runtime")
    await conn.execute("GRANT INSERT(server_id), UPDATE(server_id) ON kora_mcp.tool_source TO kora_mcp_runtime")
    await conn.execute("GRANT EXECUTE ON FUNCTION kora_mcp.purge_mcp_jobs() TO kora_mcp_runtime")
    for t, (insert, update) in _MANAGED.items():
        grants = ["SELECT", f"INSERT ({', '.join(insert.split())})"]
        if update:
            grants.append(f"UPDATE ({', '.join(update.split())})")
        if t in _DELETABLE:
            grants.append("DELETE")
        await conn.execute(f"REVOKE ALL ON kora_mcp.{t} FROM kora_mcp_runtime")
        await conn.execute(f"GRANT {', '.join(grants)} ON kora_mcp.{t} TO kora_mcp_runtime")
        forbidden = "TRUNCATE,TRIGGER" if "DELETE" in grants else "TRUNCATE,TRIGGER,DELETE"
        result = await conn.execute("""
            SELECT has_table_privilege(%s,%s,%s) OR EXISTS (
                SELECT FROM pg_attribute WHERE attrelid=%s::regclass AND attname IN ('id','write_token')
                    AND has_column_privilege(%s,attrelid,attname,'INSERT,UPDATE')
            )
        """, (ROLE, "kora_mcp." + t, forbidden, "kora_mcp." + t, ROLE))
        if (await result.fetchone())[0]:
            raise GatewayError(409, "ROLE_CONFLICT", "服务器表的运行账户权限过大。")
