-- kora-mcp · 第一期业务工具登记。每个网关独占一个 schema，空库执行一次。
BEGIN;
CREATE SCHEMA kora_mcp;
SET LOCAL search_path TO kora_mcp, pg_catalog;

CREATE TABLE tool_group (
    group_name text PRIMARY KEY CHECK (group_name ~ '^[A-Za-z0-9_-]{1,64}$'),
    enabled boolean NOT NULL DEFAULT false,
    write_token uuid NOT NULL DEFAULT gen_random_uuid()
);

CREATE TABLE tool_source (
    source_key text PRIMARY KEY CHECK (source_key ~ '^[A-Za-z0-9_-]{1,64}$'),
    kind text NOT NULL CHECK (kind IN ('http','database','mcp')),
    endpoint_ref text NOT NULL CHECK (endpoint_ref ~ '^env:[A-Z_][A-Z0-9_]*$'),
    secret_ref text CHECK (secret_ref ~ '^env:[A-Z_][A-Z0-9_]*$'),
    options jsonb NOT NULL DEFAULT '{}' CHECK (
        jsonb_typeof(options) = 'object' AND
        (NOT (options ? 'binding_mode') OR
            (jsonb_typeof(options->'binding_mode') = 'string'
             AND options->>'binding_mode' IN ('shared','client')))
    ),
    write_token uuid NOT NULL DEFAULT gen_random_uuid(),
    UNIQUE (source_key, kind)
);

CREATE TABLE tool (
    name text PRIMARY KEY CHECK (name ~ '^[A-Za-z0-9_-]{1,64}$' AND name <> 'server_status'),
    group_name text NOT NULL REFERENCES tool_group (group_name),
    kind text NOT NULL CHECK (kind IN ('local','http','mcp','database')),
    source_key text,
    description text NOT NULL CHECK (btrim(description) <> ''),
    enabled boolean NOT NULL DEFAULT false,
    timeout_ms integer NOT NULL CHECK (timeout_ms > 0),
    side_effects boolean NOT NULL,
    input_schema jsonb NOT NULL CHECK (jsonb_typeof(input_schema) = 'object'
        AND input_schema @> '{"type":"object"}'),
    output_schema jsonb CHECK (jsonb_typeof(output_schema) = 'object'),
    target jsonb NOT NULL CHECK (jsonb_typeof(target) = 'object' AND target <> '{}'),
    write_token uuid NOT NULL DEFAULT gen_random_uuid(),
    FOREIGN KEY (source_key, kind) REFERENCES tool_source (source_key, kind),
    CHECK ((kind = 'local') = (source_key IS NULL)),
    CHECK (kind <> 'local' OR (
        jsonb_typeof(target->'handler') = 'string'
        AND nullif(btrim(target->>'handler'), '') IS NOT NULL
    ))
);
CREATE INDEX tool_group_enabled_idx ON tool (group_name, name) WHERE enabled;
-- Management pages include disabled tools.
CREATE INDEX tool_group_name_idx ON tool (group_name, name);
CREATE INDEX tool_source_idx ON tool (source_key) WHERE source_key IS NOT NULL;

-- 更新语句必须带旧 write_token 条件。触发器只负责成功更新时生成新令牌。
CREATE FUNCTION rotate_write_token() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.write_token := gen_random_uuid();
    RETURN NEW;
END;
$$;
CREATE TRIGGER tool_group_update BEFORE UPDATE ON tool_group
    FOR EACH ROW EXECUTE FUNCTION rotate_write_token();
CREATE TRIGGER tool_source_update BEFORE UPDATE ON tool_source
    FOR EACH ROW EXECUTE FUNCTION rotate_write_token();
CREATE TRIGGER tool_update BEFORE UPDATE ON tool
    FOR EACH ROW EXECUTE FUNCTION rotate_write_token();

COMMENT ON TABLE tool IS '按公开名唯一登记本地或远程工具，组和工具均启用才可调用。';
COMMENT ON COLUMN tool.target IS '本地处理器标识或受控的远程映射。禁止写入可执行代码、任意地址或凭据。';
COMMENT ON COLUMN tool.write_token IS '仅用于条件写入的随机值，无排序、路由或授权语义。';
COMMENT ON TABLE tool_source IS '受控来源引用。停用受影响的工具或组可使该来源退出服务。';
COMMIT;
