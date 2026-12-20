-- kora-mcp · 第四阶段独立认证鉴权、调用记录和审计。先执行 001_gateway.sql。
BEGIN;
SET LOCAL search_path TO kora_mcp, pg_catalog;

CREATE TABLE client (
    client_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE CHECK (btrim(name) <> ''),
    enabled boolean NOT NULL DEFAULT true,
    grants_revision bigint NOT NULL DEFAULT 1 CHECK (grants_revision > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE principal (
    principal_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id uuid REFERENCES client,
    name text NOT NULL CHECK (btrim(name) <> ''),
    role text NOT NULL CHECK (role IN ('platform_admin','client_admin','caller')),
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((role = 'platform_admin') = (client_id IS NULL)),
    UNIQUE NULLS NOT DISTINCT (client_id, name)
);

CREATE TABLE credential (
    credential_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id uuid NOT NULL REFERENCES principal,
    token_digest bytea NOT NULL UNIQUE CHECK (octet_length(token_digest) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    revoked_at timestamptz,
    CHECK (expires_at IS NULL OR expires_at > created_at),
    CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);
CREATE INDEX credential_live_idx ON credential (principal_id, expires_at)
    WHERE revoked_at IS NULL;

-- 工具授权按公开名匹配，组授权按组名匹配。写入时校验目标，允许内置 server_status。
CREATE TABLE client_grant (
    client_id uuid NOT NULL REFERENCES client,
    resource_kind text NOT NULL CHECK (resource_kind IN ('tool','group')),
    resource_name text NOT NULL CHECK (resource_name ~ '^[A-Za-z0-9_-]{1,64}$'),
    granted_by uuid NOT NULL REFERENCES principal,
    granted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, resource_kind, resource_name)
);
CREATE INDEX client_grant_target_idx ON client_grant (resource_kind, resource_name);

-- 绑定只保存部署方登记的引用。更新必须带旧 revision，首次创建禁止覆盖。
CREATE TABLE client_binding (
    client_id uuid NOT NULL REFERENCES client,
    source_key text NOT NULL REFERENCES tool_source (source_key),
    endpoint_ref text NOT NULL CHECK (endpoint_ref ~ '^env:[A-Z_][A-Z0-9_]*$'),
    secret_ref text CHECK (secret_ref ~ '^env:[A-Z_][A-Z0-9_]*$'),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    enabled boolean NOT NULL DEFAULT true,
    updated_by uuid NOT NULL REFERENCES principal,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, source_key)
);
CREATE INDEX client_binding_source_idx ON client_binding (source_key);

-- 一次调用一个终态。client_id 是受影响的客户端，principal_id 是实际操作者。
-- 能识别为 tools/call 的外层错误计入 rejected，名称无效时置空，不保存原始输入。
-- 未知工具和未认证请求也可留痕，不能要求它们存在于 tool。
CREATE TABLE call_event (
    request_id uuid PRIMARY KEY,
    client_id uuid REFERENCES client,
    principal_id uuid REFERENCES principal,
    name text CHECK (name ~ '^[A-Za-z0-9_-]{1,64}$'),
    source_key text,
    channel text NOT NULL CHECK (channel IN ('business','debug','diagnostic')),
    outcome text NOT NULL CHECK (outcome IN ('success','error','timeout','rejected')),
    error_code text,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    duration_ms bigint NOT NULL CHECK (duration_ms >= 0),
    CHECK (name IS NOT NULL OR outcome = 'rejected'),
    CHECK (finished_at >= started_at),
    CHECK ((outcome = 'success') = (error_code IS NULL)),
    CHECK (channel = 'diagnostic' OR outcome = 'rejected' OR (client_id IS NOT NULL AND principal_id IS NOT NULL))
);
CREATE INDEX call_client_time_idx ON call_event (client_id, started_at DESC, request_id DESC);
CREATE INDEX call_tool_time_idx ON call_event (name, started_at DESC) WHERE channel = 'business';
CREATE INDEX call_time_idx ON call_event (started_at DESC, request_id DESC);

CREATE TABLE audit_event (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id uuid NOT NULL,
    client_id uuid REFERENCES client,
    principal_id uuid REFERENCES principal,
    action text NOT NULL,
    resource text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('allow','deny')),
    reason_code text NOT NULL,
    change_summary jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(change_summary) = 'object'),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX audit_request_idx ON audit_event (request_id);
CREATE INDEX audit_client_time_idx ON audit_event (client_id, occurred_at DESC, audit_id DESC);
CREATE INDEX audit_time_idx ON audit_event (occurred_at DESC, audit_id DESC);

-- 仅作业务统计输入。按可见 client_id 过滤后再按需聚合，禁止平均各桶成功率。
CREATE VIEW business_call AS
    SELECT request_id, client_id, name, source_key, started_at, duration_ms,
           outcome, (outcome <> 'rejected') AS executed
    FROM call_event WHERE channel = 'business';

COMMENT ON COLUMN call_event.name IS '调用时请求的公开名。拒绝请求中缺失或无效的名称记为 NULL。';
COMMENT ON COLUMN credential.token_digest IS '高熵凭证的服务端 HMAC-SHA256 摘要，密钥保存在库外。';
COMMENT ON COLUMN call_event.duration_ms IS '单调时钟实测耗时，单位毫秒。';
COMMENT ON COLUMN audit_event.change_summary IS '允许记录受影响的对象及变更字段名，禁止写入密钥和请求正文。';
COMMIT;
