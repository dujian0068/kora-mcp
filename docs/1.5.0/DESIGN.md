# kora-mcp 1.5.0 架构设计 · MCP 服务器管理与服务发现

> 历史版本。文中有关客户端管理服务器、免令牌读写完整配置的约定已取消。当前以[网关接入指南](../guides/UPSTREAM.md)和[客户端对接说明](../guides/CLIENT.md)为准。

**网关实现版 · 2026-12-18**　对应 [1.5.0 网关需求](PRD.md) 和 [客户端前端与接入需求](CLIENT_MCP_PRD_1.5.0.md)，基于 [1.4.3 网关契约](../1.4.3/KORA_MCP_PRD.md) 和 [004 工具身份迁移](../../src/kora_mcp_store/migrations/004_tool_identity.sql)。网关已实现下述能力，部署参数和验收步骤见[操作指南](OPERATIONS.md)。版本号指项目交付版本，调用方无需选择工具版本。

[组件边界](#1-系统边界与模块) · [资源关系](#2-资源与状态) · [接入时序](#3-接入与变更流程) · [发现算法](#4-发现任务与一致性) · [调用时序](#5-批查与调用) · [接口设计](#6-接口设计) · [DDL](#7-postgresql-ddl-设计) · [安全与运维](#8-安全与运维) · [迁移](#9-迁移发布和回退)

## 1. 系统边界与模块

网关对 Agent 提供一个 MCP 入口，向多台上游分别建立客户端连接。管理员只需登记一次服务器。后台任务维护最新可见清单，管理员确认后才写入业务工具表。网关每次执行直接查询目标工具及其连接，不遍历上游，也不常驻全量目录。

```mermaid
flowchart TB
    W["Web 管理页面"] --> K["客户端"]
    K -->|"管理操作"| A
    K -->|"按工具 ID 批查"| Q
    C["Agent 运行时"] -->|"MCP 调用"| Q
    subgraph GW["kora-mcp"]
        A["服务器和工具管理 API"] --> R["配置、接管与发布"]
        A --> J["手动任务入队"]
        H["定时调度器"] --> J
        J --> T["检查与发现执行器"]
        T --> D["清单对比"]
        Q["G2 与 G3 路由查询"] --> P["调用分派"]
        T --> X["受控的 MCP 客户端"]
        P -->|"远程 MCP"| X
        P -->|"其他类型"| L["本地、HTTP 和数据库适配器"]
        X --> V["凭据解密与网络策略"]
    end
    R --> DB[("PostgreSQL")]
    J --> DB
    D --> DB
    Q --> DB
    V --> KS["库外密钥"]
    X -->|"HTTPS"| U1["订单 MCP"]
    X -->|"HTTPS"| U2["物流 MCP"]
```

### 1.1 现有代码的改动位置

| 组件 | 现有能力 | 1.5.0 增量 |
| --- | --- | --- |
| `src/kora_mcp_server/api` | 管理分页、条件头、来源预览、UUID 管理、G2 和 G3 | 增加服务器、检查与发现任务、候选项、批量发布接口。复用错误格式与签名游标 |
| `src/kora_mcp_store` | 注册库、按 ID 批查、按名路由、迁移及权限校验 | 管理服务器和当前清单。发布事务同时写工具与绑定。对托管工具增加可用性条件 |
| `src/kora_mcp/adapters/mcp/` | 短会话、初始化、单页发现及调用 | 复用 SDK，增加独立的连接测试、完整分页和读写提示提取。保留精确 JSON 处理 |
| `src/kora_mcp/adapters/outbound.py` | Bearer、超时、重定向和响应限制 | 增加 API Key、出站目标校验和受控连接。仅在发起请求前构造认证头 |
| [后台调度](../../src/kora_mcp_server/workers.py)和[任务存储](../../src/kora_mcp_store/upstreams/jobs.py) | 无持久任务队列 | 网关进程内的执行器认领到期任务并续租。PostgreSQL 负责保存租约、暂存发现数据和原子合并结果。多实例共用同一套租约协议 |
| 跨项目接口 | 1.4.3 已提供工具管理和批查 | 网关提供第 6 节服务端接口。服务器、凭据、服务发现和任务页面由 `客户端前端` 实现，`客户端后端` 提供页面 API 及网关适配。既有独立控制台保持原有范围 |

不引入 Redis、独立注册中心或常驻的全量工具索引。复用项目固定的 MCP Python SDK 与 [Streamable HTTP 协议基线](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)。协议协商成功后按 [工具发现协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) 读取各页。首版以主动轮询为准，无需上游支持变更通知。

## 2. 资源与状态

### 2.1 一台服务器对应一个来源

```mermaid
erDiagram
    MCP_SERVER ||--|| TOOL_SOURCE : "托管一个 MCP 来源"
    MCP_SERVER ||--|| MCP_SERVER_SECRET : "使用一份当前凭据"
    MCP_SERVER ||--|| MCP_SERVER_STATE : "有独立运行状态"
    MCP_SERVER ||--o{ MCP_JOB : "发起任务"
    MCP_JOB ||--o{ MCP_SCAN_STAGE : "暂存分页结果"
    MCP_SERVER ||--o{ MCP_ITEM : "拥有发现项"
    TOOL_SOURCE o|--o{ TOOL : "提供远程路由"
    TOOL_GROUP ||--o{ TOOL : "分组"
    MCP_ITEM o|--o| TOOL : "确认后绑定 UUID"
    MCP_SERVER {
        uuid id PK
        text endpoint UK
        boolean enabled
        uuid write_token
    }
    TOOL_SOURCE {
        text source_key PK
        text kind
        uuid server_id FK
    }
    MCP_ITEM {
        uuid id PK
        uuid server_id FK
        text remote_name
        uuid tool_id FK
        text status
    }
    TOOL {
        text name PK
        uuid id UK
        text source_key FK
        boolean side_effects
    }
```

| 资源 | 标识和用途 |
| --- | --- |
| 服务器 | `mcp_server.id` 为管理 UUID。规范化端点与名称分别唯一。URL 对应一个逻辑服务，单地址多凭据隔离留待后期 |
| 来源 | 原 `tool_source` 增加可空且唯一的 `server_id`。新托管来源的内部键按 `mcp_` 加服务器 UUID 去除连字符生成，接管时保留旧键。来源与服务器、凭据、运行状态在同一事务创建 |
| 远程工具 | 上游协议用 `remote_name` 定位操作。按 `(server_id, remote_name)` 比较相邻清单，区分大小写。`mcp_item.id` 只供发现和确认使用 |
| 已发布工具 | `tool.id` 是 Agent 绑定及网关业务管理的唯一关联 ID。`mcp_item.tool_id` 建立一对一绑定。路由必须同时匹配 `source_key`、`server_id` 和 `target.remote_name` |
| 任务 | `mcp_job.id` 定位一次检查或完整发现。终态只保留摘要，无法用任务 ID 调用历史定义 |

ER 图中的服务器关联仅适用于托管的 MCP 来源。原 `tool.name` 主键、`tool.id` 唯一约束、分组外键与 `(source_key, kind)` 复合外键沿用。其他来源和本地工具没有服务器绑定。公开名只用于查重、展示及执行核对，不能拿来恢复丢失的关联。

### 2.2 独立的开关和运行状态

- `mcp_server.enabled` 是管理员意图。`tool_group.enabled` 和 `tool.enabled` 独立保存。停用上层不批量修改下层。
- `mcp_server_state.health` 是最近检查结果。`verified` 表示当前连接已通过检查。显式停用、连接变更、检查失败均使 `verified=false`。停用状态只允许显式检查。
- `catalog_ready` 表示自上次启用以来已有完整清单。停用、首次创建和修改连接时清零。`auth_blocked` 记录初始化或工具清单的明确认证拒绝，只有同一当前配置的完整发现成功才能清除。
- 健康检查成功仅说明当前可访问首个清单页。启用需要 `verified=true` 且最近检查成功距数据库当前时间不超过 5 分钟。探活不直接修改工具状态。定时任务写状态表，避免无端刷新配置 ETag。

```mermaid
stateDiagram-v2
    [*] --> Disabled
    state "停用或等待测试" as Disabled
    state "测试通过，等待启用" as Verified
    state "已启用，等待完整清单" as Waiting
    state "已有可用清单" as Ready
    state "认证阻断" as Blocked
    Disabled --> Verified : 当前连接测试成功
    Verified --> Disabled : 修改连接或测试失效
    Verified --> Waiting : 确认影响并启用
    Waiting --> Ready : 完整发现成功
    Ready --> Ready : 临时故障保留上次清单
    Waiting --> Blocked : 初始化或列工具被拒
    Ready --> Blocked : 初始化或列工具被拒
    Blocked --> Ready : 完整发现成功
    Ready --> Disabled : 停用
    Waiting --> Disabled : 停用
    Blocked --> Disabled : 停用
```

图中“已有可用清单”包括成功返回零项，具体业务能否执行还要看各工具的状态。停用优先于认证和发现状态。列表同时展示各原始字段，便于定位原因。

## 3. 接入与变更流程

### 3.1 创建、测试、启用与发现

```mermaid
sequenceDiagram
    autonumber
    actor Operator as 管理员
    participant UI as 管理端经客户端
    participant G as 网关管理 API
    participant DB as PostgreSQL
    participant W as 任务执行器
    participant U as 上游 MCP
    Operator->>UI: 填写地址和凭据
    UI->>G: POST mcp-servers
    G->>G: 校验网络策略并加密凭据
    G->>DB: 一次写入停用服务器、来源、凭据和状态
    G-->>UI: 201 服务器 ID 与 ETag
    UI->>G: POST jobs，类型 probe
    G->>DB: 按服务器条件入队
    G-->>UI: 202 任务 ID
    W->>DB: 领取任务和当前连接
    W->>U: 认证初始化并读取首个工具页
    U-->>W: 协议能力和首个清单页或错误
    W->>DB: 核对租约与配置，更新测试结果
    UI->>G: 查询任务状态
    alt 测试通过
        G-->>UI: 测试成功
        UI->>G: 查看影响并带条件启用
        G->>DB: 启用并在同一事务安排完整发现
        G-->>UI: 200 新 ETag 及任务 ID
        W->>U: 使用当前凭据重新初始化
        loop 逐页直到没有 nextCursor
            W->>U: tools/list
            U-->>W: 本页工具和下一页游标
            W->>DB: 写入本任务暂存区
        end
        W->>DB: 最终核对，原子更新候选与运行状态
        UI->>G: 分页查看候选与差异
        G-->>UI: 需要人工确认的工具
    else 测试未通过
        G-->>UI: 脱敏错误分类，保持停用
    end
```

网络请求不持有数据库事务。每个任务使用独立短会话。同一发现任务内复用该会话完成分页。`probe` 读完首个有效页就结束，不写候选内容或调用业务方法。

### 3.2 切换连接与轮换凭据

1. 管理端先停用服务器。事务内替换随机 `write_token`，使旧写入条件失效，同时取消未完成任务、清除调度时间、重置验证和清单就绪状态。已有清单仍可只读查看。
2. 重新读取影响范围，提交完整 `endpoint + auth_type + secret`。若规范化地址改变，在服务器行锁内解密当前凭据并比对。相同凭据或新地址包含原凭据时返回 422，原凭据无法解密时返回 503。校验或加密失败整笔回滚，禁止先删除旧密钥。
3. 在同一地址、同一认证方式下换密钥，保留候选状态，等待重新发现核对新凭据的可见范围。更换地址或认证方式时清空未绑定候选，把已有绑定置为 `review` 并清空旧候选正文。新清单回来前页面按“等待重新发现”展示。
4. 显式测试，核对影响，启用，完成完整发现。已修改目标的绑定即使声明一致也留在 `review`。新密钥验证失败时保持停用，管理员可以再次替换，不提供历史密钥恢复接口。

## 4. 发现任务与一致性

### 4.1 调度、领取和故障恢复

```mermaid
flowchart TD
    A["手动请求、启用或定时到期"] --> B{"已有活动任务？"}
    B -->|是| C["返回活动任务或跳过本轮定时"]
    B -->|否| D["记录服务器条件，事务入队"]
    D --> E["执行器领取任务，取得独占租约"]
    E --> F{"当前配置和租约有效？"}
    F -->|否| G["取消或超时，旧结果不得提交"]
    F -->|是| H["验证目标，认证并初始化"]
    H --> I{"测试还是完整发现？"}
    I -->|测试| J["读取首个工具页，仅写检查状态"]
    I -->|发现| K["逐页读取、校验并暂存"]
    K --> L{"全部分页完成且有效？"}
    L -->|否| M["记录失败，保留上次清单"]
    L -->|是| N{"提交前重新核对配置和租约"}
    N -->|失效| G
    N -->|有效| O["在一个事务中合并清单并标记成功"]
    J --> P["清理暂存，安排下一次任务"]
    M --> P
    O --> P
    G --> P
```

1. **调度。** 用数据库时间扫描 `next_probe_at` 和 `next_discovery_at` 索引，每批至多 32 台。锁定服务器后复查开关、时间和活动任务。两种任务都到期时完整发现优先，成功也算一次健康检查。周期发现关闭时不生成定时发现。发现任务结束后，以完成时间加间隔和小幅随机延迟计算下次发现时间。探活只更新下次探活时间，即使恢复任务再次过期也保留原定发现时间。
2. **互斥。** `mcp_job` 的部分唯一索引约束每台服务器只有一条 `queued/running`。手动与同类任务相遇返回已有任务 ID，异类返回 `409 JOB_BUSY`。手动检查和停用操作不受定时开关限制。默认每个工作进程并发 4 个任务。
3. **领取。** 执行器短事务内按创建时间使用 `FOR UPDATE SKIP LOCKED` 领取已排队任务，写入随机 `lease_id`、`started_at` 和 `lease_until`。初始租约 30 秒，每 10 秒以任务 ID、租约 ID、运行状态及尚未超时为条件续约。领取事务只改任务行，提交后再读取连接，绝不持任务锁反向等服务器锁。
4. **写入。** 每页写入前在短事务内锁定任务并检查租约。完成、取消及失败处理按服务器 → 状态 → 任务 → 发现项 → 工具的顺序加锁，同一类资源按 UUID 排序。需要分组锁的发布路径统一在服务器锁之前按组名取锁。提交须核对 `server.write_token = job.server_token`、有效租约、运行状态和所需开关。验证失败不得更新清单、健康或下一次调度。
5. **超时。** 扫描器以相同锁序收回过期租约，旧任务记 `failed/LEASE_EXPIRED`，清除暂存。若服务器仍适用，允许用新任务 ID 从第一页重试一次，`trigger_kind=recovery` 不再即时重试。其余等待下次定时或人工重试。队列中的任务可由任一存活实例领取。停用或旧配置失效的任务记 `cancelled`，不再调度旧任务。
6. **并发编辑。** 有活动任务时，修改普通配置或连接返回 `409 JOB_BUSY`。停用可抢先取消任务。每次外发前及提交前校验当前状态。已发出的请求不能撤回，迟到结果不能覆盖新配置。停用时若已处于停用但有手动测试，仍可取消测试。
7. **认证拒绝与并发提交。** 业务调用握手被拒绝时，按服务器、状态、任务顺序加锁，阻断调用并取消正在运行的任务。排队任务尚未读取上游，可以继续执行。取消时先更新任务并取回 ID，再用同一事务的下一条语句删除暂存页，让清理操作能看到等待行锁期间提交的最后一页。

### 4.2 完整清单与差异判定

每页先核验响应上限、敏感信息与结构，再提取 `name`、`description`、`inputSchema`、可选 `outputSchema` 和 `annotations.readOnlyHint`。说明缺失用上游名，未给提示记未知。名称遵循现有适配器的 1–128 个非空白字符。只允许现有 Schema 校验器支持的结构和文档内引用。所有文字按不可信文本展示，禁止渲染其中的 HTML 或执行其指令。

- 发现执行器只持有本页和有界游标集合。对同一任务的重复名称由 `(job_id, remote_name)` 主键拒绝。游标循环、空字符串游标、协议错误或分页中断均终止整批。末页以省略 `nextCursor` 或 SDK 解码为空值为准。
- 发现最多 200 页、10 000 项、32 MiB 累计原始响应、总耗时 300 秒，包含握手和翻页。超过任一上限即失败。单页还受当前响应字节上限约束。单个规范化候选和最终工具配置分别受 64 KiB 限制。只在仍有后续页或实际超限时判超限。
- 使用已有精确 JSON 解码器和 Decimal。规范化后用 PostgreSQL `jsonb` 结构相等比较，忽略对象键顺序，保留数组顺序和布尔语义。禁止先转二进制浮点。上游页间内容变化可能使一次遍历跨越多个业务时刻，网关只能保证本地整批提交，后续完整发现再校正。
- 合并时按服务器锁定当前清单，通过暂存表与 `mcp_item` 的集合运算处理新增、变化和缺失。**仅在完整成功事务执行缺失判定**。任务成功、状态更新、清单合并、删除该任务暂存同事务提交。失败或取消只清理本任务的暂存及更新任务与状态。临时故障不得把 `catalog_ready=true` 重置为假。

| 上次状态 | 本次完整清单 | 写入状态与绑定 |
| --- | --- | --- |
| 无记录或 `new` | 存在 | 新建或刷新 `new`，尚无工具 ID |
| `current` | 存在且声明相同 | 不写该项，原条件仍有效 |
| `current` | 存在且声明变化 | `changed`，保存最新候选，原工具表不变 |
| `changed` 或 `review` | 存在 | 维持原待确认状态，候选变化时替换，禁止自动通过 |
| `missing` | 重新可见 | `review`，保留原工具 UUID |
| 任意已绑定状态 | 缺失 | `missing`，清除候选正文，保留原工具记录和绑定 |
| `new` | 缺失 | 仅删除未绑定的发现项，旧确认请求返回 412 |

`review` 的正文允许为空，仅限目标切换或旧来源接管后尚未得到新清单。此时禁止确认。未变化的行避免无意义的 UPDATE，保护正在填写的确认表单。

### 4.3 选择登记与确认更新

```mermaid
sequenceDiagram
    participant M as 管理端
    participant A as 发布接口
    participant D as PostgreSQL
    M->>A: 读取候选详情、服务器条件及已绑定工具条件
    A-->>M: 新旧声明、差异和公开名建议
    M->>A: 提交同一服务器的选择项及条件
    A->>D: 锁定相关分组、服务器、状态、候选和工具
    A->>A: 核对身份、凭据状态、声明和不可变属性
    alt 全部校验成功
        loop 每个选择项
            alt 新登记
                A->>D: 创建停用工具，取得数据库生成的 UUID
            else 确认更新
                A->>D: 按原 UUID 和工具条件更新声明
            end
            A->>D: 按发现项 ID 绑定 UUID 并改为 current
        end
        A->>D: 一次提交
        A-->>M: 按输入顺序返回工具 ID 和新条件
    else 任一条件失效、重名或属性冲突
        A->>D: 全部回滚
        A-->>M: 返回冲突类型和选择项位置
    end
```

登记从锁定候选派生 `kind=mcp`、来源键、上游名称和 Schema。公开工具名与分组名按管理员确认的值展示，允许包含上游标识。发布校验和客户端读取均不根据这两个名称判断来源。公开说明仍检查上游标识，Schema 仍清理含来源的注释并拒绝包含来源的字段名或业务约束。每批确认在锁内解密一次当前凭据，新增工具的公开名或分组名包含凭据时拒绝整批并返回出错项索引。轮换凭据和接管旧来源时也逐行检查已有工具名、分组名及远程名称。调用方不能上传替换声明。确认更新仅替换说明及输入输出声明。`readOnlyHint` 不能自动赋予只读性质。明确提示与人工选择冲突时拒绝，提示缺失仍需管理员核实。确认移动到另一服务或操作不属于普通工具编辑。

## 5. 批查与调用

```mermaid
sequenceDiagram
    participant K as 客户端
    participant R as Agent 运行时
    participant G as kora-mcp
    participant D as 注册库
    participant U as 远程 MCP
    K->>G: G2 按选定工具 UUID 批查
    G->>D: 只查询本批工具和必要关联状态
    D-->>G: 工具定义、读写性质与路由可用状态
    G-->>K: 按原顺序返回结果，不访问上游
    R->>G: G3 tools/call，公开名和业务参数
    G->>D: 按公开名重新读取当前路由与服务器状态
    alt 不可用、超出范围或非只读
        G-->>R: TOOL_UNAVAILABLE，零次分派
    else 校验通过
        G->>G: 校验出站目标，按当前服务器解密凭据
        G->>U: 认证初始化
        G->>D: 核对工具、分组、服务器及候选的当前条件
        alt 条件已变
            G-->>R: 停止业务调用
        else 条件仍有效
            G->>U: tools/call，远程名称和原业务参数
            U-->>G: 业务结果或调用错误
            G-->>R: JSON 字符串或本次错误
        end
    end
```

### 5.1 托管路由的准入条件

按 `tool.id` 批查，先用现有工具和分组开关过滤。仅 `kind=mcp` 且 `tool_source.server_id` 非空时追加以下条件。工具发现按公开名定位后也执行同一组服务器校验。

1. 服务器启用，当前连接配置完整，凭据记录存在，所属密钥可用，`catalog_ready=true` 且 `auth_blocked=false`。
2. 同时命中 `item.server_id = source.server_id`、`item.tool_id = tool.id`、`item.remote_name = tool.target->>'remote_name'` 和 `item.status='current'`。关联缺失或不一致一律拒绝，不得回退到同名工具或旧环境变量。
3. G2 只返回所选定义和 `sideEffects`，不解密或返回凭据，不做 DNS 解析、连通性测试或工具调用。确定缺项返回单项 `TOOL_UNAVAILABLE`，注册库异常无法判断整批时返回 503。上游实时状态以执行结果为准。
4. `tools/list` 和 G3 额外要求明确只读。G3 按公开名查询，使用同一份已核对的路由取凭据和远程名。出站前按网关内部读取的工具 ID 比较路由条件及开关，拒绝变更，不使用新名称自动重试。最后检查后已经发出的请求只能等待结果或超时。
5. 只向上游发送协议所需元数据、认证头、远程工具名与业务参数。入口令牌、网关工具 ID、审批信息不得透传。总调用截止时间使用工具当前的 `timeout_ms`，涵盖握手、执行和结果处理。业务会话的 HTTP 超时也用该值。单独设置可以超过服务器默认值，探活、发现仍用服务器配置。业务请求零自动重试。

### 5.2 错误归属

`notifications/initialized` 收到非 2xx 响应或发生网络错误时停止本次会话，禁止后续 `tools/list` 和 `tools/call`。在 SDK 关闭通知流之前保留脱敏错误码。DNS 无可用应答或连接失败记为 `UNREACHABLE`，解析或请求超时记为 `TIMEOUT`，已解析到未批准地址记为 `TARGET_DENIED`。业务请求通过最后一次出站校验后，若结果处理资源不足，返回工具级 `isError=true` 和 `TOOL_UNAVAILABLE`，提示核对业务结果。只有分派前的路由拒绝使用对应的 JSON-RPC 协议错误。

上游初始化或清单接口返回 401、403 时记录 `auth_failed`、`forbidden` 并阻断服务器。来自业务调用初始化的失败也须按服务器当前配置条件写入，不能用旧凭据的迟到结果阻断新连接。只有当前连接的完整发现成功可解除。单项 `tools/call` 返回 401、403 时，仅本次调用返回 `isError=true`、`UPSTREAM_ERROR` 和固定的权限核查提示，其他工具不受影响。超时仅表示本次未取得结果，业务实际状态未知。对外沿用[运行协议错误语义](../guides/MCP.md)及 1.4.3 的 `isError`、`content[0].text` 和精确数值规则。

## 6. 接口设计

### 6.1 公共约定

本节是 `客户端后端` 调用 `kora-mcp` 的内部契约。浏览器只访问客户端的 `/api/v1`，页面路径与网关路径的对应关系见 [客户端交接稿](CLIENT_MCP_PRD_1.5.0.md)。以下路径以 `/admin/v1` 为前缀。`{sid}`、`{jid}`、`{iid}` 分别为服务器、任务、发现项 UUID。`tool_id` 始终指 `kora_mcp.tool.id`。路径 UUID 为小写标准格式。地址、公开名、内部来源键不得代替 UUID。所有管理响应使用 `Cache-Control: no-store`。

| 约束 | 契约 |
| --- | --- |
| 请求 | 正文为 UTF-8 `application/json` 对象。拒绝未知字段、重复键、非法枚举、字符串冒充布尔或整数。时间用 UTC RFC 3339，缺失时间返回 `null` |
| 分页 | `limit=50`，接受 1–200。`cursor` 为签名游标，绑定资源、筛选与末行排序键。返回 `{"items":[],"next_cursor":null}`。只查询当前页，跨请求为实时数据，提交始终复验 |
| 服务器配置 | 详情响应 `ETag` 与正文 `etag` 一致。服务器写入和手动任务带 `If-Match`，格式为带双引号的 UUID。管理查询可返回写入条件，运行接口不返回 |
| 工具来源 | 托管来源的 `source_etag` 取对应服务器 ETag。服务器配置、连接和启停变更都会令旧条件失效。发现与探活仅修改任务、运行状态和变动项的条件 |
| 发布 | 批量发布要求 `If-Source-Match`，各项带 `item_etag`，更新项再带 `tool_id` 和 `tool_etag`。不接受通配条件。提交恢复、切换连接和接管还要求 `X-Impact-Token` |
| 影响确认 | 影响预览返回 `impact_token`、`affected_count` 及工具分页。令牌绑定对象 ID 或接管来源键、动作、配置条件和全部关联工具及其条件的摘要，有效期 5 分钟。使用独立用途的服务端签名。提交时锁定后重算，成员变化返回 412 |

影响范围按 `tool.id` 排序，包含停用工具，逐行计算摘要，分页仅决定返回的明细。预览页跨页核对同一摘要。`enable` 核对原绑定和将重新生效的开关，`connection` 核对当前绑定及新目标，`adopt` 核对原来源及拟接管地址。后两种预览仅提交拟用 `endpoint` 和 `auth_type`，签名绑定规范化后的目标，绝不传入凭据。紧急停用只需有效 `If-Match`。

预览成功统一返回 `action, affected_count, items, next_cursor, impact_token, expires_at`。各行提供 `tool_id, name, enabled, group_name, remote_name`。旧来源接管另返回 `conflicts`，每个冲突包含 `code, remote_name, tool_ids`。存在不可接管的冲突时 `impact_token=null`，不得提交。`affected_count` 为工具总数，不含任何 Agent 引用统计。

### 6.2 服务器与连接

| 方法和路径 | 输入 | 成功 |
| --- | --- | --- |
| `GET /mcp-servers` | `q, enabled, health, cursor, limit`，按 `id` 升序 | 200，分页摘要及各行 ETag |
| `POST /mcp-servers` | 基本配置和 `connection`。接管时附加 `adopt_source_key`、`If-Source-Match` 与影响令牌 | 201，`Location`、ETag 和详情。初始停用 |
| `GET /mcp-servers/{sid}` | 无正文 | 200，含连接摘要、状态、计数和 ETag |
| `PATCH /mcp-servers/{sid}` | 非空子集 `name, prefix, timeout_ms, auto_discover, interval_seconds` | 200，返回新详情。只在定时开关或间隔实际改变时重排周期发现。缩短超时令 `verified=false`，保留开关、上次检查记录及清单 |
| `POST /mcp-servers/{sid}/impact` | `{"action":"enable"}` 或 `action=connection` 加目标字段，支持 `cursor,limit` | 200，影响预览，不出站 |
| `POST /sources/{source_key}/adoption-impact` | 旧来源条件、拟用 `endpoint, auth_type` 和分页参数 | 200，`action=adopt` 的影响预览及冲突清单。仅用于旧来源接管 |
| `PUT /mcp-servers/{sid}/connection` | 仅停用时提交完整 `endpoint, auth_type, secret` 及影响令牌 | 200，返回脱敏详情和新 ETag，验证状态重置 |
| `PATCH /mcp-servers/{sid}/enabled` | 仅 `{"enabled":true}` 或 `{"enabled":false}`。开启还需影响令牌和近期成功测试 | 200，返回 `id,enabled,etag,job_id`。开启触发首次发现，停用时任务 ID 为空 |

影响预览使用当前 `If-Match`，旧来源预览使用 `If-Source-Match`。相同开关值不重复触发首次发现。停用态的再次停用可取消手动检查。无硬删除入口。更名不改变已有工具的公开名。

**新建订单服务**　向 `POST /admin/v1/mcp-servers` 提交以下示例。`secret` 为占位值，仅允许在创建和替换连接的请求中出现。

```json
{
  "name": "订单服务",
  "prefix": "orders_",
  "timeout_ms": 30000,
  "auto_discover": true,
  "interval_seconds": 600,
  "connection": {
    "endpoint": "https://orders.example.com/mcp",
    "auth_type": "bearer",
    "secret": "EXAMPLE_ONLY_BEARER_TOKEN"
  }
}
```

`name`、`connection` 必填。名称去首尾空白后 1–128 字符，区分大小写。`prefix` 缺省空串，最多 63 个 ASCII 字母、数字、下划线或连字符。超时默认 30 000，范围 1 000–300 000 ms。`auto_discover` 缺省为假。间隔默认 600，范围 60–86 400 秒。传输固定为 `streamable_http`。`auth_type` 取 `bearer`、`api_key`、`query_token` 或 `oauth2`。静态凭据为 1–4096 字节，Bearer 使用现有令牌格式，API Key 只接受可见 ASCII 且不含空白。拒绝控制字符。

**附加请求头**　普通模式省略 `extra_headers`。附加模式传入 1 至 16 个键值对，按[接入指南](../guides/UPSTREAM.md#附加请求头)限制字段、字节数及保留名。静态认证在创建时随 `connection` 提交，替换时在请求体顶层提交。OAuth 在 `POST /mcp-oauth/start` 时提交，通过一次性加密流程传递，刷新令牌时保留该配置。影响预览和设置更新不接收任何凭据。私有详情只回填 `extra_header_names`，空数组表示普通模式，无法读取原凭据时为 `null`。

请求头随主凭据保存在 `mcp_server_secret.ciphertext`，不额外建表。含附加请求头的静态凭据在加密前使用 NUL 前缀区分结构化数据和可见 ASCII 单值。OAuth 沿用令牌对象。每次解密后重新校验，发送前检查目标与当前服务器是否一致。仅配置的 MCP 端点接收附加请求头，OAuth 发现、注册和令牌端点均不转发。

**201 详情示例**　列表可以省略完整端点、前缀、超时与周期字段。发现数按当前非空候选计，登记数按 `tool_id IS NOT NULL` 计。尚未成功的清单计数可显示为“未发现”，须结合运行状态解读。

```json
{
  "id": "10000000-0000-4000-8000-000000000001",
  "name": "订单服务",
  "source_key": "mcp_10000000000040008000000000000001",
  "transport": "streamable_http",
  "endpoint": "https://orders.example.com/mcp",
  "auth_type": "bearer",
  "credential_configured": true,
  "extra_header_names": [],
  "enabled": false,
  "prefix": "orders_",
  "timeout_ms": 30000,
  "auto_discover": true,
  "interval_seconds": 600,
  "health": "unknown",
  "verified": false,
  "auth_blocked": false,
  "catalog_ready": false,
  "last_checked_at": null,
  "last_discovered_at": null,
  "last_error_code": null,
  "active_job_id": null,
  "discovered_count": 0,
  "registered_count": 0,
  "etag": "\"20000000-0000-4000-8000-000000000001\""
}
```

替换 API Key 的 `PUT /connection` 正文如下。网关固定发送 `X-API-Key`，示例额外发送 `X-Client-Id`。省略 `extra_headers` 会移除原有附加请求头。

```json
{
  "endpoint": "https://orders.example.com/mcp",
  "auth_type": "api_key",
  "secret": "EXAMPLE_ONLY_NEW_API_KEY",
  "extra_headers": {"X-Client-Id": "EXAMPLE_ONLY_CLIENT_ID"}
}
```

### 6.3 检查、发现与差异

| 方法和路径 | 输入 | 成功 |
| --- | --- | --- |
| `POST /mcp-servers/{sid}/jobs` | `If-Match` 和 `{"kind":"probe"}` 或 `{"kind":"discover"}`。完整发现仅限已启用 | 202，`Location` 指向任务，正文含 `id,server_id,kind,status,reused` |
| `GET /mcp-jobs` | 可按 `server_id,kind,status` 筛选，按 `created_at,id` 倒序分页 | 200，任务摘要页 |
| `GET /mcp-jobs/{jid}` | 轮询单项，建议 2 秒起并逐步放缓 | 200，进度、终态或脱敏错误。终态失败仍返回 200 |
| `GET /mcp-items` | 可按 `server_id,status,q` 筛选，按 `server_id,remote_name,id` 升序分页 | 200，候选摘要页，包含服务器 ID、远程名、状态、建议名、已关联工具摘要、条件和阻塞原因 |
| `GET /mcp-items/{iid}` | 无正文 | 200，包含 `candidate`、`published` 及有变化的字段路径。缺失项候选为 `null`，未登记项已发布定义为 `null` |
| `POST /mcp-servers/{sid}/publications` | 见 6.4 | 200，按选择顺序返回工具 UUID 和更新条件 |

任务 `kind` 取 `probe/discover`，`status` 取 `queued/running/succeeded/failed/cancelled`。任务详情示例如下。`tool_count` 是本次读取的工具总数。只有完整成功才返回差异计数，`changes` 统计本次进入各待处理状态的数量，未变化的历史积压不重复计数。

```json
{
  "id": "30000000-0000-4000-8000-000000000001",
  "server_id": "10000000-0000-4000-8000-000000000001",
  "kind": "discover",
  "trigger_kind": "manual",
  "status": "succeeded",
  "created_at": "2026-12-18T09:00:00Z",
  "started_at": "2026-12-18T09:00:01Z",
  "finished_at": "2026-12-18T09:00:03Z",
  "duration_ms": 2000,
  "page_count": 1,
  "tool_count": 2,
  "changes": {"new": 1, "changed": 1, "missing": 0, "review": 0},
  "error_code": null
}
```

**候选详情示例**　此时已启用，服务器 ETag 已更新。管理端直接沿用响应中的条件，不自行构造。

```json
{
  "id": "40000000-0000-4000-8000-000000000001",
  "server_id": "10000000-0000-4000-8000-000000000001",
  "remote_name": "lookup",
  "suggested_name": "orders_lookup",
  "status": "new",
  "blocked_reason": null,
  "candidate": {
    "description": "按订单号查询订单",
    "input_schema": {
      "type": "object",
      "properties": {"order_id": {"type": "string", "description": "订单号"}},
      "required": ["order_id"]
    },
    "output_schema": null,
    "read_only_hint": true
  },
  "published": null,
  "changed_paths": [],
  "item_etag": "\"50000000-0000-4000-8000-000000000001\"",
  "source_etag": "\"20000000-0000-4000-8000-000000000002\""
}
```

`published` 非空时包含 `tool_id, tool_etag, name, group_name, enabled, side_effects, timeout_ms, description, input_schema, output_schema`。字段差异使用 JSON Pointer，提示与已确认读写属性单独对照。上游名无法组成合法公开名或发生重名时要求另填，禁止静默截断。`blocked_reason` 可取 `SERVER_DISABLED, AUTH_BLOCKED, DISCOVERY_REQUIRED, REMOTE_MISSING, SIDE_EFFECTS_CONFLICT` 等明确原因。

### 6.4 批量登记和更新

向 `POST /admin/v1/mcp-servers/{sid}/publications` 提交同一服务器的 1–50 项。示例头为 `If-Source-Match: "20000000-0000-4000-8000-000000000002"`。下例将一个新项与一个已绑定的变更项在一次事务中处理。

```json
{
  "items": [
    {
      "action": "create",
      "item_id": "40000000-0000-4000-8000-000000000001",
      "item_etag": "\"50000000-0000-4000-8000-000000000001\"",
      "name": "orders_lookup",
      "group_name": "orders",
      "side_effects": false
    },
    {
      "action": "update",
      "item_id": "40000000-0000-4000-8000-000000000002",
      "item_etag": "\"50000000-0000-4000-8000-000000000002\"",
      "tool_id": "60000000-0000-4000-8000-000000000002",
      "tool_etag": "\"70000000-0000-4000-8000-000000000002\""
    }
  ]
}
```

- 所列字段均必填。`create` 只接受 `new`，在持有服务器锁时写入服务器的超时时间和 `inherit_timeout=true`，初始 `enabled=false`。公开名符合 `^[A-Za-z0-9_-]{1,64}$` 且排除内置保留名。`update` 仅处理候选非空的 `changed/review`，保留原超时及继承选择，不得另传公开名、读写属性、路由或工具配置。
- 校验服务器可用、发现项归属和全部条件。输入不得重复发现项或目标工具。按 `tool_id` 核对原绑定及 `tool_etag`，严禁按当前名称推断更新目标。若有失败返回单个错误，附 `item_index` 从 0 开始，前端保留未提交选择供核对。
- 成功响应含 `items` 和 `source_etag`，每行返回 `item_id, item_etag, tool_id, tool_etag, name, enabled, status`，状态为 `current`。若提交后连接断开，重新读取发现项及工具状态，不盲目重放批次。

**200 发布结果示例**　第二个工具沿用原有开关，新增工具仍需启用。

```json
{
  "source_etag": "\"20000000-0000-4000-8000-000000000002\"",
  "items": [
    {
      "item_id": "40000000-0000-4000-8000-000000000001",
      "item_etag": "\"50000000-0000-4000-8000-000000000003\"",
      "tool_id": "60000000-0000-4000-8000-000000000001",
      "tool_etag": "\"70000000-0000-4000-8000-000000000001\"",
      "name": "orders_lookup",
      "enabled": false,
      "status": "current"
    },
    {
      "item_id": "40000000-0000-4000-8000-000000000002",
      "item_etag": "\"50000000-0000-4000-8000-000000000004\"",
      "tool_id": "60000000-0000-4000-8000-000000000002",
      "tool_etag": "\"70000000-0000-4000-8000-000000000003\"",
      "name": "orders_status",
      "enabled": true,
      "status": "current"
    }
  ]
}
```

### 6.5 旧接口和错误语义

| 接口 | 与 1.4.3 的衔接 |
| --- | --- |
| `GET /admin/v1/tools` 与 `GET /admin/v1/tools/{id}` | 对托管工具增加 `server_id, remote_name, discovery_status, blocked_reason`。`enabled` 仍是工具自身开关，不替换成综合可用性 |
| 工具编辑、移组、启停 | 沿用原模式的工具 ID 或名称路径及写入条件。托管项允许调整分组、超时和开关。移组预览和提交分别在服务器锁内检查当前凭据，目标组名包含凭据时返回 `422 INVALID_CONFIG`，无法解密时返回 `503 KEY_UNAVAILABLE`。声明更新走确认接口。不得通过普通 PUT 改写绑定或切换类型。停用不依赖成功解密 |
| 托管工具超时 | 管理员按工具 ID 读取详情时，顶层 `inherit_timeout`、`server_timeout_ms` 表示当前选择和所属服务器的值，`config.timeout_ms` 为实际执行期限。PUT 和移组预览的配置体允许 `inherit_timeout`。传 true 时取锁内服务器值，传 false 时必须指定 `timeout_ms`。未传标记时，改变数值即单独设置，数值未改或省略则保留原选择 |
| `GET /admin/v1/groups` 和 `GET /admin/v1/sources` | 供客户端后端分页读取已有分组及待接管来源。分组提供 `group_name,config.enabled`，旧来源提供 `source_key,etag,config.kind`。客户端向管理页只投影分组名称和开关，或未接管的 MCP 来源键及并发条件，过滤后保留分页游标 |
| 原 `/sources`、`/sources/{source_key}/discover` | 老环境绑定仍可读取和按既有规则预览。托管来源返回 `kind,source_key,server_id,source_etag` 摘要，旧写入和旧发现入口返回 `409 MANAGED_SOURCE`，指引到服务器页面。禁止新建环境变量型 MCP 来源 |
| 原新增工具、覆盖导入及 YAML | 托管 MCP 禁止绕过发布接口创建、换绑或覆盖声明。旧 MCP 来源不得新增无认证路径。其他类型不变 |
| `POST /agent/v1/tools/resolve`、`POST /mcp` | 无新增必填字段，继续使用 1.4.3 的 G2、G3 |

[迁移 008](../../src/kora_mcp_store/migrations/008_inherit_timeout.sql) 增加 `tool.inherit_timeout boolean NOT NULL DEFAULT false`，保留升级前已发布的超时。服务器超时变化时，在同一事务内按来源绑定同步跟随的工具，包括已停用工具。只为实际变更的工具更新写入令牌。工具单独设置的值即使与服务器相同，也保留独立配置。

管理错误沿用 `{"code":"PRECONDITION_FAILED","message":"候选已变化，请刷新后核对。","request_id":"…","item_index":0}`。对外不传原始上游错误正文。异步执行失败用任务的 `error_code` 和终态表示，不能将上游 401 转换为访问管理端的登录挑战。

| HTTP | 典型错误码 | 处理 |
| --- | --- | --- |
| 400 / 404 | `INVALID_REQUEST / NOT_FOUND` | 请求结构、UUID 或游标错误，或读取资源不存在 |
| 409 | `NAME_CONFLICT, ENDPOINT_CONFLICT, JOB_BUSY, SERVER_DISABLED, TEST_REQUIRED, DISCOVERY_REQUIRED, BINDING_CONFLICT, SIDE_EFFECTS_CONFLICT` | 刷新状态、处理冲突或重新验证连接 |
| 412 / 428 | `PRECONDITION_FAILED / PRECONDITION_REQUIRED` | 有效格式的旧条件失效或目标消失，或缺少必需的条件 |
| 413 / 422 | `CATALOG_TOO_LARGE / INVALID_CONFIG / TARGET_DENIED` | 减小批次、修正声明或选择允许的目标 |
| 503 | `REGISTRY_UNAVAILABLE, KEY_UNAVAILABLE, UNREACHABLE, TIMEOUT` | 注册库、密钥或地址解析服务不可用，禁止部分成功 |
| 任务失败 | `AUTH_FAILED, FORBIDDEN, TLS_FAILED, UNREACHABLE, TIMEOUT, TARGET_DENIED, PROTOCOL_ERROR, INVALID_CURSOR, DUPLICATE_REMOTE_NAME, SCAN_LIMIT, INVALID_SCHEMA, SECRET_ECHO, LEASE_EXPIRED` | 记录错误分类、任务 ID 和时间，按第 4 节处理 |

## 7. PostgreSQL DDL 设计

基线为 PostgreSQL 16 的 `001_gateway.sql`、`003_group_listing.sql`、`004_tool_identity.sql`。`002_access.sql` 留给后期入口鉴权，本次无需执行。下列 SQL 为主要对象的设计。实际迁移使用 [005_mcp_servers.sql](../../src/kora_mcp_store/migrations/005_mcp_servers.sql)，另含仅清除过期终态任务的 `purge_mcp_jobs()` 函数。同一数据库只应用一次，重复初始化由迁移器识别并验证结构。

### 7.1 新增服务器、运行状态、任务与发现项

```sql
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

COMMIT;
```

### 7.2 约束与事务要求

- 网关写入前解析 URL，规范化协议、IDNA 主机名与默认端口，保留区分大小写的路径，拒绝歧义路径。数据库正则只负责基础格式。URL、认证类型和加密材料必须在同一事务更新。修改配置和候选内容时由写入语句维护 `updated_at`。密钥替换同时更新服务器行，让配置条件失效。
- `mcp_server_secret` 与 `mcp_server_state` 由主键保证每台最多一条。创建事务必须同时补齐来源、凭据、状态三条关系，缺任一条则回滚。读取关联不完整时禁止分派并报告配置异常。任何更新都不能把已有托管来源还原为匿名来源。
- `tool_id UNIQUE` 允许多个未登记的新项，绑定时验证原工具 ID，写入工具后再绑定。既有 `keep_tool_identity` 保护工具 ID 和读写性质。数据库触发器拦截错绑，应用还须校验候选、变更范围、开关和并发条件。清理任务仅删除过期终态摘要和暂存行，清单维护只可删除未绑定项。
- 运行时按 `tool.id` 查工具，`mcp_item.tool_id`、`tool_source.server_id` 及各表主键支持单条关联。列表先选出当前页服务器，再按这些 ID 聚合计数。待处理列表按状态与远程名分页。任务历史按 `created_at,id` 倒序取下一页。不得为单项批查读取整份发现 JSON 或凭据密文。
- 金额和精度敏感的业务值通过字符串传输。DDL 中耗时和计数使用整数。任务 `duration_ms` 来自单调时钟测量，失去执行进程或未开始即取消时可为空。`tool_count`、`page_count` 是已接受页的累计数量，超限页不计入。

### 7.3 运行账户

迁移账户拥有表、触发器和函数。扩展 `src/kora_mcp_store/deployment.py` 的列级授权白名单和启动自检。保留 `kora_mcp_runtime` 对原工具表的既有权限，禁止写入数据库生成的 UUID 或 `write_token`。运行进程不持有迁移凭据。

| 对象 | 所需权限 |
| --- | --- |
| `tool_source` | 原权限外只增加 `server_id` 的插入和接管更新，受来源约束及触发器保护 |
| `mcp_server` | 读取，插入业务配置列，更新业务配置、开关及更新时间，无删除 |
| `mcp_server_secret` | 仅网关凭据读写路径访问。首次插入和原位替换，不向管理查询返回密文。若拆分只读后台账户则不授予其密文读取权 |
| `mcp_server_state` | 插入初始化，读取及更新运行字段，不得修改服务器 ID |
| `mcp_job, mcp_scan_stage` | 领取、续约、暂存和终态更新。清理仅对终态摘要及暂存开放，建议使用限定条件的清理函数 |
| `mcp_item` | 读取、插入，更新候选、状态和首次绑定。删除限未绑定项，触发器保护已绑定项 |

管理路由、发现执行器如共用同一数据库角色，代码投影和仓储接口只提供应用层隔离。不得宣称数据库已隔离两类进程。生产若需分权，可为后台清理、管理查询与凭据访问分别配置角色。

## 8. 安全与运维

### 8.1 凭据生命周期

| 环节 | 处理 |
| --- | --- |
| 初次部署 | 由部署方一次设置库外密钥来源、当前密钥 ID、允许的出站目标和内网 CA。管理 API 不提供修改网络信任边界的能力。部署策略覆盖的地址可动态新增 |
| 写入 | 使用成熟密码库的 AES-256-GCM 接口，以当前库外密钥、每次新生成的 12 字节随机 nonce 和 16 字节认证标签加密。附加认证数据是固定顺序、无歧义编码的 `[用途, server_id, endpoint, auth_type]`，防止其他服务器或端点复用该密文 |
| 读取 | 只取 `key_id` 对应的密钥，认证解密失败立即拒绝。按认证方式构造主认证，在目标校验完成后附加请求头。不把密钥并入工具配置、候选或通用路由 DTO。明文只在使用期间留在进程内存中 |
| 轮换上游凭据 | 按第 3.2 节替换。写入接口拒绝空值，普通读取仅以 `credential_configured` 表示是否已配置。表单处理见客户端交接稿 |
| 轮换加密密钥 | 先让所有实例能读取新旧密钥，再切换写入密钥。按小批次锁定并重新加密当前密文，使用全新 nonce，以原 `key_id,nonce` 为并发条件。验证在线记录和备份恢复计划后再退役旧密钥 |
| 缺少密钥 | 配置接口返回 503，相关调用禁止出站。不得退回匿名连接。无关的本地、HTTP 和数据库工具仍可服务 |

密钥 ID 不包含密钥材料。密钥与数据备份分开保管。同一密钥下禁止重用 nonce，使用受支持的密钥管理服务或密码库，并执行每密钥加密次数上限与轮换策略。数据库的唯一约束只检查当前行，不能替代 nonce 生成及密钥轮换策略。参考 [OWASP 密钥生命周期管理](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html)和[加密存储建议](https://cheatsheetseries.owasp.org/cheatsheets/Cryptographic_Storage_Cheat_Sheet.html)。

### 8.2 入口与出站保障

- **访问边界。** 通过私网监听、网络策略或反向代理限制管理路径。只有网关管理令牌允许访问服务器管理接口。客户端认证单独配置。
- **目标限制。** `MCP_UPSTREAM_TARGETS` 可启用 `public_https`，允许任意公网 HTTPS 主机及端口。关闭时按主机或 DNS 域、端口及地址段匹配。配置缺失或无效时拒绝出站。两种模式下内网地址都须明确放行。拒绝明文 HTTP、用户信息、查询串、片段、反斜杠、控制字符、歧义地址、网关自身、回环、链路本地和云元数据地址。工具参数不能动态拼接端点。
- **每次连接重复校验。** 在创建、改址及实际连接时检查域名及全部 A/AAAA 结果，统一处理 IPv4 映射地址。只连接已经核准的 IP，保持原 Host、SNI 和证书主机名校验，杜绝校验后再次无约束解析。关闭环境代理、重定向及自动重试。对专用 CA 配置信任链，不能跳过证书验证。参见 [OWASP 出站请求保护](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)。
- **协议与内容。** 静态凭据与 OAuth 都支持在 MCP 连接上附加请求头，禁止覆盖协议和主认证字段。上游提示、错误和声明均视为不可信内容。在持久化前和返回结果前检查原文及 JSON 解码后的字段名和值，检测凭据回显即拒绝整页或整次返回。只接收已有适配器支持的结果，严禁把原始响应写入任务错误。
- **记录。** 日志只保留请求 ID、服务器 ID、任务 ID、工具 ID、操作、耗时、计数和固定错误分类。禁记密钥、认证头、密文、完整地址、发现正文、参数和业务结果。检查应用、代理与异常采集器的日志脱敏设置。

### 8.3 运行与监控

| 观测项 | 问题定位与处理 |
| --- | --- |
| 队列最老等待时长、租约过期次数、最后调度时间 | 判断执行器是否停摆。实例恢复后先收回失效租约，继续消费排队任务 |
| 检查错误分类与连续失败、最近完整发现时间 | 认证错误引导更换凭据或核对授权，网络问题检查证书、网络及超时，发现错误定位到任务及页序号 |
| 待登记、待更新、缺失和待复核数量 | 从服务器详情进入筛选结果。差异数取当前状态，历史任务摘要只描述当次变化 |
| 存储量与保留 | 终态在 30 天后分批清理，成功、失败和取消任务的暂存应为空。定期按终态任务 ID 清理遗留暂存，不能误删活动页 |

沿用 `/healthz` 和 `/readyz` 检查网关进程与注册库就绪状态，不在探针中遍历远程服务。初始化和就绪检查验证 005 表的列类型、可空性、默认值、主外键、唯一约束和触发器。调度、清理、任务历史与发现项索引同时核对所属表、索引类型、唯一性、列顺序、排序方向及筛选条件。结构不匹配时初始化报告 `SCHEMA_CONFLICT`，就绪检查返回 503。任务执行器心跳和上游连接健康分开观察。注册库不可用时拒绝无法可靠判定的调用，无本地过期路由兜底。

`/readyz` 同时检查基础注册表、UUID 和读写属性保护触发器，并通过系统目录只读核对运行账户权限。所有实例都需要登记、启停和取消任务的权限，包括清空租约和删除暂存行。启用执行器的实例还检查写入暂存页、更新任务进度、插入发现定义和执行清理函数等权限。缺少必要权限时返回 503，不试写业务表。

## 9. 迁移、发布和回退

### 9.1 迁移前盘点

`audit-mcp` 在同一注册库快照中核对当前页、其他页的旧绑定及已登记服务器。旧库尚无 005 表时也检查旧来源之间的规范化地址冲突。逐行读取其他页的绑定字段，只保留当前页相关的冲突。释放数据库连接后仅对当前页进行 DNS 校验。每个来源最多报告一次 `ENDPOINT_CONFLICT`，可以同时报告 DNS 错误。输出不含地址、凭据或密钥材料。

从 `tool_source.kind='mcp'` 出发，按来源统计工具 ID、开关及目标名称。对照部署绑定检查 HTTPS、认证引用和目标策略。盘点只输出来源键、问题分类、工具 ID 和影响数量。不得把部署环境中的凭据或 URL 明文写入清单。

| 原记录 | 切换规则 |
| --- | --- |
| 本地、HTTP API、数据库来源 | 保持原路径，不生成服务器或发现项 |
| 旧 MCP，具备有效 HTTPS 和 Bearer 绑定 | `server_id IS NULL` 时保留原有受控路由和只读预览。管理员在维护窗口逐台接管 |
| 旧 MCP，无凭据或不符合新出站策略 | 升级预检先展示影响和处理方案。切换后禁止业务分派和匿名发现，保留工具与开关。可使用新凭据接管 |
| 同一旧来源下多个工具指向同一个 `remote_name` | 按冲突的全部实际 UUID 列出，拒绝接管，原关联不变。应先在旧路径明确拆分为不同远程操作，禁止按同名合并或任意保留一个 |
| 旧来源引用损坏、目标为空或系统已存在相同端点 | 拒绝自动关联，修复旧映射或确认独立目标后再接管 |

### 9.2 发布顺序

1. 备份注册库及部署配置，验证可恢复性。运行升级预检，确认受影响的匿名来源和停机时间。先准备库外密钥及出站策略。停止旧实例写入，避免新旧路由逻辑混用。
2. [005 迁移](../../src/kora_mcp_store/migrations/005_mcp_servers.sql)随 `kora_mcp_store` 安装，镜像与本机共用 `kora-mcp init-db`。沿用部署会话锁，校验 001/003/004 基线后一次执行 005。已有完整 005 的库只校验结构，不重新创建表或分配 UUID。出现半套结构则报告 `SCHEMA_CONFLICT`，禁止覆盖。
3. 调整 `_verify_base` 对 `tool_source.endpoint_ref` 的非空检查，升级前后分别核对旧约束或新互斥约束。扩展角色授权、运行时结构检查、托管来源解码、ETag 和工具路由查询。核对镜像、CLI、网关与执行器使用同一结构。
4. 启动 1.5.0 网关和调度器，核对本地、HTTP、数据库与已有受认证 MCP。新建一台受认证测试服务器，验证探测、手动发现、登记、G2 和 G3，再逐台接管。每台接管均为单独事务。
5. 管理端调用 `adoption-impact` 获取原来源条件、冲突项和影响令牌，再通过 `POST /mcp-servers` 提交显式接管。事务锁定原来源及关联工具，校验来源 ETag、工具集合和远程映射。创建停用服务器及凭据、状态，在原来源上设置 `server_id`，清空环境引用。按每个原 `tool.id` 和原 `target.remote_name` 建立 `review` 项，不重建工具、不按公开名找回绑定。
6. 接管提交即停止使用旧环境连接。测试、启用、完整发现、复核后才恢复。校验现有 Agent 仍引用同一 UUID。最后清理已接管且无其他用途的旧部署绑定。再次提交旧接管请求返回条件失效或冲突，不得重复登记。

### 9.3 回退

- **005 事务未提交。** 事务失败整体回滚。检查旧来源约束和原工具行，继续使用原版本。
- **已迁移或接管。** 停止调度和新写入，记录迁移后新增或变更的资源 ID。禁止让旧程序直接读取含空端点引用的托管记录。优先修复前进。如确需回退，使用升级前备份恢复到隔离库，核验原部署绑定、旧 UUID、开关与密钥有效性后切换应用和数据库。
- 恢复旧备份会丢失切换后新增的配置及绑定。切换前须核对增量和调用方影响。已轮换或撤销的旧凭据需由服务提供方重新签发。不得将新密文回填进旧环境字段，也不得以回退为由开放匿名访问。

### 9.4 验收与实现顺序

| 交付单元 | 应完成的测试 | 对应需求验收 |
| --- | --- | --- |
| 迁移、权限、服务器和来源 | 空库、升级、重复初始化、匿名来源盘点、存量接管及冲突回滚 | A01、A13、A16 |
| 受控连接及凭据 | 两类认证、私有 CA、地址变更、凭据轮换、回显拒绝、失败隔离 | A01、A02、A09、A10、A15 |
| 调度和发现 | 空清单、跨页、上限、超时、两实例竞争、进程退出、租约过期 | A03、A05、A07、A11 |
| 差异与发布 | 同名冲突、属性锁定、候选过期、整批回滚、缺失重现 | A04、A06、A08、A14 |
| 运行与管理联调 | 批查无出站、启停与调用竞争、只读规则、令牌组合、精度和超时 | A10、A12、A15、A16 |

**设计验证记录**　从第 7 节提取的 SQL 已在隔离的 PostgreSQL 16.16 数据库上接续 001、003 和 004 执行。验证了旧工具记录不变、旧来源接管、跨服务器同名、任务状态转换及缺失后重现。15 次无效写入均被约束拒绝，包含跨服务器错绑、重复活动任务和变更工具读写属性。上述记录只覆盖 DDL。网关回归另见[操作指南](OPERATIONS.md)，客户端联调单列。

后续实现须同步更新 [管理接口](../guides/ADMIN.md)、[数据库说明](../guides/DATABASE.md)、[部署指南](../guides/DEPLOY.md) 及对应 OpenAPI 契约，并将上表场景转为自动化测试。
