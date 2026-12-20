-- 旧版设计包的隔离验证脚本。部署请使用 init-db 加载 004_tool_identity.sql，切勿重复执行两份脚本。
-- 保留名称主键及现有引用。由迁移账户执行一次，网关启动时不执行。
BEGIN;
ALTER TABLE kora_mcp.tool
    ADD COLUMN id uuid NOT NULL DEFAULT gen_random_uuid(),
    ADD CONSTRAINT tool_id_unique UNIQUE (id);

-- 每行是已发布工具。旧行在加列时逐行生成 ID，并沿用已登记的读写属性。
CREATE FUNCTION kora_mcp.keep_tool_identity() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION '工具 ID 不可修改' USING ERRCODE = '23514';
    END IF;
    IF NEW.side_effects IS DISTINCT FROM OLD.side_effects THEN
        RAISE EXCEPTION '已发布工具不能改变读写属性' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER tool_keep_identity BEFORE UPDATE OF id, side_effects ON kora_mcp.tool
    FOR EACH ROW EXECUTE FUNCTION kora_mcp.keep_tool_identity();

COMMENT ON COLUMN kora_mcp.tool.id IS '网关分配的固定 UUID，供服务间关联和批量查询。删除重建分配新 ID。';
COMMIT;
