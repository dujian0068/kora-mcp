-- 仅在执行过 001_gateway.sql、004_tool_identity.sql 和 002_access.sql 的一次性空库中运行。
BEGIN;
SET LOCAL search_path TO kora_mcp, pg_catalog;
DO $test$
DECLARE
    customer uuid := gen_random_uuid();
    admin_id uuid := gen_random_uuid();
    caller_id uuid := gen_random_uuid();
    selected_id uuid;
    old_token uuid;
    new_token uuid;
    route record;
    summary record;
    page text[];
    requested_names text[];
    last_name text;
BEGIN
    IF EXISTS (SELECT FROM tool_group) OR EXISTS (SELECT FROM tool_source)
        OR EXISTS (SELECT FROM client) OR EXISTS (SELECT FROM principal) THEN
        RAISE EXCEPTION 'check.sql requires an empty disposable schema';
    END IF;
    INSERT INTO tool_group(group_name,enabled) VALUES ('orders',true),('private',false),('other',true);
    INSERT INTO tool_source(source_key,kind,endpoint_ref) VALUES
        ('sales','http','env:SALES_URL'), ('shipping','mcp','env:SHIPPING_URL');
    INSERT INTO tool(name,group_name,kind,source_key,description,enabled,timeout_ms,
                     side_effects,input_schema,target) VALUES
        ('query_order','orders','http','sales','Order',true,3000,false,
         '{"type":"object"}','{"method":"GET","path":"/orders/{order_id}"}'),
        ('track_order','orders','mcp','shipping','Track',true,3000,false,
         '{"type":"object"}','{"remote_name":"track"}'),
        ('order_time','orders','local',NULL,'Clock',true,3000,false,
         '{"type":"object"}','{"handler":"clock.now"}'),
        ('retired','orders','local',NULL,'Disabled',false,3000,false,
         '{"type":"object"}','{"handler":"clock.now"}'),
        ('outside','other','local',NULL,'No grant',true,3000,false,
         '{"type":"object"}','{"handler":"clock.now"}'),
        ('unselected','orders','local',NULL,'Not requested',true,3000,false,
         '{"type":"object"}','{"handler":"clock.now"}'),
        ('internal','private','local',NULL,'Clock',true,3000,false,
         '{"type":"object"}','{"handler":"clock.now"}');

    -- 同名即冲突，内置名称不可覆盖，来源类型和本地处理器必须匹配。
    BEGIN
        INSERT INTO tool(name,group_name,kind,description,timeout_ms,side_effects,input_schema,target)
            VALUES('query_order','private','local','Duplicate',1000,false,
                   '{"type":"object"}','{"handler":"clock.now"}');
        RAISE EXCEPTION 'duplicate name accepted across groups and kinds';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        UPDATE tool SET name='server_status' WHERE name='query_order';
        RAISE EXCEPTION 'reserved name accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE tool SET source_key='shipping' WHERE name='query_order';
        RAISE EXCEPTION 'cross-kind route accepted';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        UPDATE tool SET source_key='sales' WHERE name='order_time';
        RAISE EXCEPTION 'local source accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE tool SET target='{"other":"clock.now"}' WHERE name='order_time';
        RAISE EXCEPTION 'missing handler accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE tool_source SET secret_ref='literal-token' WHERE source_key='sales';
        RAISE EXCEPTION 'literal secret accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- 同名原位修改，旧令牌不能覆盖后写入的值。
    SELECT id, write_token INTO STRICT selected_id, old_token FROM tool WHERE name='query_order';
    IF (SELECT count(DISTINCT id) <> count(*) FROM tool) THEN
        RAISE EXCEPTION 'missing or duplicate tool UUID';
    END IF;
    BEGIN
        UPDATE tool SET id=gen_random_uuid() WHERE id=selected_id;
        RAISE EXCEPTION 'tool ID changed';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE tool SET side_effects=NOT side_effects WHERE id=selected_id;
        RAISE EXCEPTION 'published effect changed';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    UPDATE tool SET timeout_ms=1500 WHERE id=selected_id AND write_token=old_token
        RETURNING write_token INTO STRICT new_token;
    IF new_token=old_token THEN RAISE EXCEPTION 'token unchanged'; END IF;
    UPDATE tool SET timeout_ms=9000 WHERE id=selected_id AND write_token=old_token;
    IF FOUND THEN RAISE EXCEPTION 'stale update accepted'; END IF;
    SELECT t.name,t.timeout_ms,s.endpoint_ref INTO STRICT route
    FROM tool t JOIN tool_group g USING(group_name)
    LEFT JOIN tool_source s ON (s.source_key,s.kind)=(t.source_key,t.kind)
    WHERE t.id=selected_id AND t.name='query_order' AND t.enabled AND g.enabled AND t.group_name='orders';
    IF route.timeout_ms<>1500 OR route.endpoint_ref IS DISTINCT FROM 'env:SALES_URL'
        THEN RAISE EXCEPTION 'incorrect route'; END IF;
    SELECT write_token INTO STRICT old_token FROM tool_group WHERE group_name='orders';
    UPDATE tool_group SET enabled=false WHERE group_name='orders' AND write_token=old_token
        RETURNING write_token INTO STRICT new_token;
    IF old_token=new_token OR EXISTS (
        SELECT FROM tool t JOIN tool_group g USING(group_name)
        WHERE t.name='query_order' AND t.enabled AND g.enabled)
        THEN RAISE EXCEPTION 'disabled group visible'; END IF;
    UPDATE tool_group SET enabled=true WHERE group_name='orders' AND write_token=new_token;
    SELECT write_token INTO STRICT old_token FROM tool_source WHERE source_key='shipping';
    UPDATE tool_source SET options='{"binding_mode":"client"}'
        WHERE source_key='shipping' AND write_token=old_token RETURNING write_token INTO STRICT new_token;
    IF old_token=new_token THEN RAISE EXCEPTION 'source token unchanged'; END IF;

    -- 前三期按选名与组过滤，保留次序和未命中位置；身份表不参与本次查询。
    requested_names := ARRAY['query_order','absent','outside','order_time','retired'];
    WITH requested AS (
        SELECT name, pos
        FROM unnest(requested_names) WITH ORDINALITY AS r(name, pos)
    ), visible AS (
        SELECT t.name, t.description, t.input_schema, t.output_schema
        FROM kora_mcp.tool t
        JOIN kora_mcp.tool_group g USING (group_name)
        LEFT JOIN kora_mcp.tool_source s ON s.source_key = t.source_key
        WHERE t.name = ANY(requested_names) AND t.enabled AND g.enabled
          AND t.group_name = 'orders'
          AND coalesce(s.options->>'binding_mode','shared') = 'shared'
    )
    SELECT array_agg(r.name ORDER BY r.pos) AS names,
           array_agg(v.name IS NOT NULL ORDER BY r.pos) AS valid
    INTO summary FROM requested r LEFT JOIN visible v ON v.name=r.name;
    IF summary.names IS DISTINCT FROM requested_names
       OR summary.valid IS DISTINCT FROM ARRAY[true,false,false,true,false]
        THEN RAISE EXCEPTION 'bad selected names or group filter: %', summary; END IF;

    -- 只有管理页按工具名翻页。首屏多读的一条必须是下页首条。
    SELECT array_agg(name ORDER BY name) INTO page FROM (
        SELECT name FROM tool WHERE group_name='orders' ORDER BY name LIMIT (2+1)
    ) first_page;
    IF page IS DISTINCT FROM ARRAY['order_time','query_order','retired']::text[]
        THEN RAISE EXCEPTION 'unexpected admin first page: %', page; END IF;
    last_name := page[2];
    SELECT array_agg(name ORDER BY name) INTO page FROM (
        SELECT name FROM tool WHERE group_name='orders' AND name>last_name
        ORDER BY name LIMIT (2+1)
    ) next_page;
    IF page IS DISTINCT FROM ARRAY['retired','track_order','unselected']::text[]
        THEN RAISE EXCEPTION 'bad keyset cursor: %', page; END IF;

    -- 已启用第四期模块。用户有组权限，但尚未绑定 shipping，private 组已停用。
    INSERT INTO client(client_id,name) VALUES(customer,'demo');
    INSERT INTO principal(principal_id,name,role) VALUES(admin_id,'operator','platform_admin');
    INSERT INTO principal(principal_id,name,role,client_id) VALUES(caller_id,'test','caller',customer);
    INSERT INTO credential(principal_id,token_digest) VALUES(caller_id,decode(repeat('ab',32),'hex'));
    INSERT INTO client_grant(client_id,resource_kind,resource_name,granted_by)
        VALUES(customer,'group','orders',admin_id),(customer,'tool','internal',admin_id);
    -- 同时授予组和单项也只能命中一次。缺少绑定、未知、停用、无权均不能泄露描述。
    INSERT INTO client_grant(client_id,resource_kind,resource_name,granted_by)
        VALUES(customer,'tool','query_order',admin_id);
    requested_names := ARRAY['query_order','track_order','absent','outside','order_time','internal','retired'];
    WITH requested AS (
        SELECT name, pos
        FROM unnest(requested_names) WITH ORDINALITY AS r(name, pos)
    ), visible AS (
        SELECT t.name, t.description, t.input_schema, t.output_schema
        FROM kora_mcp.tool t
        JOIN kora_mcp.tool_group g USING (group_name)
        LEFT JOIN kora_mcp.tool_source s ON s.source_key = t.source_key
        WHERE t.name = ANY(requested_names) AND t.enabled AND g.enabled
          AND EXISTS (
              SELECT FROM kora_mcp.client_grant p
              WHERE p.client_id = customer
                AND ((p.resource_kind = 'tool' AND p.resource_name = t.name)
                  OR (p.resource_kind = 'group' AND p.resource_name = t.group_name))
          )
          AND (coalesce(s.options->>'binding_mode','shared') = 'shared'
               OR EXISTS (
                   SELECT FROM kora_mcp.client_binding b
                   WHERE b.client_id = customer AND b.source_key = t.source_key AND b.enabled
               ))
    )
    SELECT array_agg(r.name ORDER BY r.pos) AS names,
           array_agg(v.name IS NOT NULL ORDER BY r.pos) AS valid,
           array_agg(CASE WHEN v.name IS NULL THEN 'TOOL_UNAVAILABLE' END ORDER BY r.pos) AS codes,
           array_agg(r.name ORDER BY r.pos) FILTER (WHERE v.name IS NOT NULL) AS listed,
           count(*) FILTER (WHERE v.name IS NULL AND
               (v.description IS NOT NULL OR v.input_schema IS NOT NULL OR v.output_schema IS NOT NULL)) AS leaked
    INTO summary FROM requested r LEFT JOIN visible v ON v.name=r.name;
    IF summary.names IS DISTINCT FROM requested_names
       OR summary.valid IS DISTINCT FROM ARRAY[true,false,false,false,true,false,false]
       OR summary.codes IS DISTINCT FROM ARRAY[NULL,'TOOL_UNAVAILABLE','TOOL_UNAVAILABLE',
               'TOOL_UNAVAILABLE',NULL,'TOOL_UNAVAILABLE','TOOL_UNAVAILABLE']::text[]
       OR summary.listed IS DISTINCT FROM ARRAY['query_order','order_time']::text[]
       OR summary.leaked<>0 OR EXISTS (SELECT FROM call_event)
        THEN RAISE EXCEPTION 'bad authorized batch response: %', summary; END IF;
    INSERT INTO client_binding(client_id,source_key,endpoint_ref,updated_by)
        VALUES(customer,'shipping','env:DEMO_SHIPPING_URL',admin_id);
    UPDATE client_binding SET enabled=false,revision=revision+1
        WHERE client_id=customer AND source_key='shipping' AND revision=1;
    UPDATE client_binding SET enabled=true WHERE client_id=customer AND source_key='shipping' AND revision=1;
    IF FOUND THEN RAISE EXCEPTION 'stale binding accepted'; END IF;

    INSERT INTO audit_event(request_id,client_id,principal_id,action,resource,decision,reason_code)
        VALUES(gen_random_uuid(),customer,caller_id,'tool.call','query_order','allow','GRANTED');
    -- 9 为工具层参数错误，11 为外层缺少名称，12 为授权拒绝，13、14 不计入业务统计。
    INSERT INTO call_event(request_id,client_id,principal_id,name,channel,
                            outcome,error_code,started_at,finished_at,duration_ms)
    SELECT gen_random_uuid(),customer,caller_id,
        CASE WHEN i=14 THEN 'server_status' WHEN i<>11 THEN 'query_order' END,
        CASE WHEN i=13 THEN 'debug' WHEN i=14 THEN 'diagnostic' ELSE 'business' END,
        CASE WHEN i=9 THEN 'error' WHEN i=10 THEN 'timeout' WHEN i IN (11,12) THEN 'rejected' ELSE 'success' END,
        CASE i WHEN 9 THEN 'INVALID_ARGUMENT' WHEN 10 THEN 'TIMEOUT' WHEN 11 THEN 'INVALID_PARAMS'
            WHEN 12 THEN 'DENIED' END,now(),now()+interval '1 ms',1
    FROM generate_series(1,14) AS s(i);
    BEGIN
        UPDATE call_event SET name=NULL WHERE outcome='error';
        RAISE EXCEPTION 'executed tool without a name accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    SELECT count(*) AS total,count(*) FILTER (WHERE executed) AS executed_count,
        count(*) FILTER (WHERE outcome='success')::numeric /
            nullif(count(*) FILTER (WHERE executed),0) AS rate,
        count(*) FILTER (WHERE NOT executed) AS denied
    INTO summary FROM business_call WHERE client_id=customer;
    IF summary.total<>12 OR summary.executed_count<>10 OR summary.rate<>0.8 OR summary.denied<>2
        THEN RAISE EXCEPTION 'A24 mismatch: %', summary; END IF;
    BEGIN
        INSERT INTO call_event SELECT * FROM call_event LIMIT 1;
        RAISE EXCEPTION 'duplicate terminal event accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
END
$test$;
ROLLBACK;
