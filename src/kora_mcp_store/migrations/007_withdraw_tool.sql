-- Withdraw a published tool, without granting DELETE on tool to the runtime role.
BEGIN;
SET LOCAL search_path TO pg_catalog, kora_mcp, pg_temp;

-- Keep the FK immediate for ordinary writes. Only withdraw_tool needs the
-- parent gone briefly, so the guard can distinguish withdrawal from rebinding.
DO $$
DECLARE binding_fk name;
BEGIN
    SELECT conname INTO STRICT binding_fk FROM pg_constraint
    WHERE conrelid='kora_mcp.mcp_item'::regclass AND contype='f'
      AND confrelid='kora_mcp.tool'::regclass;
    EXECUTE format('ALTER TABLE kora_mcp.mcp_item ALTER CONSTRAINT %I DEFERRABLE INITIALLY IMMEDIATE', binding_fk);
END;
$$;

CREATE OR REPLACE FUNCTION kora_mcp.guard_mcp_item() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, kora_mcp, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.tool_id IS NOT NULL AND EXISTS (SELECT FROM kora_mcp.tool WHERE id = OLD.tool_id) THEN
            RAISE EXCEPTION '已绑定发现项不可删除' USING ERRCODE = '23514';
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF NEW.id <> OLD.id OR NEW.server_id <> OLD.server_id OR NEW.remote_name <> OLD.remote_name
           OR (OLD.tool_id IS NOT NULL AND NEW.tool_id IS DISTINCT FROM OLD.tool_id
               AND (NEW.tool_id IS NOT NULL OR EXISTS (SELECT FROM kora_mcp.tool WHERE id = OLD.tool_id))) THEN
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

CREATE FUNCTION kora_mcp.withdraw_tool(tool_key uuid, expected_tag uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE binding_fk name;
BEGIN
    PERFORM 1 FROM kora_mcp.tool WHERE id = tool_key AND write_token = expected_tag FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    SELECT conname INTO STRICT binding_fk FROM pg_constraint
    WHERE conrelid='kora_mcp.mcp_item'::regclass AND contype='f'
      AND confrelid='kora_mcp.tool'::regclass;
    EXECUTE format('SET CONSTRAINTS kora_mcp.%I DEFERRED', binding_fk);
    DELETE FROM kora_mcp.tool WHERE id = tool_key AND write_token = expected_tag;
    -- A missing operation has no description to offer for republication.
    DELETE FROM kora_mcp.mcp_item WHERE tool_id = tool_key AND definition IS NULL;
    UPDATE kora_mcp.mcp_item SET tool_id = NULL, status = 'new',
        definition = definition - 'confirmed_hint', updated_at = now()
        WHERE tool_id = tool_key;
    EXECUTE format('SET CONSTRAINTS kora_mcp.%I IMMEDIATE', binding_fk);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION kora_mcp.withdraw_tool(uuid,uuid) FROM PUBLIC;
COMMIT;
