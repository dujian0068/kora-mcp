# 网关数据库与 DDL 设计

> 以 PostgreSQL 16 为例。当前部署通过 `kora-mcp init-db` 执行[随包迁移](../../src/kora_mcp_store/migrations)。第四期权限表和统计视图仅用于设计验证。

[架构总览](../DESIGN.md) · [MCP 接口](MCP.md) · [管理接口](ADMIN.md) · [业务工具表](../../src/kora_mcp_store/migrations/001_gateway.sql) · [规划中的鉴权与审计表](../../deploy/sql/002_access.sql) · [约束测试](../../deploy/sql/check.sql)

**每个工具只保留一条当前定义。** 本地工具与远程工具共用 PostgreSQL 的 `tool` 表。客户端预检按选定 UUID 批查，每次调用按单个公开名查当前路由并核对只读属性。只有管理页提供业务工具集合的分页遍历。网关不在进程中保存整份工具清单。未配置注册库时 `/readyz` 返回 503。

| 接入阶段 | 迁移 | 读写边界 |
| --- | --- | --- |
| 工具登记 | [001_gateway.sql](../../src/kora_mcp_store/migrations/001_gateway.sql) | 工具、分组和来源。OpenAPI 导入后保存为 HTTP 工具，业务库查询不向注册库写入业务结果 |
| 管理分页 | [003_group_listing.sql](../../src/kora_mcp_store/migrations/003_group_listing.sql) | 为旧库补全包含停用工具的分组索引 |
| 工具身份 | [004_tool_identity.sql](../../src/kora_mcp_store/migrations/004_tool_identity.sql) | 保留 `name` 主键，新增数据库分配的 `id UUID NOT NULL UNIQUE`。保护工具 ID 与读写属性 |
| 服务器管理 | [005_mcp_servers.sql](../../src/kora_mcp_store/migrations/005_mcp_servers.sql) | 服务器、凭据、状态、任务、暂存和候选项，按工具 UUID 关联发布结果 |
| 上游授权 | [006_upstream_auth.sql](../../src/kora_mcp_store/migrations/006_upstream_auth.sql) | 加密授权流程、令牌刷新租约、OAuth 与查询参数 Token。附加头值随主凭据加密 |
| 工具删除 | [007_withdraw_tool.sql](../../src/kora_mcp_store/migrations/007_withdraw_tool.sql) | 受限函数按 UUID 与写入令牌移除工具，处理发现项绑定。运行账户不具备直接删除工具表记录的权限 |
| 超时继承 | [008_inherit_timeout.sql](../../src/kora_mcp_store/migrations/008_inherit_timeout.sql) | 新增 `tool.inherit_timeout`。旧记录保留原时限，不根据数值相等推断继承关系 |

迁移编号 002 留给[独立权限模块的设计稿](../../deploy/sql/002_access.sql)。在日常部署中跳过该编号符合预期。

每个网关使用独立的 `kora_mcp` schema。第三期接入的 PostgreSQL 只读业务数据库与网关自身数据库隔离，分别使用受限账户。远程服务保存自身业务数据，网关仅登记如何访问它们。

### 业务库的只读账户

在**业务数据库**上由部署者为专用登录角色授予所需权限。下例假定角色 `inventory_reader`、数据库 `inventory_app` 和表均已由业务方准备。该账户不应拥有写权限或表所有权，部署方还应检查通过其他角色、PUBLIC 继承的权限。

```sql
GRANT CONNECT ON DATABASE inventory_app TO inventory_reader;
GRANT USAGE ON SCHEMA public TO inventory_reader;
GRANT SELECT (sku, warehouse, quantity) ON TABLE public.inventory TO inventory_reader;
```

[库存配置](../../examples/database.yaml)把来源 `inventory_db` 指向 `env:INVENTORY_DSN`。DSN 明确指定主机或套接字目录、用户和库名。存在注册库的 `PGPASSWORD` 或 `PGPASSFILE` 时，业务连接须显式设置自己的 password。禁止使用 service、passfile 或继承 PGSERVICE。环境有 PGPORT 或 PGHOSTADDR 时，业务连接中也应明确填写对应选项。

