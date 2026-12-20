-- Keep pre-upgrade deadlines explicit. Never infer inheritance by comparing two durations.
BEGIN;
SET LOCAL search_path TO pg_catalog, kora_mcp, pg_temp;

ALTER TABLE kora_mcp.tool
    ADD COLUMN inherit_timeout boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT tool_inherit_mcp_timeout CHECK (NOT inherit_timeout OR kind = 'mcp');

COMMENT ON COLUMN kora_mcp.tool.inherit_timeout IS
    '托管 MCP 工具跟随服务器超时。调整服务器超时时在同一事务中同步这些工具的 timeout_ms。';
COMMIT;
