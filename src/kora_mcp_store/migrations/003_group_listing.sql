-- Existing registries only. Retain the partial index for enabled-only lookups.
CREATE INDEX IF NOT EXISTS tool_group_name_idx ON kora_mcp.tool (group_name, name);