部署配置允许每个来源登记 1–64 个查询，每个查询明确指定 schema、单张普通表或分区表、1–64 个结果列和 0–16 个等值筛选列。筛选列必须属于结果列。标识符最长 63 个 ASCII 字符，以字母或下划线开头，后续仅允许字母、数字及下划线。系统和网关 schema、视图以及自定义类型不在支持范围。普通表排除继承子表，分区表包含其分区。

查询标识是当前配置的键。工具配置不能写 SQL，调用时只接受映射的筛选参数。查询使用参数绑定和只读事务，先核对列权限和类型，再流式读取最多 `max_rows + 1` 行。额外一行用于判断是否截断，不返回给调用者。未定义排序和续页，不保证截断时的行顺序。示例授权与注册库迁移相互独立。

**类型与精度。** 注册库表没有浮点列。网关不在注册库保存业务查询结果，也不改动业务表。金额等精确数值建议在业务库使用 `numeric` 或 `decimal`，需要原样保存的文本标识可用 `text`。对 `numeric` 的筛选传入原始十进制字符串，用参数绑定让 PostgreSQL 根据列推断类型，保留精确的数值比较。结果先转字符串，拒绝非有限数，保留 NULL。浮点列 `real` 和 `double precision` 在目录标为不可用，直接执行也会被拒绝。

注册库 JSONB 声明通过十进制编解码器读写。存量声明超出[管理端配置范围](ADMIN.md)时，业务查询只隔离该工具。管理详情返回 422，摘要列表仍提供工具和来源 ETag。停用时先核对依赖与令牌，只更新开关并检查新令牌。无法回读完整配置时返回 204，修复时可用新令牌完整保存。启用分组时复核影响清单和来源的部署条件，跨来源更新时同时核对新旧来源和启用清单。启动补录若新工具依赖的分组或来源与文件里的显式声明冲突，会回滚本次新增。

**查询变更。** [查询摘要](../../src/kora_mcp/adapters/database/approval.py)由来源键、端点变量引用、查询标识、schema、表、结果列、筛选列及来源行数与超时上限计算。写入方把 SHA-256 摘要存入 `tool.target` 的内部字段 `_query_digest`。管理配置不能自行传该字段。摘要不包含 DSN 值、密码或业务数据。更换同一变量指向的数据库或在业务库执行 DDL 时，部署者仍需单独核对目标和类型。查询目录的来源 ETag 覆盖此来源的全部查询，单个已登记工具仅在自身摘要不符或缺失时暂停提供。预检和调用均会核对，无需新表、版本号或内存工具索引。

## 1. 三张核心表

**图 7　当前工具、来源和分组的关系**

```mermaid
erDiagram
    direction TB
    tool_group ||--o{ tool : "同一分组"
    tool_source o|--o{ tool : "本地工具无来源"
    tool {
        text name PK "唯一公开名"
        uuid id UK "不可变的工具标识"
        text group_name FK "工具分组"
        text kind "执行方式"
        text source_key FK "可选来源"
        boolean enabled "单项开关"
        boolean side_effects "读写属性"
        boolean inherit_timeout "是否跟随服务器"
        jsonb target "执行目标"
    }
```

每个工具必须属于一个分组。一个来源可服务多个工具。两种标识各有用途，`name` 用于调用路由，`id` 用于管理操作、发现项关联和持久绑定。

| 表 | 主键 | 用途 |
| --- | --- | --- |
| `tool_group` | `group_name` | 定义分组与整组开关。停用组不修改成员自己的开关 |
| `tool_source` | `source_key` | 定义 `http`、`mcp` 或 `database` 来源，保存端点与密钥引用和适配器选项。同一来源可供多个工具使用 |
| `tool` | `name` | 全局唯一公开名，服务关联键为固定的 `id`。保存组名、类型、说明、启停、超时、副作用、输入输出 Schema 以及执行目标 |

