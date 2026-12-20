-- 1.5.0 · MCP servers and discovery
BEGIN;
SET LOCAL search_path TO kora_mcp, pg_catalog;

CREATE TABLE mcp_server (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE
        CHECK (name = btrim(name) AND char_length(name) BETWEEN 1 AND 128),
    endpoint text NOT NULL UNIQUE
        CHECK (octet_length(endpoint) BETWEEN 9 AND 2048
               AND endpoint ~ '^https://[^[:space:]?#@]+$'),
    auth_type text NOT NULL CHECK (auth_type IN ('bearer','api_key')),
    prefix text NOT NULL DEFAULT '' CHECK (prefix ~ '^[A-Za-z0-9_-]{0,63}$'),
    timeout_ms integer NOT NULL DEFAULT 30000 CHECK (timeout_ms BETWEEN 1000 AND 300000),
    enabled boolean NOT NULL DEFAULT false,
    auto_discover boolean NOT NULL DEFAULT false,
    interval_seconds integer NOT NULL DEFAULT 600 CHECK (interval_seconds BETWEEN 60 AND 86400),
    write_token uuid NOT NULL DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER mcp_server_update BEFORE UPDATE ON mcp_server
    FOR EACH ROW EXECUTE FUNCTION rotate_write_token();

-- 原有环境引用继续可读。托管连接仅保留 server_id，不创建占位环境变量。
ALTER TABLE tool_source
    ALTER COLUMN endpoint_ref DROP NOT NULL,
    ADD COLUMN server_id uuid UNIQUE REFERENCES mcp_server(id),
    ADD CONSTRAINT tool_source_connection_check CHECK (
        (server_id IS NULL AND endpoint_ref IS NOT NULL)
        OR (server_id IS NOT NULL AND kind = 'mcp'
            AND endpoint_ref IS NULL AND secret_ref IS NULL
            AND options = '{"binding_mode":"shared"}'::jsonb)
    );

CREATE TABLE mcp_server_secret (
    server_id uuid PRIMARY KEY REFERENCES mcp_server(id),
    key_id text NOT NULL CHECK (char_length(key_id) BETWEEN 1 AND 128),
    nonce bytea NOT NULL CHECK (octet_length(nonce) = 12),
    ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) BETWEEN 17 AND 4112),
    rotated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (key_id, nonce)
);
COMMENT ON COLUMN mcp_server_secret.ciphertext IS
    '只保存认证加密后的密文及认证标签。密钥在数据库外管理。';