公开名、组名和来源键限 1 到 64 个 ASCII 字母、数字、下划线或短横线。`server_status` 禁止写入 `tool`。工具必须引用存在的组。工具和组初始均停用，二者均启用才可使用。托管 MCP 可直接停用服务器以阻断关联工具。普通来源可停用相关工具或分组。

| 工具类型 | `source_key` | `target` 示例或含义 |
| --- | --- | --- |
| `local` | 必须为空 | `{"handler":"math.calculate"}` 引用已安装的处理器。网关只解析获准标识 |
| `http` | 指向 HTTP 来源 | 固定请求方法、相对路径与字段映射。OpenAPI 导入后也存为此类 |
| `mcp` | 指向 MCP 来源 | `{"remote_name":"lookup"}` 记录上游工具原名 |
| `database` | 指向只读业务数据源 | 经批准的查询标识与参数绑定规则 |

远程工具以 `(source_key, kind)` 复合外键确保来源类型匹配。环境绑定来源保存 `env:VARIABLE_NAME` 形式的引用，例如 `env:ORDERS_URL`。托管 MCP 来源通过 `server_id` 引用服务器，其 `endpoint_ref` 和 `secret_ref` 必须为空。写入端按类型校验目标、来源与允许范围，校验工具声明的结构。业务参数的类型、必填项与取值由工具层校验。

### 托管 MCP 的存储边界

```mermaid
erDiagram
    mcp_server ||--o| mcp_server_secret : "加密凭据"
    mcp_server ||--o| mcp_server_state : "运行状态"
    mcp_server o|--o| tool_source : "唯一托管来源"
    mcp_server ||--o{ mcp_job : "连接测试和发现"
    mcp_job ||--o{ mcp_scan_stage : "分页暂存"
    mcp_server ||--o{ mcp_item : "候选与发布状态"
    tool_source o|--o{ tool : "路由"
    tool o|--o| mcp_item : "按工具 UUID 绑定"
    mcp_item {
        uuid id PK
        uuid server_id FK
        text remote_name
        uuid tool_id FK
        text status
        jsonb definition
    }
    mcp_oauth_flow {
        uuid flow_key PK
        text key_id
        bytea nonce
        bytea ciphertext
        timestamptz expires_at
    }
```

- `mcp_item` 按 `(server_id, remote_name)` 唯一。未发布的 `new` 项没有 `tool_id`。发布后由唯一外键关联 `tool.id`，避免同一公开工具被不同发现项重复绑定。
- `mcp_scan_stage` 保存一次发现任务的分页结果。只有完整成功的任务才能合并候选。`mcp_server_state` 单独记录就绪与授权阻断，状态变化无需重写每个工具。详见[发现项状态与准入](../DESIGN.md#托管-mcp-的连接发现和发布)。
- `mcp_server_secret` 保存密钥 ID、随机数、密文与刷新租约。`mcp_oauth_flow` 用于短期授权，在新服务器创建前就可能存在，按一次性流程独立保存，默认十分钟过期。解密密钥由部署方在库外管理。
- 新发布的托管工具默认跟随服务器。服务端调整超时时，同一事务只更新跟随项。手动覆盖时保留工具自己的 `timeout_ms`。运行时直接读取有效时限。

## 2. 单条登记与修改

迁移账户设置 `MCP_DATABASE_URL` 并运行 `.venv/bin/kora-mcp init-db`。命令初始化核心表，新建和已有库均检查必要字段的类型与可空性、写令牌默认值是否存在、写令牌触发器是否启用，以及三张表的主键列和工具表的两个外键。检查按列和引用关系匹配，允许约束改名。遇到不兼容结构返回 `SCHEMA_CONFLICT`，保留已有数据。运行账户与迁移账户分离，权限见第 5 节。

管理列表按组查询需要包含停用工具，使用完整的 `tool_group_name_idx (group_name, name)`。只查启用工具的部分索引仍保留。新库在核心脚本建索引，已有注册库运行 `init-db` 时自动补建缺少的完整索引，无需执行第四期脚本。建索引期间可能短暂阻塞写入。大表可由迁移账户提前在事务块外执行下面的语句，完成后再运行 `init-db` 核对索引。

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS tool_group_name_idx ON kora_mcp.tool (group_name, name);
```

**批量写入。** [文件加载与托管发布](../DESIGN.md#publication) 共用三张表。启动时仅在指定 `MCP_CONFIG_FILE` 后对缺项插入，使用 `ON CONFLICT DO NOTHING`。本地发现只登记新项并默认停用。主动导入在单一事务内处理全部项，同名不同内容默认回滚，明确允许更新时才替换。预览执行校验后回滚。覆盖提交时，先锁定相关来源、组和工具，在同一事务中复核文件摘要、导入模式、标准化声明及其依赖和受影响工具的写入令牌。跨组或更换来源时，先读取当前工具的原组、原来源及写令牌，把新旧依赖一起纳入复核。锁定工具行后再次比较写令牌，预览过期整批回滚，返回 412。预览只返回签名摘要，不另建快照表。

**固定 ID 升级**　`init-db` 在完成基础结构校验后为没有 `tool.id` 的库应用 004。首次回填逐行分配 UUID，保留启停状态和原 `write_token`。已有 ID 的库只检查字段类型、默认值、唯一索引和触发器，不重新分配。普通更新、移动和覆盖导入保留 UUID。名称被删除再登记时使用新 UUID。

**单项写入。** 部署者通过 `/admin/v1` 维护当前记录。

1. 校验工具名、组、来源、处理器和映射。需要访问外部服务的发现或导入在写事务外完成。导入结果经确认后逐条登记，禁止自动覆盖同名工具。
2. 网关管理员通过 `POST /admin/v1/tools` 新增工具，由数据库分配稳定 UUID。同名冲突时拒绝创建。修改时同时检查 `id` 和当前 `write_token`。分组和来源新增时仍使用 `If-None-Match: *`。
3. HTTP、MCP 和数据库工具同时要求 `If-Source-Match`。事务中锁定所引用的来源并核对 ETag。变更来源时先按来源查询已启用工具名，含暂时停用分组内的工具。存在受影响项时用 `X-Impact-Token` 确认，同一事务中锁定受影响的工具并复核名称和写入令牌。详见[管理接口](ADMIN.md)。
4. 三张表的 `write_token` 都由数据库随机生成，成功更新时触发器自动换新。它仅用于阻止并发覆盖，不能用于调用、排序或授权。写入方不接受用户指定新值。第四期在同一事务中写操作审计，再提交并返回新 ETag。

以下示例展示 网关完成写入条件和来源校验后的开关更新。`$1` 为开关，`$2` 为工具 UUID，`$3` 为 `If-Match` 中的原写入令牌。更新零行时返回 412，重新读取后再决定是否提交。

```sql
UPDATE kora_mcp.tool
SET enabled = $1
WHERE id = $2::uuid AND write_token = $3::uuid
RETURNING id, name, enabled, write_token;
```

来源、组和工具发生联动变更时，在短事务中按来源、组、工具的固定顺序复核依赖并加锁。第四期调整工具分组须核对新旧组的授权影响。将客户专属来源改为共享时，同步停用客户绑定并递增绑定修订号，恢复客户模式须重新确认绑定。已进入工具层的请求沿用本次取得的目标，提交后新请求按库中当前数据处理。

## 3. 调用、批量预检与管理分页

### 3.1 单次调用

**1.5.0 托管路由**　下方基础查询示意省略服务器连接。实际 SQL 还会按 `tool_source.server_id` 联查服务器、运行状态、凭据密钥 ID 和与工具 UUID 配对的发现项，核验开关、就绪和阻断状态、远程名称及 `current` 状态。旧匿名来源不可用。详情见[准入条件](../1.5.0/DESIGN.md#51-托管路由的准入条件)。

网关以 `params.name` 作为唯一查找键，向运行时查询传入单元素名称数组。分派前核对当前行的公开名、可见范围和只读属性。托管路由还会使用数据库返回的工具 UUID 复核上游绑定，客户端无需提交该值。

以下查询以 `$1` 指定工具公开名数组，`$2` 为可选组名。

```sql
SELECT t.name, t.side_effects, t.kind, t.source_key, t.target, t.timeout_ms, t.output_schema,
       CASE WHEN t.kind IN ('local','database') OR t.input_schema @? '$.**."$ref"'
             OR t.input_schema @? '$.**."$dynamicRef"'
             OR t.input_schema @? '$.**."$recursiveRef"'
            THEN t.input_schema END AS input_schema,
       s.endpoint_ref, s.secret_ref, s.options
FROM kora_mcp.tool t
JOIN kora_mcp.tool_group g USING (group_name)
LEFT JOIN kora_mcp.tool_source s ON s.source_key = t.source_key
WHERE t.name = ANY($1::text[]) AND t.enabled AND g.enabled
  AND ($2::text IS NULL OR t.group_name = $2)
  AND coalesce(s.options->>'binding_mode','shared') = 'shared';
```

第四期在身份校验后使用下一节相同的授权和绑定条件。客户专属来源只读取该客户启用的绑定，不能回退到共享地址或密钥。查不到可用行则不调用工具。数据库不可用时停止业务分派。读取结束即释放连接，禁止持有事务等待本地执行或上游响应。

### 3.2 Agent 批量预检与 MCP 按名发现

[按 ID 批查](../api/resolve.openapi.yaml)一次查询最多 50 个指定工具。网关流式读取候选行，只在请求内根据输入顺序补齐无结果的 UUID。下面省略来源、凭据、托管连接与声明校验，完整查询见[运行时路由](../../src/kora_mcp_store/routes.py)。

```sql
SELECT t.id, t.name, t.group_name, t.kind, t.side_effects,
       t.description, t.input_schema, t.output_schema
FROM kora_mcp.tool t
JOIN kora_mcp.tool_group g USING (group_name)
WHERE t.id = ANY($1::uuid[]) AND t.enabled AND g.enabled;
```

- 批查可返回已启用的写入工具，并标明 `sideEffects=true`。不可用项只返回 `id`、`valid=false` 和 `code=TOOL_UNAVAILABLE`。
- `tools/list` 按 `X-MCP-Tool-Names` 中的公开名和可选分组过滤，只返回明确只读且可用的工具。没有清单时直接返回空列表。
- 预检和发现不执行工具、不探测上游。结果仅用于当前请求，实际调用按公开名再查一次。
- 应用将查询结果中的 `input_schema`、`output_schema` 映射到 `inputSchema`、`outputSchema`，省略空字段。预检汇总合并后的 `items`，仅所有项均有效时返回 `all_valid=true`。完整响应超过字节上限时明确报错，不能截断。
- `valid` 只反映本次检查时的登记和可见性。实际调用仍按第 3.1 节查询最新状态。数据库故障属于整次请求失败，不能将所有工具误报为不可用。

### 3.3 管理页按游标分页

只有管理入口 `GET /admin/v1/tools` 提供业务工具集合的分页遍历。客户端业务接口仅按分组和公开关键词筛选，按 UUID 翻页并投影[公开字段](../../src/kora_mcp_store/public_tools.py)。下面是网关管理员按可选组、来源和关键词筛选的查询。`$1` 为服务端从已验证游标取出的上页末条工具名，首页传 `NULL`。`$2` 为 `group_name` 或 `NULL`，`$3` 为页长，默认 50，最大 200。`$4` 为来源键，`$5` 为搜索词。游标绑定完整筛选条件。

```sql
SELECT t.id, t.side_effects, t.name, t.group_name, t.kind, t.enabled, t.description,
       t.write_token AS etag, s.write_token AS source_token, t.source_key, s.endpoint_ref,
       CASE WHEN t.kind = 'database' THEN t.target->>'query_id' END AS query_id,
       CASE WHEN t.kind = 'database' THEN t.target->>'_query_digest' END AS digest
FROM kora_mcp.tool t
LEFT JOIN kora_mcp.tool_source s USING (source_key, kind)
WHERE ($1::text IS NULL OR t.name > $1)
  AND ($2::text IS NULL OR t.group_name = $2)
  AND ($4::text IS NULL OR t.source_key = $4)
  AND ($5::text IS NULL OR strpos(lower(t.name), lower($5)) > 0
       OR strpos(lower(t.description), lower($5)) > 0)
ORDER BY t.name
LIMIT ($3::integer + 1);
```

工具和来源的写入令牌来自同一条查询。数据库来源条件由来源令牌和部署查询范围共同生成。HTTP 和 MCP 来源条件还覆盖当前地址，地址值及凭据不返回管理列表。接口为条件加双引号，省略本地工具的空来源条件。点击开关直接提交列表行的条件。写入时锁定相关来源和分组并复核工具，工具或来源变化返回 412。使用已有 `write_token` 字段，无需迁移表结构。

部署者还可按 `source_key` 过滤，在同一查询中增加绑定参数条件。第四期客户管理员只能查询本方可用工具，在分页前应用第 3.2 节第四期的启停、授权和绑定条件。每页重新核验身份和范围，只读取摘要，单项详情按工具 UUID 另查。

管理页使用流式读取，按当前页累计字节数和包含游标的最终响应分别核对 `MCP_MAX_RESPONSE_BYTES`，超限返回 413。多取的一行仅判断是否还有下一页，不计入本页预算。仅返回前 `limit` 行，下一页游标绑定操作者、过滤范围和本页**最后一条实际返回的名称**，禁止用多取的那一行作为起点。没有后续数据时返回 `next_cursor=null`。翻页期间若新增记录排在已过游标之前，重新从首页查询可见。

## 4. 第四期认证鉴权与统计

> 以下为规划中的权限和审计数据模型。当前网关的最近失败记录保存在各自进程内，不能从这些规划表中查询。

```mermaid
erDiagram
    tool_source ||--o{ client_binding : "专属端点"
    client ||--o{ client_binding : "按客户绑定"
    client ||--o{ client_grant : "工具或组授权"
    client o|--o{ principal : "平台身份无客户"
    principal ||--o{ credential : "凭证"
    principal o|--o{ audit_event : "操作审计"
    client o|--o{ call_event : "调用范围"
    call_event o|..o{ audit_event : "按请求标识关联"
```

| 表或视图 | 访问与约束 |
| --- | --- |
| `client` | 客户隔离范围和停用开关。`grants_revision` 用于整组授权的并发控制 |
| `principal` | 记录实际操作者。平台管理员不隶属客户，客户管理员和普通调用者必须隶属一个客户 |
| `credential` | 仅保存高熵凭证的 HMAC-SHA256 摘要、有效期与撤销时间。摘要密钥存放在库外 |
| `client_grant` | 按客户授予工具名或组名，取并集。写入端校验目标存在 |
| `client_binding` | 按客户与来源保存专属端点、密钥引用和开关。`revision` 防止并发修改 |
| `call_event` | 每个网关 `request_id` 一条调用终态，保存实际操作者、受影响客户、工具名、来源、渠道、耗时和结果状态 |
| `audit_event` | 记录认证、授权和管理操作。按请求 ID 关联。变更摘要只保留受影响的对象与字段名 |
| `business_call` | 仅含业务渠道的视图，排除在线调试和诊断。按调用结果派生 `executed` |

首个管理员由部署方在受控环境中引导创建。身份、客户、凭证及绑定停用或撤销后不可继续使用。部署方登记允许的客户、来源、端点、密钥组合。鉴权模块每次请求核对当前凭证、主体、客户状态与授权。调试还需要核对管理员权限及目标客户。查询端必须限制可查看的客户范围。

仅可识别为 `tools/call` 的请求计入工具调用。网关外层校验或授权失败计 `rejected`，只有拒绝请求允许名称缺失或无效时存为 `NULL`。进入工具适配器即计为执行，工具层拒绝业务参数计 `error`。同一请求重写终态时用 `ON CONFLICT (request_id) DO NOTHING` 保留原结果。终态去重不保证外部业务只执行一次。

按单一客户、起点包含且终点不含的时间区间统计。成功率按执行次数计算，多客户聚合需重新汇总分子和分母。

```sql
SELECT count(*) AS total,
       count(*) FILTER (WHERE executed) AS executed,
       count(*) FILTER (WHERE outcome='success') AS success,
       count(*) FILTER (WHERE outcome='error') AS error,
       count(*) FILTER (WHERE outcome='timeout') AS timeout,
       count(*) FILTER (WHERE NOT executed) AS rejected,
       count(*) FILTER (WHERE outcome='success')::numeric
         / nullif(count(*) FILTER (WHERE executed), 0) AS success_rate,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) FILTER (WHERE executed) AS p50_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) FILTER (WHERE executed) AS p95_ms
FROM kora_mcp.business_call
WHERE client_id = $1 AND started_at >= $2 AND started_at < $3;
```

## 5. 迁移与验证

迁移账户持有数据库对象并单独执行迁移。Compose 中的 `migrate` 使用 `init-db --provision-runtime` 和独立的 `MCP_RUNTIME_PASSWORD` 配置运行账户。网关只使用 `kora_mcp_runtime`。该角色在整个 PostgreSQL 集群中唯一，若同名角色已用于其他数据库或拥有额外的管理权限，自动配置会停止。共享集群可由 DBA 手工分配独立账户。

运行账户需要数据库连接、`kora_mcp` schema 的 USAGE 和下列权限。禁止为它授予对象所有权、建表、建角色、清空表或创建触发器的权限。表级删除仅开放暂存行、未绑定发现项和临时授权记录。终态任务通过受限函数清理。运行账户通过 `withdraw_tool(uuid,uuid)` 删除工具，没有 `tool` 表的直接 DELETE 权限。基础权限见 [005 授权清单](../1.5.0/DESIGN.md#73-运行账户)。006 额外允许在 `mcp_server_secret` 更新 `refresh_id, refresh_until`，对 `mcp_oauth_flow` 允许 SELECT、DELETE 和插入 `flow_key, key_id, nonce, ciphertext`，不允许更新。检查直接授权和从 PUBLIC 继承的权限。应用对主键只能在插入时赋值，所有 `write_token` 都由数据库维护。

| 表 | 读取 | 可插入字段 | 可更新字段 |
| --- | --- | --- | --- |
| `tool_group` | 全表 SELECT | `group_name`、`enabled` | `enabled` |
| `tool_source` | 全表 SELECT | 除 `write_token` 外的声明字段 | 除主键和 `write_token` 外的声明字段 |
| `tool` | 全表 SELECT | 除 `id` 和 `write_token` 外的声明字段 | 除主键、`id` 和 `write_token` 外的声明字段。触发器拒绝改变 `side_effects` |

第四期再为审计和统计单独授予所需权限。当前部署由 `init-db` 创建或升级业务表。以下命令用于在新建临时库中核验含第四期规划的完整 DDL。

```bash
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f src/kora_mcp_store/migrations/001_gateway.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f src/kora_mcp_store/migrations/004_tool_identity.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f src/kora_mcp_store/migrations/005_mcp_servers.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f src/kora_mcp_store/migrations/006_upstream_auth.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f src/kora_mcp_store/migrations/007_withdraw_tool.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f src/kora_mcp_store/migrations/008_inherit_timeout.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f deploy/sql/002_access.sql
psql "$TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f deploy/sql/check.sql
```

[check.sql](../../deploy/sql/check.sql) 检查固定 UUID、读写属性保护、ID 与名称核对、跨组同名冲突、保留名、来源类型、本地处理器、条件更新与旧令牌失效、分组停用、客户绑定、批量查询的顺序和不可见项、管理页游标、外层拒绝及业务统计。样例包含 12 次业务请求，其中 10 次进入工具层，成功率 80%。脚本在事务末尾撤销测试写入，保留建表结果。目标库仍需验证运行账户权限、并发更新和实际数据量下的查询计划。