CREATE TABLE mcp_server_state (
    server_id uuid PRIMARY KEY REFERENCES mcp_server(id),
    health text NOT NULL DEFAULT 'unknown'
        CHECK (health IN ('unknown','healthy','auth_failed','forbidden',
                          'unreachable','protocol_error')),
    verified boolean NOT NULL DEFAULT false,
    auth_blocked boolean NOT NULL DEFAULT false,
    catalog_ready boolean NOT NULL DEFAULT false,
    last_checked_at timestamptz,
    last_discovered_at timestamptz,
    last_error_code text CHECK (last_error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
    next_probe_at timestamptz,
    next_discovery_at timestamptz,
    CHECK (NOT verified OR (health = 'healthy' AND last_checked_at IS NOT NULL)),
    CHECK (NOT catalog_ready OR last_discovered_at IS NOT NULL)
);
CREATE INDEX mcp_probe_due_idx ON mcp_server_state(next_probe_at, server_id)
    WHERE next_probe_at IS NOT NULL;
CREATE INDEX mcp_discovery_due_idx ON mcp_server_state(next_discovery_at, server_id)
    WHERE next_discovery_at IS NOT NULL;

CREATE TABLE mcp_job (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    server_id uuid NOT NULL REFERENCES mcp_server(id),
    server_token uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('probe','discover')),
    trigger_kind text NOT NULL
        CHECK (trigger_kind IN ('manual','timer','enable','recovery')),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','succeeded','failed','cancelled')),
    lease_id uuid,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    duration_ms bigint CHECK (duration_ms >= 0),
    page_count integer NOT NULL DEFAULT 0 CHECK (page_count BETWEEN 0 AND 200),
    tool_count integer NOT NULL DEFAULT 0 CHECK (tool_count BETWEEN 0 AND 10000),
    bytes_read bigint NOT NULL DEFAULT 0 CHECK (bytes_read >= 0),
    new_count integer NOT NULL DEFAULT 0 CHECK (new_count >= 0),
    changed_count integer NOT NULL DEFAULT 0 CHECK (changed_count >= 0),
    missing_count integer NOT NULL DEFAULT 0 CHECK (missing_count >= 0),
    review_count integer NOT NULL DEFAULT 0 CHECK (review_count >= 0),
    error_code text CHECK (error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
    CHECK (trigger_kind <> 'enable' OR kind = 'discover'),
    CHECK ((status = 'running') = (lease_id IS NOT NULL)),
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK ((status IN ('succeeded','failed','cancelled')) = (finished_at IS NOT NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK (status <> 'queued' OR started_at IS NULL),
    CHECK (status NOT IN ('running','succeeded','failed') OR started_at IS NOT NULL),
    CHECK (started_at IS NULL OR started_at >= created_at),
    CHECK (finished_at IS NULL OR finished_at >= coalesce(started_at, created_at))
);
CREATE UNIQUE INDEX mcp_job_active_uk ON mcp_job(server_id)
    WHERE status IN ('queued','running');
CREATE INDEX mcp_job_queue_idx ON mcp_job(created_at, id) WHERE status = 'queued';
CREATE INDEX mcp_job_expiry_idx ON mcp_job(lease_until, id) WHERE status = 'running';
CREATE INDEX mcp_job_server_idx ON mcp_job(server_id, created_at DESC, id DESC);
CREATE INDEX mcp_job_recent_idx ON mcp_job(created_at DESC, id DESC);
CREATE INDEX mcp_job_cleanup_idx ON mcp_job(finished_at, id) WHERE finished_at IS NOT NULL;

CREATE TABLE mcp_scan_stage (
    job_id uuid NOT NULL REFERENCES mcp_job(id) ON DELETE CASCADE,
    remote_name text NOT NULL CHECK (remote_name ~ '^[^[:space:]]{1,128}$'),
    definition jsonb NOT NULL CHECK (jsonb_typeof(definition) = 'object'),
    PRIMARY KEY (job_id, remote_name)
);

CREATE TABLE mcp_item (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    server_id uuid NOT NULL REFERENCES mcp_server(id),
    remote_name text NOT NULL CHECK (remote_name ~ '^[^[:space:]]{1,128}$'),
    tool_id uuid UNIQUE REFERENCES tool(id),
    status text NOT NULL CHECK (status IN ('new','current','changed','missing','review')),
    definition jsonb,
    write_token uuid NOT NULL DEFAULT gen_random_uuid(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (server_id, remote_name),
    CHECK ((status = 'new') = (tool_id IS NULL)),
    CHECK (status <> 'missing' OR definition IS NULL),
    CHECK (status IN ('missing','review') OR definition IS NOT NULL),
    CHECK (definition IS NULL OR (
        jsonb_typeof(definition) = 'object'
        AND definition ?& ARRAY['description','input_schema','output_schema','read_only_hint']
        AND jsonb_typeof(definition->'description') = 'string'
        AND jsonb_typeof(definition->'input_schema') = 'object'
        AND jsonb_typeof(definition->'output_schema') IN ('object','null')
        AND jsonb_typeof(definition->'read_only_hint') IN ('boolean','null')
    ))
);
CREATE INDEX mcp_item_status_idx ON mcp_item(server_id, status, remote_name, id);
CREATE INDEX mcp_item_global_status_idx ON mcp_item(status, server_id, remote_name, id);
CREATE TRIGGER mcp_item_update BEFORE UPDATE ON mcp_item
    FOR EACH ROW EXECUTE FUNCTION rotate_write_token();

-- 已托管来源不得改绑或降级为环境变量来源。旧来源接管仅允许从 MCP 类型进入。
CREATE FUNCTION kora_mcp.guard_managed_source() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, kora_mcp AS $$
BEGIN
    IF (OLD.server_id IS NOT NULL AND NEW.server_id IS DISTINCT FROM OLD.server_id)
       OR (NEW.server_id IS NOT NULL AND OLD.kind <> 'mcp') THEN
        RAISE EXCEPTION 'MCP 来源关联不可替换' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER managed_source_guard BEFORE UPDATE ON tool_source
    FOR EACH ROW EXECUTE FUNCTION guard_managed_source();

-- 以已发布的 UUID 核验来源与远程操作，阻止跨服务器关联。
CREATE FUNCTION kora_mcp.guard_mcp_item() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, kora_mcp AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.tool_id IS NOT NULL THEN
            RAISE EXCEPTION '已绑定发现项不可删除' USING ERRCODE = '23514';
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF NEW.id <> OLD.id OR NEW.server_id <> OLD.server_id
           OR NEW.remote_name <> OLD.remote_name
           OR (OLD.tool_id IS NOT NULL AND NEW.tool_id IS DISTINCT FROM OLD.tool_id) THEN
            RAISE EXCEPTION '发现项身份不可更改' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.tool_id IS NOT NULL THEN
        PERFORM 1 FROM kora_mcp.tool t
            JOIN kora_mcp.tool_source s ON (s.source_key, s.kind) = (t.source_key, t.kind)
            WHERE t.id = NEW.tool_id AND t.kind = 'mcp' AND s.server_id = NEW.server_id
              AND t.target->>'remote_name' = NEW.remote_name
            FOR SHARE OF t;
        IF NOT FOUND THEN
            RAISE EXCEPTION '工具、服务器或远程名称不一致' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER mcp_item_guard BEFORE INSERT OR UPDATE OR DELETE ON mcp_item
    FOR EACH ROW EXECUTE FUNCTION guard_mcp_item();

-- 防止从另一侧直接修改托管工具的路由，兼容旧来源首次接管。
CREATE FUNCTION kora_mcp.guard_mcp_route() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, kora_mcp AS $$
BEGIN
    IF (NEW.kind, NEW.source_key, NEW.target) IS DISTINCT FROM
       (OLD.kind, OLD.source_key, OLD.target)
       AND EXISTS (
           SELECT 1 FROM kora_mcp.tool_source s
           WHERE s.server_id IS NOT NULL AND s.source_key IN (OLD.source_key, NEW.source_key)
       ) THEN
        RAISE EXCEPTION '已托管路由只能经审批登记' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER mcp_route_guard BEFORE UPDATE OF kind, source_key, target ON tool
    FOR EACH ROW EXECUTE FUNCTION guard_mcp_route();

CREATE FUNCTION kora_mcp.purge_mcp_jobs() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, kora_mcp, pg_temp AS $$
    WITH expired AS (
        DELETE FROM kora_mcp.mcp_job WHERE id IN (
            SELECT id FROM kora_mcp.mcp_job WHERE finished_at < now() - interval '30 days'
            ORDER BY finished_at, id LIMIT 500 FOR UPDATE SKIP LOCKED
        ) RETURNING id
    ) SELECT count(*) FROM expired
$$;
REVOKE ALL ON FUNCTION kora_mcp.purge_mcp_jobs() FROM PUBLIC;
COMMIT;
