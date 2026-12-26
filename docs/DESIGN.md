# kora-mcp 网关架构设计

> [产品范围与验收标准](PRD.md) · [文档索引](README.md) · [配置与运行边界](guides/CONFIGURATION.md)

**一个网关既能执行本地工具，也能代理远程服务。每个工具只有一条当前定义。** 工具 UUID 和公开名各自唯一。客户端用公开名指定工具，用 `arguments` 传递业务参数。例如，`calculator` 在网关本地完成计算，`shipping_lookup` 通过 MCP 查询物流，`query_order` 通过 REST 查询订单。远程服务用 Go、Python、Java 或其他语言实现都可以。

**管理页分页浏览，Agent 按清单初始化。** 管理员查看全部工具时逐页查询。Agent 应用预先配置工具 UUID，启动时批量检查这些工具，只挂载有效的只读项。实际调用按公开名精确查询当前路由，无需预检或携带工具 UUID。删除后同名重建的工具会接收此后的同名调用，原 UUID 只能查到绑定已失效。网关直接查询 PostgreSQL，不将整库工具加载到进程，也不引入 Redis。

**管理与执行共享注册库。** [服务入口](../src/kora_mcp_server/app.py)装配管理 API、业务协议和后台任务。管理员授权并发布选中的工具，任务执行器把上游声明与当前清单核对。业务请求只读当前生效的映射。管理与业务使用不同令牌。独立的客户端授权与多租户隔离属于第四期规划。

| 阅读目的 | 相关文档 |
| --- | --- |
| 了解各阶段需求和验收 | [项目需求](PRD.md) |
| 客户端接入 | [工具目录、认证和调用](guides/CLIENT.md) · 客户端按 UUID 绑定，网关按公开名路由并核对只读属性 |
| 远程 MCP 授权和发现 | [网关接入流程与时序](guides/UPSTREAM.md) · 网关私有管理、密文存储及刷新租约，客户端只访问[公开目录](api/public.catalog.openapi.yaml) |
| 在 Agent 初始化时校验一批指定工具 | [批量校验 OpenAPI](api/resolve.openapi.yaml) · [请求及响应示例](guides/MCP.md) |
| 查看本地计算、远程物流和订单查询的实际报文格式 | [MCP 接口](guides/MCP.md) |
| 登记、预览、修改、测试和失败诊断 | [管理接口](guides/ADMIN.md) · [OpenAPI 3.1 契约](api/admin.openapi.yaml) |
| 了解存储、查询和约束 | [数据库设计](guides/DATABASE.md) · [核心表](../src/kora_mcp_store/migrations/001_gateway.sql) · [四期扩展](../deploy/sql/002_access.sql) · [数据库验收](../deploy/sql/check.sql) |

## 1. 系统边界

**图 1　网关查询当前定义，在本地执行或转发给外部服务**

```mermaid
flowchart TB
    app["Agent 应用<br/>配置工具 UUID"] -->|初始化| check["批量校验接口<br/>resolve"]
    client["Kora · MCPBridge<br/>其他 MCP 客户端"] -->|发现与调用| entry["网关 /mcp<br/>协议外层检查"]
    cli["配置文件与本地命令<br/>启动补缺 · 显式导入"] --> reg["工具登记<br/>校验 · 确认 · 写入"]
    ui["部署者管理页与 API<br/>托管发布 · 启停"] --> reg
    ui -->|分页读取| store[("PostgreSQL<br/>分组 · 来源 · 工具")]
    check --> query["按 ID 批查，按名称发现与调用<br/>核对工具与分组开关"]
    entry --> query
    query -.-> auth["独立认证鉴权<br/>第四阶段"]
    query --> dispatch["仅 tools/call<br/>按 kind 选择执行方式"]
    query --> store
    reg -->|保存记录| store
    dispatch --> local["本地工具<br/>时间 · 计算 · 文档 · 金融分析"]
    dispatch --> mcp["远程 MCP 服务<br/>tools/call"]
    dispatch --> http["普通 HTTP 服务<br/>REST · OpenAPI 映射"]
    dispatch --> db["只读数据源<br/>参数化查询"]
    classDef core fill:#e2f1ff,stroke:#2670b6,color:#103d61
    classDef later fill:#f3ecff,stroke:#7756bd,color:#492c77
    classDef target fill:#dcf5ef,stroke:#168472,color:#075346
    class check,entry,query,reg,dispatch core
    class auth later
    class local,mcp,http,db target
```

蓝色是网关模块，绿色是执行目标，紫色是第四阶段引入的模块。注册写入和调用读取共用一套数据库。

### 1.1 组件分工

| 组件 | 部署位置与职责 |
| --- | --- |
| Agent 应用 | 配置网关公开名，区分必选和可选项，处理初始化校验结果。Kora 负责调用顺序、人工审批、会话与工作流 |
| MCPBridge | Kora 进程内的客户端适配器。通过 `.with_mcp()` 连接网关，生成本地代理，发送工具名和参数，读取工具结果。它不执行网关本地函数 |
| kora-mcp 网关 | 独立部署，提供 `/mcp` 和 Agent 批量校验接口。检查请求外层，按当前数据决定能否调用，执行本地处理器或选择外部目标 |
| 工具提供方 | 校验必填字段、类型、取值范围和业务规则，执行实际工作。可以是随网关部署的代码，也可以是独立服务 |
| 登记与维护 | 部署人员通过命令行或 `/admin/` 和管理 API 维护同一份 PostgreSQL 当前定义 |
| 服务器管理与后台任务 | 维护上游连接与加密凭据，按任务租约执行测试、全量发现和过期清理。网关管理员负责发布和确认变化 |
| 客户端级认证鉴权 | 第四期独立交付。识别调用方，对发现、按名称调用、管理和调试使用一致的权限规则，可脱离后台运行 |

网关沿用 Python 3.11+、MCP Python SDK 1.30.0、Starlette 与 Uvicorn。先在一个部署单元中组织清晰的模块。网关对客户端提供 MCP Server 接口，仅在连接远端 MCP 时承担 MCP Client 的角色。

### 1.2 四种工具如何区分

| `kind` | 工具示例 | 数据库里的目标 | 实际执行方式 |
| --- | --- | --- | --- |
| `local` | `calculator` | `source_key=null`，`target.handler=math.calculate` | 调用网关预装的本地处理器 |
| `mcp` | `shipping_lookup` | 来源 `shipping_mcp`，`target.remote_name=lookup` | 使用 Streamable HTTP，向远程 MCP 服务发送 `tools/call` |
| `http` | `query_order` | 来源 `orders_api`，固定方法和相对路径 | 将参数映射到 `GET /orders/{order_id}`，转换响应 |
| `database` | `inventory_by_sku` | 业务数据源与预登记查询标识 | 使用独立的只读连接执行参数化查询 |

判断依据是**调用接口和执行位置**。例如，同一个 Python 函数随网关安装时属于 `local`，在另一台机器上通过 MCP 提供时属于 `mcp`。OpenAPI 导入产生 `http` 工具。网关自身的 PostgreSQL 存放管理数据，与工具查询的业务数据库相互独立。

## 2. 什么时候登记工具，什么时候只查库

**图 2　服务启动、工具变更和请求处理的触发时机**

```mermaid
flowchart TB
    start{"发生什么事？"}
    start -->|实例启动| init["读取部署参数<br/>检查网关数据库"]
    init --> file{"配置了 YAML 文件？"}
    file -->|是| seed["文件加载 · 跳过已有记录<br/>校验并补齐缺项"]
    file -->|否| state{"注册库就绪？"}
    seed -->|成功| state
    seed -->|失败| failed["回滚并中止本次启动"]
    state -->|是| ready["就绪 · 开始接收流量"]
    state -->|否| waitNode["保持未就绪 · 检查依赖"]
    start -->|托管发布| config["新增或修改工具<br/>也可预览 YAML 或远程声明"]
    config --> preview["核对启用项与来源影响<br/>覆盖导入须确认预览"]
    preview --> ok{"声明及写入条件仍有效？"}
    ok -->|否| reject["显示问题 · 保留原记录"]
    ok -->|是| persist["事务提交当前记录<br/>下次请求生效"]
    start -->|客户端请求| req["检查入口和请求外层"]
    req --> op{"请求类型"}
    op -->|批量校验| check["只查已选名称<br/>逐项报告有效性"]
    op -->|tools/list| list["按名称清单发现<br/>仅返回有效只读工具定义"]
    op -->|tools/call| route["按公开名查路由并核对只读属性<br/>允许后执行本地或远程工具"]
    classDef green fill:#dcf5ef,stroke:#168472,color:#075346
    classDef orange fill:#fff0eb,stroke:#c96438,color:#8b3614
    class ready,persist,check,list,route green
    class waitNode,reject,failed orange
```

登记、维护和调用独立触发，普通调用不执行发现远程工具、导入配置或重新登记。

| 触发时机 | 要做的事 | 是否更新工具定义 |
| --- | --- | --- |
| 第一次部署业务网关 | 初始化 PostgreSQL 核心表，提供数据库连接与部署参数 | 仅初始化表结构。新库允许为空 |
| 网关启动或重启 | 校验部署参数并加载指定的可信模块。由就绪探针检查注册库读权限 | 默认不写库。显式指定配置文件时仅新增缺项 |
| 安装或修改本地工具包 | 由部署流程运行本地发现命令，预览可信包的声明，确认并登记 | 只新增缺项，列出已有项的声明差异 |
| 接入外部服务 | 先登记来源，再预览 MCP、OpenAPI 或业务库目录，也可手工定义 HTTP 映射 | 预览只读，选择后逐条保存 |
| 修改超时、工具说明、目标或开关 | 校验变更并更新该条记录 | 是。提交后下一次请求生效，无需重启 |
| Agent 初始化 | 按清单批量校验，检查必选项，再用选中的有效名称发现工具 | 否。不执行业务工具、不探测远程服务 |
| Agent 实际调用 | 按公开名核对启停与只读属性，选择执行目标 | 否。调用日志和审计单独记录 |
| 管理员打开工具页面 | 按当前管理范围和游标读取一页，选中条目后读取详情 | 否。只有管理页可遍历业务工具清单 |

<a id="publication"></a>

### 文件加载和托管发布流程

使用迁移账户设置 `MCP_DATABASE_URL`，执行 `.venv/bin/kora-mcp init-db` 创建核心表。新库和已有库均会核对必要列的类型与可空性、写令牌默认值是否存在、主键列、分组外键、来源复合外键和写令牌触发器。使用 `--provision-runtime` 与独立的 `MCP_RUNTIME_PASSWORD` 可配置运行账户 `kora_mcp_runtime`，该账户只能读取注册表、插入声明并修改允许的配置列。[Compose](../deploy/compose.yaml) 先运行独立的迁移任务，成功后才以运行账户启动网关。业务请求只使用 PostgreSQL 的当前记录。

| 场景与起点 | 写入和冲突规则 |
| --- | --- |
| 首次部署，执行 `MCP_CONFIG_FILE=examples/local.yaml .venv/bin/kora-mcp serve` | 解析 [YAML](../examples/local.yaml)，先跳过已有名称，再校验和新增缺项。文件中已淘汰的旧声明不会覆盖已有定义。并发启动时同名只写入一次。未指定时不加载 |
| 安装可信本地处理器，执行 `.venv/bin/kora-mcp discover [--dry-run]` | 新组和新工具默认停用。已有项跳过，列出声明差异，保留开关 |
| 主动同步文件，执行 `.venv/bin/kora-mcp import examples/local.yaml` | 默认跳过相同项，内容冲突整批回滚。允许覆盖时先加 `--update --dry-run`，核对预览，随后用 `--update --preview-token <返回的 preview_token>` 提交同一份配置。未列出的记录不删除 |
| 日常托管发布，从 `/admin/` 或 [管理 API](guides/ADMIN.md) 进入 | 设置独立的 `MCP_ADMIN_TOKEN`。单项创建要求名称不存在，更新校验 ETag。批量导入 YAML 默认只预览，覆盖提交必须带上本次预览的 `X-Preview-Token`。确认条件见第 6.1 节 |

启动补录只对真正插入的新工具核对文件中明确声明的分组及来源。如果数据库现状与文件声明不同，整批回滚并中止本次启动。只按名称引用而未声明的分组及来源沿用库中配置。没有新增依赖时，重启仍保留原有开关。

例如，首次加载示例文件会启用七个分组，开启三个时间工具、计算器及[四个金融计算工具](guides/FINANCE.md)，文档解析工具保持关闭。随后在后台停用 `calculator`，下一次调用立即受限。即使保留文件重启，仍保持停用。若先运行过 `discover`，已有停用项同样会保留，需在后台分别启用组和工具，或核对差异后显式导入更新。

恢复分组时，管理页展示开关仍开启的成员、来源和副作用。组内有启用成员时，提交须同时核对分组 ETag 与影响令牌。停用不要求预览。跨组迁移与 YAML 导入还要核对新旧来源的实际部署条件、成员写入令牌和本次启用清单。变更后需重新预览，具体条件和上限见[管理接口](guides/ADMIN.md)。

### 2.1 本地工具的注册与自动发现

1. 开发者在可信包中用 `@kora_mcp.local.tool` 声明同步或异步函数，指定稳定名称、描述、组、副作用与处理器标识。发现命令忽略普通辅助函数，通过类型注解、默认值和 `Field(description=...)` 生成输入 Schema。可选的 `output_schema` 声明成功结果对象的字段描述和校验规则。每份草稿独立复制输出声明，保存后管理页与 Agent 读取相同的数据库记录。
2. 在执行发现命令和运行服务的环境中安装相同的包，设置相同的 `MCP_TOOL_MODULES`，例如 `company_tools.orders,company_tools.shipping`。插件声明先暂存，整批加载成功后切换进程内的插件集合。失败会停止本次启动或登记，保留此前成功加载的集合。通过成功导入的模块关系收集声明，排除加载中途失败的可选子模块。重试时还原已缓存的多级依赖，每个模块只处理一次。清空配置并重新加载会移除所选外部插件，保留内置和直接声明的函数。需要同时使用不同插件集的网关应分别运行在独立进程。发现命令跳过已有名称，列出声明差异，不覆盖现有开关。
3. 发现命令新增的组和工具默认停用，确认所属组、输入说明和副作用后启用。运行时通过受限的本地处理器标识解析预装代码。客户端不能上传代码或指定导入路径。
4. 删除本地实现前先停用对应工具，等待在途调用结束，再卸载代码。已移除或签名不匹配的本地处理器仍允许按原工具 ETag 单独关闭。仅该开关发生变化时，数据库只写入 `enabled=false`，更新其他字段或重新启用仍须通过完整校验。

本地工具由代码发现或受信配置登记，管理表单不提供函数选择。首次登记本地别名时，不得占用另一个已安装函数声明的工具名。登记后，单项更新和跨组预览在取得行锁并核对 ETag 后校验原绑定。批量覆盖在事务内对每条待修改工具执行相同检查。更换本地处理器或在本地和外部工具之间切换类型会返回 422。修改函数实现时保留原标识，接入另一个函数时使用新工具名。

登记和运行时都要核对本地输入 Schema 与已安装函数的声明。处理器声明有副作用时，工具及其别名必须设置 `side_effects=true`。首次登记时可给只读处理器加上更保守的副作用标记。登记后读写属性和本地处理器均固定。允许修改标题、说明、注释和示例，字段名、必填项、默认值与取值约束必须匹配。比较 JSON 声明时区分布尔值与数字，工具层按严格 JSON 模式处理日期等类型。代码更新后旧声明若不匹配，预检、发现和调用均判为不可用。时间、计算等基础工具按普通本地工具管理。

插件声明时递归检查嵌套模型，拒绝无法映射到公开字段的参数、同一输入名指向多个字段的别名和不满足约束的静态默认值。工具层在运行时检查动态默认值，不重复调用默认工厂。嵌套模型启用 `validate_default=True` 时，工具层在字段校验前后核对工厂产生的数值，拦截金额舍入及布尔值与整数的互换。对使用常量或枚举的声明，工具层在类型转换前按公开字段和嵌套结构核对原始 JSON，避免把布尔值和数字混用。转换为集合时核对元素数量、布尔和数字类型及元组内位置，拒绝会静默合并或改变类型的输入。

[金融计算处理器](../src/kora_mcp/tools/finance/handlers.py)复用本地校验与执行线程池，通过[输入声明](../src/kora_mcp/tools/finance/contracts.py)检查各层对象和数组。四个入口接收一个 `data` 对象，分别执行估值、市场指标、组合和绩效计算。计算在独立的十进制上下文中进行，结果用 `json_result` 编为 JSON 字符串。缺少部分比较条件时返回 `status=partial`，此时 `isError=false`。非法输入返回 `INVALID_ARGUMENT`，不回显持仓标签和金额。

#### 2.1.1 需要部署配置的基础工具

本地处理器可声明只读的 `configured` 检查。预检、发现和调用都运行该检查，缺少配置只影响对应工具。例如，文档解析需要部署者指定文档根目录，预检只检查目录是否可用，不打开目标文档。网页搜索可按[远程 MCP 接入流程](guides/UPSTREAM.md#远程网页搜索)登记与发布。

批量预检和发现先校验每条路由，再按本地处理器去重并发检查部署条件。每项连同排队最多等待 1 秒，失败、超时或插件自行取消只影响依赖该处理器的条目。调用方取消仍会中止请求。每进程有 8 个独立检查线程，运行和排队合计最多 64 项。跨批次按处理器限制并发，同一处理器最多提交 2 项到线程池，含排队最多 16 项。过期任务出队即跳过，已运行任务在实际退出后释放名额。结果不跨请求缓存。真实调用重新查库并复核，使用工具自己的剩余时间。配置检查名额已满时，预检和发现只隐藏相关工具，真实调用返回 `result.isError=true` 和 `TOOL_UNAVAILABLE`。

[文档解析处理器](../src/kora_mcp/tools/documents/parse.py)从专用目录逐级打开文件，不跟随符号链接。只将已打开的文件描述符和解析参数交给[一次性子进程](../src/kora_mcp/tools/documents/worker.py)，清空子进程环境，设置并发、体积和时间限制。超时或取消时回收进程。

[续读游标](../src/kora_mcp/tools/continuation.py) 通过签名绑定本次调用的公开工具名、来源、工具输入、内容摘要和下一段起点。同一底层处理器的不同别名不能交换游标。请求之间不缓存正文。续读重新校验可见性和来源，再取内容并验证摘要。默认密钥随进程重建而变化。跨副本续读时应共享签名密钥和文档挂载路径。详见 [MCP 契约](guides/MCP.md)。

### 2.2 远程工具的登记与发现

上游服务只需暴露受支持的协议。注册由集成人员或流水线发起，一个稳定服务地址可以提供多个工具，副本由上游负载均衡。工具调用方不能通过业务参数指定端点或选择凭据。

#### 托管 MCP 的连接、发现和发布

入口为「MCP 服务器」或[管理 API](1.5.0/mcp-servers.openapi.yaml)。首次接入时，管理页和 CLI 依次发起多个操作。管理 API 调用方需要自行跟踪测试和发现结果。新服务器通过连接测试后可以启用，实际分派还需完整发现和人工发布。

```mermaid
sequenceDiagram
    autonumber
    participant A as 管理页或 CLI
    participant G as 网关管理 API
    participant D as PostgreSQL 注册库
    participant W as 后台任务执行器
    participant U as 远程 MCP
    A->>G: 提交地址、主认证和可选附加请求头
    G->>D: 保存停用服务器及加密凭据
    A->>G: 发起连接测试
    G->>D: 创建测试任务
    W->>D: 领取任务和租约
    W->>U: 校验目标并测试 MCP 连接
    W->>D: 记录本次测试状态
    alt 测试未通过
        A->>G: 查看任务原因，修正原连接
    else 测试通过
        A->>G: 确认启用服务器
        G->>D: 启用并安排完整发现
        loop 逐页读取
            W->>U: tools/list
            W->>D: 按任务暂存本页声明
        end
        alt 扫描完整且租约有效
            W->>D: 在事务中合并候选和阻断状态
            A->>G: 选择工具，确认公开定义和读写属性
            G->>D: 复核条件并关联工具 UUID
            A->>G: 按需启用工具和分组
        else 扫描失败或任务已失效
            W->>D: 不提交残缺的候选清单
        end
    end
```

**状态分离的原因**　连接测试验证服务器能否响应。完整发现确认工具是否存在及声明是否变化。发布决定客户端能看到的公开定义。启停决定是否允许使用这条映射。[发现任务](../src/kora_mcp_store/upstreams/jobs.py)按页暂存并在完成时合并，避免将未读取的后续页误判为工具下架。即使清单未改变，服务器停用或认证阻断也会影响实际调用。

| 发现项状态 | 含义 | 能否分派 |
| --- | --- | --- |
| `new` | 新发现，尚未绑定工具 | 不能，需人工发布 |
| `current` | 已绑定且当前声明已确认 | 还要通过开关、服务器状态、只读属性、连接与范围检查 |
| `changed` | 已发布工具的上游声明发生变化 | 不能，需对比并确认 |
| `missing` | 完整发现中已找不到原工具 | 不能，保留原绑定供排查 |
| `review` | 条目需要复核，例如缺失后重新出现 | 不能，重新发现本身不会批准变化 |

**凭据与目标**　主凭据和附加请求头值随服务器一起加密。管理页可查看附加头名称，不能回读值。[请求头校验](../src/kora_mcp/adapters/mcp/headers.py)阻止覆盖认证、路由和传输控制头。附加头仅在目标 MCP 端点使用。浏览器授权和刷新复用同一服务器的授权范围，交换令牌时不带这些附加头。详见[OAuth 和刷新时序](guides/UPSTREAM.md#6-请求和存储边界)。

**超时继承**　新发布的托管工具默认设置 `inherit_timeout=true`。修改服务器超时时，同一事务更新所有跟随项的 `timeout_ms`。单项覆盖后按工具自身的值执行，可以高于服务器默认值。调用时使用本次读取的配置，避免把同一工具的超时重复取最小值。

#### 数据与结果契约

**数字处理。** [JSON 编解码](../src/kora_mcp/core/numbers.py)从原始数字文本构建整数或 `Decimal`。配置、注册库 JSONB、条件确认摘要、管理响应和业务报文共用该实现。YAML 和 OpenAPI 识别相同的十进制指数写法，带引号的数值保持字符串类型。比较声明时按十进制数值判断相等，布尔值单独处理。配置数值的展开范围见[管理接口](guides/ADMIN.md)。

[Schema 校验器](../src/kora_mcp/core/schema.py)用于本地工具、数据库筛选和最终输出。`multipleOf` 先拆出十进制系数与指数，再以整数取余判断，避免先求商再判断整数。对极大指数使用模幂，避免按指数展开。嵌套引用继续使用相同规则。

[本地字段处理](../src/kora_mcp/local/fields.py)保留插件声明的 `Decimal` 约束。参数含小数时，网关传递已按十进制解析的副本，在副本中适配枚举、日期与 UUID 联合类型、元组、字典键等 JSON 类型，由 Pydantic 校验一次。这样联合类型和动态字段中的小数也能以 `Decimal` 进入插件校验器。转换后按原始 JSON 键、别名、根模型与数据类字段逐层核对。字符串转为 `Decimal` 时，将原始十进制文本与实际参数值对比，发现有损转换时阻止业务函数执行。普通字符串和订单号保持原样。本地插件的输入声明、默认值、约束与 JSON 编码器均拒绝 `float`。工具返回类型统一为 `str`。加载时核对静态默认值与校验后的数值。运行时在 Pydantic 转换前检查工厂返回的原值，再核对交给业务函数的参数。详见[本地插件数值契约](guides/MCP.md)。

**业务结果。** [本地工具编码器](../src/kora_mcp/local/results.py)将各层的 `Decimal` 转为字符串，保留尾零，极小值可用指数形式表示。整数、布尔值和空值保持原类型。计算器按指定小数位格式化，业务库的 `numeric` 在查询中转为文本。配置、Schema 和请求报文使用独立的 JSON 编码路径，数值约束仍是 JSON 数字。

MCP SDK 负责会话、消息类型和协议校验。网关在最终响应大小检查前恢复 `tools/list` 的精确数字。对返回 JSON 对象的 `tools/call`，协议层复用校验过的原文写入 `structuredContent`，避免小数在 SDK 中被改成字符串。[远程适配器](../src/kora_mcp/adapters/mcp/wire.py)用当前请求的原始参数构造正文，并从已限长的 JSON 或 SSE 响应中按请求 ID 读取精确结果。每个上游会话只保留当前一条响应。网关不会重复调用或缓存工具列表。登记前逐项检查工具声明，无法无损保存的声明会在预览中报告。

| 上游 | 登记与确认 |
| --- | --- |
| 原生 MCP | 从[服务器管理](guides/UPSTREAM.md)接入。保存服务器与凭据后异步发现，选择候选项并发布。公开名与上游原名独立 |
| HTTP API | 配置固定的请求路径、方法、业务请求头、字段与结果映射。支持从 OpenAPI 3.0/3.1 选择操作生成配置 |
| PostgreSQL 业务数据库 | 登记只读连接引用、允许的查询模板、参数和最大行数，限制可访问的数据范围 |

#### 存量环境引用来源的临时预览

以下限制只用于旧的来源预览接口。新接入的托管 MCP 直接分页查询上次完整发现的候选项。旧来源每次预览使用一个临时会话，最长 30 秒，最多扫描 32 个上游页、8192 条声明和 8 MiB 的累计候选数据。单页还受 `MCP_MAX_RESPONSE_BYTES` 限制。管理端每页默认 50 条，最多 200 条。筛选后可能返回空页，仍须根据 `next_cursor` 判断是否结束。

上游分页游标可能只在原会话有效。管理端续页时，网关新建会话，从头重读到目标页，校验已读部分的摘要并检测游标循环和重名。游标绑定来源、ETag 与筛选条件，不把上游游标交给浏览器。上游清单变化后需从首页重新预览。预览不写库，保存所选工具时还须校验来源 ETag。

使用旧来源的已登记远程工具支持[核对声明更新](../src/kora_mcp_server/api/static/mcp-refresh.js)。管理页按需读取一条当前定义，比较描述、输入和输出声明。只有操作者勾选的差异才随整条配置提交，网关复核工具与来源条件后原位更新。

**图 9　从 HTTP、数据库或存量 MCP 来源预览到逐项登记**

```mermaid
flowchart TB
    start["管理页 · 选定已登记来源和分组"] --> http["HTTP 来源<br/>内联 OpenAPI 3.0 / 3.1"]
    start --> pg["PostgreSQL 来源<br/>只读查询目录"]
    start --> mcp["存量 MCP 来源<br/>分页 tools/list"]
    http --> ops["本地解析引用和字段映射<br/>不访问文档中的服务器"]
    ops --> preview["逐项核对候选<br/>名称 · 分组 · 输入输出 · 副作用"]
    pg --> cols["读取获批列的类型与可用性<br/>按查询标识生成草稿"]
    cols --> preview
    mcp --> names["保留上游原名<br/>指定网关公开名"]
    names --> preview
    preview --> check{"管理员确认当前项？"}
    check -->|否| stop["取消或调整草稿<br/>注册库保持不变"]
    check -->|是| lock["带工具与来源条件提交 PUT<br/>跨组更新另附移动确认"]
    lock --> ok{"条件仍成立？"}
    ok -->|否| retry["拒绝覆盖<br/>刷新后重新核对"]
    ok -->|是| saved["写入单条当前定义<br/>核对后单独启用"]
    classDef view fill:#e2f1ff,stroke:#2670b6,color:#103d61
    classDef savedState fill:#dcf5ef,stroke:#168472,color:#075346
    classDef hold fill:#fff4df,stroke:#b07723,color:#774910
    class http,pg,mcp,preview,lock view
    class saved savedState
    class stop,retry hold
```

三类入口共用当前工具表、来源条件和跨组确认。选择后产生的草稿可以修改。未确认的操作、文档中的其他地址和被移除的上游条目都不会改写已登记的路由。

**OpenAPI 预览。** [管理接口](../src/kora_mcp_server/api/integrations.py)读取内联文档，[转换模块](../src/kora_mcp/openapi/convert.py)将所选操作转成普通 HTTP 工具。请求内计算候选名称和重名情况，展开当前页的 Schema。为核实跨页重名，额外转换最多 200 个同名操作。无效操作不会挤占可登记的名称。注册库只读该页涉及的分组和工具，返回变化字段与条件令牌。发布后，调用路径无需原始 OpenAPI 文档。

**查询目录。** 业务库的表、列和匹配规则保存在部署方的 `MCP_DATABASE_BINDINGS` 中。目录访问通过独立连接读取配置范围内的列权限和类型，不读取业务数据。工具表保存查询标识、参数映射、行数上限和[查询范围摘要](../src/kora_mcp/adapters/database/approval.py)。来源条件覆盖整个查询目录，实际调用只核对本工具已确认的查询。表、列、筛选条件或限制变化时，旧草稿失效，受影响工具暂停服务。管理员重新读取工具和来源条件后仍可单独停用。精确小数按十进制字符串绑定并返回，不读取浮点列。

**图 10　只读库存查询的预检与调用**

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent
    participant G as 网关
    participant R as 注册库
    participant B as 只读业务库
    A->>G: 提交 inventory_by_sku 的 UUID 进行批查
    G->>R: 按 UUID 查当前工具、分组与来源
    R-->>G: 工具与来源引用
    G->>G: 核对查询摘要、参数映射和限制
    G-->>A: 有效性与公开定义
    Note over G,B: 预检不连接业务库
    A->>G: tools/call · inventory_by_sku 和 sku=A
    G->>R: 按公开名重查当前启停、查询摘要和路由
    R-->>G: 返回后立即释放注册库连接
    alt 路由有效，查询摘要和参数均匹配
        G->>B: 独立连接 · 只读事务 · 设置超时
        G->>B: 锁定表结构并核对获准列及类型
        G->>B: 参数化 SELECT · 精确小数绑定原文
        B-->>G: 返回上限加一行 · 精确小数转文本
        G->>G: 关闭连接，检查字节上限及输出声明
        G-->>A: columns · rows · row_count · truncated
    else 已停用、绑定失效或缺少筛选参数
        G-->>A: 返回不可用或参数错误
    end
```

注册库连接先释放，业务库查询在自己的只读事务内完成。每个网关进程最多同时打开 8 个业务库连接，单来源最多 2 个。目录和查询共用限制。超出限制时立即返回繁忙。业务调用同时受工具和来源超时限制，先到的期限生效。连接与查询实现见[连接管理](../src/kora_mcp/adapters/database/connection.py)、[执行器](../src/kora_mcp/adapters/database/query.py)。

#### 2.2.1 部署者批准的来源

普通 HTTP 与存量环境绑定来源使用 `MCP_SOURCE_BINDINGS`。新建托管 MCP 使用 `MCP_UPSTREAM_TARGETS` 和服务器凭据，详见[配置参考](guides/CONFIGURATION.md)。下例仅展示环境引用的 JSON 格式。键是数据库中的 `source_key`，值固定该来源的协议、端点环境变量和可选令牌环境变量。以下配置给订单服务单独的 Bearer 凭据，存量物流来源示例展示无凭据的旧格式，不能用于新建托管 MCP 或直接启用匿名路由。

```json
{
  "orders_api": {"kind":"http","endpoint_ref":"env:ORDERS_URL","secret_ref":"env:ORDERS_TOKEN"},
  "shipping_mcp": {"kind":"mcp","endpoint_ref":"env:SHIPPING_URL","secret_ref":null}
}
```

订单来源登记时必须使用相同的 `secret_ref`，同时在登记和执行环境注入 `ORDERS_URL` 与 `ORDERS_TOKEN`。携带凭据时强制使用 HTTPS。端点不得内含用户信息、查询或片段。网关与数据库自身变量（如 `MCP_TOKEN`、`PGPASSWORD`、`POSTGRES_PASSWORD`）不能用于上游。来源保存、可用性检查、远程预览及执行均核对完整绑定，管理员不能任意组合已批准的端点和其他来源的令牌。

旧配置 `MCP_SOURCE_REFS` 仅兼容无凭据端点的变量名。有显式绑定的来源优先按完整绑定检查。无凭据来源可先登记缺失的地址引用，引用获准且地址有效后才可执行。撤销绑定时旧的带凭据记录立即失去调用条件，仍可关闭所关联工具或提交新的合规来源。变更部署环境后需让相关实例加载新环境。

## 3. 数据模型和查询成本

### 3.1 核心表只保存当前值

| 表 | 主键 | 作用 |
| --- | --- | --- |
| `tool_group` | `group_name` | 保存一个组的开关。关闭后组下的业务工具统一不可见 |
| `tool_source` | `source_key` | 外部调用方式、端点和密钥引用、来源选项。同一来源可以被多个工具引用 |
| `tool` | `name` | 工具说明、Schema、所属组、开关、超时、执行类型和目标。一个名字只能对应一条记录 |

托管 MCP 还通过 `tool_source.server_id` 关联服务器，通过 `mcp_item.tool_id` 关联已发布工具 UUID。加密凭据、运行状态和分页暂存独立保存。表关系见[注册库设计](guides/DATABASE.md#托管-mcp-的存储边界)。

工具名全局唯一，大小写敏感，由 1–64 个英文字母、数字、下划线或连字符组成。**不提供工具版本管理。** 调用按公开名精确查询当前工具，不解析名称后缀，不接受选版参数，不保留可恢复的历史定义。数据库上的主键和查询索引由 PostgreSQL 管理。协议握手中的 `protocolVersion` 仅用于双方协商通信协议。

### 3.2 管理页查询、Agent 初始化与实际执行

控制台用 `include_total=true` 请求筛选后的总数。在一次可重复读事务内，先对不含游标的同一筛选条件计数，再按游标取当前页。只返回当前页的记录。工具状态筛选按 `tool.enabled`，不混入分组开关、凭据状态或读写属性。当前页由浏览器维护，页数按总数和页长计算。发生自动缩页时保留已访问各页的实际边界。

| 谁在什么时候请求 | 接口 | 读取范围 |
| --- | --- | --- |
| 管理页面浏览工具 | `GET /admin/v1/tools?limit=50` | 按稳定名称排序，用 `next_cursor` 翻页。每页最多 200 项。列表含停用项，配置详情按工具 UUID 另查 |
| Agent 启动时校验所选清单 | `POST /agent/v1/tools/resolve` | 每批 1 至 50 个不同 UUID，一次集合查询，按输入顺序返回各项状态 |
| Kora 挂载工具 | `POST /mcp` 的 `tools/list` | 按网关扩展头 `X-MCP-Tool-Names` 选取定义，返回其中当前有效的只读项 |
| Agent 执行任务 | `POST /mcp` 的 `tools/call` | 按公开名查当前路由并核对只读属性，重新检查可见性，通过后才分派 |
| 集成人员登记上游 | 远程发现或导入预览 | 仅在登记或主动刷新时分批读取指定上游，和 Agent 初始化无关 |

**例子。** 订单 Agent 配置了必选工具 `calculator`、`query_order` 和可选工具 `missing_tool`。即使库里有十万个工具，Agent 也只提交这三个 UUID。网关返回三项校验结果，前两项带说明和输入 Schema，第三项标记为不可用。应用可继续启动并只挂载前两个工具。若缺少的是必选的订单查询，建议中止相关工作流，并在应用配置中指出缺失名称。

### 3.3 批量校验不触发业务执行

1. **读取工具 UUID。** [批查接口](api/resolve.openapi.yaml)与 `/mcp` 共用客户端认证。正文只接受 `ids` 数组，不接收业务参数。
2. **按 ID 检查。** 使用参数化集合查询筛选当前定义，核对工具、分组及路由配置。写入工具也会携带读写属性返回。见[批量查询 SQL](guides/DATABASE.md)。
3. **保留每个请求位置。** 可用项返回公开定义，未知、停用、无权和缺少必要绑定等情形统一返回 `valid=false` 和 `TOOL_UNAVAILABLE`，不泄露内部信息。整批校验完成时 HTTP 200，`all_valid` 表示全部可用。数据库或必要策略不可用时返回 503，不能把系统故障解释成清单全部失效。
4. **业务执行次数为零。** 这一步不接收 `arguments`，不调用本地函数，不访问业务数据库和上游，也不生成业务调用记录。有效只表示当前配置可用，不能保证远程服务在线或之后的调用成功。真实任务仍逐次执行 `tools/call`。

**规模与边界。** 预检按已选 UUID 查询，发现按名称清单查询。超过 50 项时应用分批提交并合并结果，再判断必选项是否可用。切分 MCP 发现连接时使用独立的 `MCPServerSpec.name`，防止不同清单复用同一会话。管理列表另用游标分页，无需为 Agent 遍历管理页。

| 检查位置 | 当前上限与超限处理 |
| --- | --- |
| 请求入口、配置文件 | 每份请求正文及 YAML 文件各限 1 MiB。拒绝重复 JSON 键和非有限数值 |
| 工具声明 | 单项配置的紧凑 JSON 在补齐默认值前后都不得超过 64 KiB，计入 JSONB 展开指数增加的字节。输入和可选的输出 Schema 必须声明对象类型，引用必须在文档内可解析，允许合法递归定义 |
| 批量查询与按名称执行 | PostgreSQL 流式逐行读取，解析前累计 UTF-8 字节数。上限为 `MCP_MAX_RESPONSE_BYTES` 加 64 KiB，给路由字段留出空间。执行查询省去工具描述，远程输入 Schema 仅在只有对象类型和可选文字说明时省略。单条声明无法解码时跳过该工具，已读字节仍计入总额 |
| 管理列表 | 流式读取一页，分别核对累计数据量和含签名游标的完整响应。任一超过 `MCP_MAX_RESPONSE_BYTES` 时返回 413。来源环境变量名最多 128 个字符 |
| Agent 批量检查、MCP 成功响应 | `MCP_MAX_RESPONSE_BYTES` 默认 1 MiB。MCP 按含真实请求 ID、结构化数据及 JSON 文本的完整响应计量。预检超限返回 413，发现返回 `-32001`，调用结果超限返回 `OUTPUT_INVALID` |
| 上游响应 | `MCP_MAX_RESPONSE_BYTES` 同时限制每个上游响应，拒绝压缩和重定向。流式读取累计超限即停止 |
| HTTP 出站映射 | `MCP_MAX_OUTBOUND_BYTES` 默认 1 MiB。计算编码后完整 URL、映射的业务请求头与 JSON 请求体的总字节数，每个重复映射单独计入。超限返回 `INVALID_ARGUMENT`，不会发起 HTTP 请求 |
| 来源或分组变更影响范围 | 一次最多核对 4096 个关联的启用工具，也受查询累计字节数限制。超限时返回 413，应分批停用工具或拆分变更后重新预览 |

## 4. 请求流程与时序

### 4.1 发现与调用的可见性和校验边界

**图 3　业务工具的可见性查询和分派**

```mermaid
flowchart TB
    req["检查入口身份与请求外层"] --> who{"访问目的"}
    who -->|管理页面| admin["检查管理权限<br/>按游标读取一页摘要"]
    admin --> detail["需要时按 UUID 读取详情"]
    who -->|Agent 初始化| check["resolve<br/>读取请求中的 UUID 数组"]
    who -->|MCP 工具发现| list["tools/list<br/>按名称清单发现，缺省为空"]
    check --> lookup["按清单批量查库<br/>检查分组、启停和路由"]
    list --> lookup
    lookup --> output{"响应类型"}
    output -->|批量校验| status["保持输入顺序<br/>逐项报告有效性"]
    output -->|MCP 发现| tools["只返回选中且可用的只读工具"]
    who -->|MCP 调用| invokeNode["tools/call<br/>读取公开名和参数外层"]
    invokeNode --> callQuery["按公开名查当前路由<br/>核对范围、开关及只读属性"]
    callQuery --> allowed{"允许执行？"}
    allowed -->|否| no["拒绝 · 不分派"]
    allowed -->|是| target["进入工具层<br/>校验业务字段后执行"]
    target --> result["返回结果或脱敏错误<br/>记录一次终态"]
    classDef ok fill:#ddf5eb,stroke:#168472,color:#075346
    classDef deny fill:#fff0eb,stroke:#c96438,color:#8b3614
    class status,tools,result ok
    class no deny
```

初始化、ping 和通知由协议层处理。入口层校验客户端或管理令牌。按客户端隔离工具的独立授权模块属于第四阶段规划。

| 检查 | Agent 校验和 `tools/list` | `tools/call` |
| --- | --- | --- |
| 协议外层 | 从请求体或 MCP 请求头读取名称清单，检查可选分组 | 核对 JSON-RPC、方法、`params.name` 和可省略的 `arguments` 对象 |
| 业务工具可见性 | 在已选名称中只为当前组与工具均已启用的项提供定义 | 即使客户端保留旧名称也要重新查库。查不到可用记录时不得执行 |
| 工具声明 | 按选中名称核对输入与输出 Schema、文档内引用和本地副作用标记，逐项隔离异常 | 使用相同的声明校验。失效的工具在访问业务上游前返回 `TOOL_UNAVAILABLE` |
| 四期权限 | 按工具与组授权的并集过滤，客户专属来源还须检查有效绑定 | 先认证，再以同一套可见性条件查询。无权、未登记、停用和缺少必需绑定统一返回不可用 |
| 输入与结果 | 预检逐项报告有效性，MCP 发现只给出有效项的公开说明和 Schema | 工具层校验业务字段。网关处理结果格式、超时和错误脱敏 |

**示例。** `arguments: []` 违反外层约定，网关返回 `-32602`，不分派。`arguments: {}` 的外层合法。若调用 `shipping_lookup`，远程 MCP 工具收到一次请求并报告缺少订单号。若调用 `query_order`，HTTP 工具适配器无法构造路径，直接返回工具错误，订单服务收到零次请求。若调用 `calculator`，本地处理器提示缺少表达式。这三种业务参数错误均不执行业务动作。

单个上游临时断连时，选中的已登记工具仍可能通过校验。实际调用返回工具错误，其他来源和本地工具继续工作。网关数据库不可读时无法判断当前启停与权限，应停止业务分派。

### 4.2 Kora 初始化、发现和调用

**图 4　Agent 校验必选和可选工具，Kora 按清单挂载并调用**

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent 应用
    participant B as Kora MCPBridge
    participant G as kora-mcp 网关
    participant D as PostgreSQL
    A->>G: POST /agent/v1/tools/resolve · 预选 UUID
    G->>D: 查询指定 UUID 并核对当前状态
    D-->>G: 仅返回满足条件的已选记录
    G->>G: 检查路由并按请求顺序补齐无效项
    G-->>A: all_valid 与逐项结果
    Note over A,G: 校验不执行业务工具，不探测上游
    alt 缺少必选工具
        A->>A: 提示缺失名称，停止相关初始化
    else 必选项可用
        A->>B: 挂载通过检查的只读工具和公开名
        B->>G: initialize
        G-->>B: 协议和工具能力
        B->>G: notifications/initialized
        G-->>B: HTTP 202
        B->>G: tools/list · X-MCP-Tool-Names
        G->>D: 只复查清单中的名称
        D-->>G: 当前有效工具定义
        G-->>B: 返回所选有效项
        B-->>A: 生成工具代理
        A->>A: 核对实际挂载的必选项
    end
    opt 初始化成功且任务需要计算
        A->>B: 调用 calculator
        B->>G: tools/call · calculator 和业务参数
        G->>D: 按公开名查询并核对只读属性和路由
        D-->>G: 可用路由或无匹配
        G-->>B: 允许时返回计算结果，否则拒绝
        B-->>A: 文本结果或错误
    end
```

初始清单由 Agent 应用持有。HTTP 批量校验由应用在配置 Kora 前发起。`.with_mcp()` 本身不会自动调用该扩展接口。

**Kora 如何只挂载已选工具。** 当前桥接层使用一次 `list_tools()` 生成代理，不能直接用批量校验结果代替这次发现。应用把有效名称放到 `MCPServerSpec.headers`，例如 `X-MCP-Tool-Names: calculator,query_order`。网关发现时只读这些名称并复查状态，未指定清单时返回空列表。没有有效业务工具的应用可以跳过相应连接。清单只表达本次选择，不能授予权限。

- 预检和 MCP 发现是两次独立查询，两次之间工具可能被停用。初始化完成后还需比对实际挂载的名称与必选清单，不能把发现失败当成初始化成功。
- Kora 的 `tool_prefix` 只改变 Agent 看到的本地名称，发给网关的仍是发现时的公开名。客户端重新发现可以更新说明，但不能凭旧说明绕过停用或撤权。
- Kora 从 `content[0].text` 读取工具返回的 JSON 字符串，解析一次即可。对象结果同时提供 `structuredContent`。
- 未知或不可见工具返回 JSON-RPC 错误，Kora 可能清理连接。已分派工具的参数错误、执行异常或超时使用 `isError=true`。验收应检查具体工具名和 Schema。详见 [MCP 报文与错误示例](guides/MCP.md)。

### 4.3 远程调用

**图 5　按公开名查找物流工具并调用远程 MCP 服务**

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 客户端
    participant G as MCP 网关
    participant D as PostgreSQL
    participant U as 远程物流 MCP
    C->>G: tools/call · shipping_lookup 和业务参数
    G->>G: 校验入口凭据、请求外层和名称范围
    G->>D: 按公开名查工具、分组、服务器及绑定状态
    alt 不可见
        D-->>G: 无可用记录
        G-->>C: -32602 · 不请求上游
    else 允许
        D-->>G: shipping_mcp · 原名 lookup
        G->>G: 释放数据库连接，解析上游凭据
        G->>U: 携带该服务器的认证初始化会话
        U-->>G: 上游就绪
        G->>U: tools/call · lookup 和业务参数
        U->>U: 校验订单号
        alt 参数无效
            U-->>G: 工具错误 · 未查询物流
            G-->>C: isError=true
        else 成功
            U-->>G: 物流信息
            G-->>C: 文本和结构化结果
        else 超时
            G->>U: 尝试取消本次调用
            G-->>C: TIMEOUT · 忽略迟到结果
        end
    end
```

例中 `shipping_lookup` 和 `stock_lookup` 可分别指向两个都叫 `lookup` 的上游工具。网关通过已登记的 `source_key` 与 `target.remote_name` 区分来源，不从名称猜测目标地址。

1. 在短查询中取出本次所需的路由、目标和允许的凭据引用。查库结束后先释放连接，再执行业务操作。登记库不持有跨服务事务。
2. 对 MCP 目标独立协商通信协议，发送登记的原名和原始参数对象。对普通 HTTP 目标使用固定方法和路径映射，分别编码参数。客户端令牌不能转发给上游。
3. 每次执行建立独立 HTTP 客户端。托管 MCP 从服务器凭据中解析主认证和可选附加请求头。普通 HTTP 与存量环境来源按第 2.2.1 节注入凭据。调用完成后释放连接，不跟随重定向，不自动重放请求。

## 5. 模块与执行约束

### 5.1 模块接口

`src/` 下按职责分为四个包，箭头表示 Python 包之间的依赖方向。

```mermaid
flowchart TD
    C["kora_mcp_cli · 命令入口"] --> S["kora_mcp_server · HTTP、MCP 与后台任务"]
    C --> R["kora_mcp_store · 注册库与事务"]
    S --> R
    S --> T["kora_mcp · 工具、执行适配与配置"]
    R --> T
    C --> T
```

[后台任务](../src/kora_mcp_server/workers.py)负责调度、续租和取消。[任务存储](../src/kora_mcp_store/upstreams/jobs.py)处理认领、分批暂存和提交。[上游客户端](../src/kora_mcp/adapters/mcp/client.py)负责远端会话和分页。等待远端响应时不占用注册库事务。执行适配器通过调用方传入的接口读取当前路由，不依赖具体存储实现。

[服务入口](../src/kora_mcp_cli/__main__.py) 调用 [app](../src/kora_mcp_server/app.py) 组装路由并管理服务生命周期。API 层处理协议与请求，注册库读写工具定义，适配器选择执行目标。内置工具和扩展插件共用本地处理器接口。目录及测试命令见[开发指南](guides/DEVELOPMENT.md)。

| 模块 | 主要入口 | 约束 |
| --- | --- | --- |
| [transport](../src/kora_mcp_server/api/transport.py) | `Ingress`、`ProtectedAPI` | 校验 Host 和 Origin，按实际匹配路由选择部署凭据。校验请求大小、名称清单与 MCP 调用外层，核对最终响应大小 |
| [config](../src/kora_mcp/core/config.py) | `validate_config`、`resolve_source` | 校验工具声明、受信来源绑定及环境引用 |
| [protocol](../src/kora_mcp_server/api/protocol.py)、[identity](../src/kora_mcp_server/api/identity.py) | 发现、批查、执行 | 按 UUID 批查，调用时按公开名查路由并核对只读属性 |
| [auth](../src/kora_mcp_server/api/auth.py)、[public_catalog](../src/kora_mcp_server/api/public_catalog.py) | 入口认证和目录 | 客户端凭据用于公开目录、全局启停、批查和 MCP。管理凭据用于完整配置、上游和发布。二者独立配置，均不改变工具协议 |
| [本地处理器](../src/kora_mcp/local/__init__.py) | [注册与插件加载](../src/kora_mcp/local/registry.py)、[参数声明](../src/kora_mcp/local/arguments.py)、[数值核对](../src/kora_mcp/local/numeric.py)、[执行](../src/kora_mcp/local/execution.py) | 从可信模块取得声明，生成输入 Schema，在工作线程内校验并执行本地函数 |
| [内置工具](../src/kora_mcp/tools/__init__.py) | [计算](../src/kora_mcp/tools/calculator.py)、[时间](../src/kora_mcp/tools/time.py)、[文档解析](../src/kora_mcp/tools/documents/parse.py)、[金融计算](../src/kora_mcp/tools/finance/handlers.py) | 通过本地声明登记 |
| [调度](../src/kora_mcp/adapters/dispatch.py) | `available_routes`、`execute` | 配置检查不探测上游。实际调用只选择一个目标，由[输出模块](../src/kora_mcp/adapters/output.py)校验结果 |
| [HTTP 适配器](../src/kora_mcp/adapters/http.py)、[已有环境绑定 MCP](../src/kora_mcp/adapters/mcp/legacy.py) | `invoke`、`discovery_session` | 使用共用的[出站连接](../src/kora_mcp/adapters/outbound.py)处理来源绑定和响应限制。远程 MCP 预览在一次会话内读取多页 |
| [托管 MCP 调用](../src/kora_mcp/adapters/mcp/managed.py)、[连接策略](../src/kora_mcp/adapters/mcp/security.py) | `execute`、`Exchange` | 调用前复核数据库中的路由和凭据状态，按[托管路由准入条件](1.5.0/DESIGN.md#51-托管路由的准入条件)处理不可用来源 |
| [业务数据库](../src/kora_mcp/adapters/database/declarations.py) | [查询确认](../src/kora_mcp/adapters/database/approval.py)、[目录](../src/kora_mcp/adapters/database/catalog.py)、[执行](../src/kora_mcp/adapters/database/query.py) | 预检只检查声明和部署绑定。业务库连接仅用于列信息查询和实际执行。[时间参数](../src/kora_mcp/adapters/database/temporal.py)按 UTC 规范化并检查列精度 |
| [registration](../src/kora_mcp_store/registration.py) | `Registration` | 汇总单项保存、批量导入、启动补录与本地发现的登记结果，区分预览、提交及整批失败 |
| [store](../src/kora_mcp_store/store.py)、[records](../src/kora_mcp_store/records.py) | `Store.resolve`、`resolve_ids`、`page`、`put` | 管理连接池和事务，负责注册记录读写、管理分页和引用加锁，见[查询示例](guides/DATABASE.md) |
| [批量登记](../src/kora_mcp_store/imports.py)、[变更条件](../src/kora_mcp_store/conditions.py) | `RegistryImporter.import_config`、`discover` | 启动补录、文件导入和本地发现共用批量事务。预览和提交按相同规则计算影响范围 |
| [deployment](../src/kora_mcp_store/deployment.py) | `init_db`、`verify_registry`、`provision_runtime` | 只在迁移任务中检查表和触发器，按列授予常驻进程所需权限 |
| [cli](../src/kora_mcp_cli/main.py)、[admin](../src/kora_mcp_server/api/admin.py) | `init-db`、`discover`、`import` 及管理 API | 复用配置校验和存储逻辑。预览与提交分开 |
| 独立认证与审计（第四期） | 身份解析、权限过滤、操作审计 | 由服务端确定操作者及客户范围，禁止保存参数和结果正文 |

请求携带服务端生成的 `request_id` 和本次组及工具选择。路由只在本次调用期间使用，不跨请求保存。

**SDK 接入注意事项。** 对项目固定的 Python SDK 1.30.0 源码检查表明，低层的 `list_tools` 装饰器会保留工具定义，`call_tool` 的包装逻辑也可能为未命中的名称重新取列表。仅关闭输入 Schema 校验不能解决这个问题。网关使用独立的低层请求处理器直接分派列表与调用，绕开默认工具缓存和隐式全量发现，保留外层协议检查。上游适配器直接发送 `tools/call`，避免额外执行 `tools/list`。用测试验证调用一个从未发现过的合法名称只触发目标查询，反复更换预选清单不会让 SDK 长期积累工具定义。

### 5.2 执行与失败处理

- **本地工具。** 每进程最多 8 个工作线程。同步和异步函数在同一线程池中校验输入和执行，自行返回 JSON 字符串。注册时拒绝显式声明的其他返回类型，执行后检查实际类型。异步调用各自使用独立事件循环，插件不得复用绑定到其他循环的会话。线程繁忙时立即返回 `TOOL_UNAVAILABLE`。该机制仅适用于可信代码。CPU 密集或需要强制终止的任务宜独立部署。
- **外部工具。** 适配器检查端点和映射。每个适配器向调度层返回 JSON 字符串。HTTP 未配置字段投影时保留响应原文，需要投影时仅编码选中字段。远程 MCP 适配器复用单个 JSON 文本块，有冲突时以结构化内容为准，普通文本封装为 `{"text":"…"}`。业务数据库适配器使用独立的只读连接，按获批列和必填条件生成参数化查询，在返回前编码结果。
- **结果校验。** 每进程另设 8 个工作线程处理响应解析、校验和结果构造，繁忙时返回 `TOOL_UNAVAILABLE`。[结果校验](../src/kora_mcp/adapters/output.py)检查字符串的 UTF-8 字节数和 JSON 格式，拒绝重复键及非有限数值。本地工具输出含未加引号的小数或科学计数法数值时返回 `OUTPUT_INVALID`。HTTP 和远程 MCP 依照输出 Schema 校验字段类型。解析出的值仅用于检查，返回文本保持原样。逐层检查可见字段、键名和发现元数据，包含当前上游令牌原文时拒绝返回。声明 `output_schema` 时，校验适配后的对象是否符合 JSON Schema 2020-12，禁用外部引用解析。结果不符或超限时返回 `OUTPUT_INVALID`。
- **时限。** 注册库查询与执行分别限时。路由查询完成后，路由校验、部署检查、建连、执行和结果处理共用 `timeout_ms`。构造结果后及 SDK 完成最终 JSON-RPC 编码后均复核单调时钟，超时成功响应替换为 `TIMEOUT`。异步函数支持协作取消，已运行的同步函数无法强制中断。超时后丢弃迟到结果，工作线程实际退出前仍占用名额。外部写入状态未知时禁止自动重试。
- **统计。** 能识别的 `tools/call` 在分派前被拒绝记 `rejected`。进入适配器后只记 `success`、`error` 或 `timeout` 之一。工具校验业务字段失败计 `error`。前三期使用脱敏日志，按请求标识记录方法、工具、终态、失败类别、HTTP 状态和耗时。若 `arguments` 外层错误，日志保留格式合法的工具名。非法名称使用固定占位符，日志不记录参数正文。挂载时限制网关请求内的 HTTPX 和 MCP 传输日志，宿主自身的访问日志由部署者单独控制。第四期增加可查询的调用记录和审计。

## 6. 修改当前记录与独立鉴权

### 6.1 提交即生效

**图 6　修改一条工具记录，冲突时保留当前值**

```mermaid
sequenceDiagram
    autonumber
    participant A as 管理员
    participant M as 网关管理 API
    participant D as PostgreSQL
    participant G as MCP 请求处理
    alt 列表启停
        A->>M: GET /tools · 按页浏览
        M->>D: 同时读取工具和来源条件
        D-->>M: 摘要、工具及来源令牌
        M-->>A: 展示工具列表，保留各行条件
        A->>M: PATCH · 原行条件和 enabled
    else 保存完整配置
        A->>M: GET /tools/{id}
        M->>D: 同时读取工具与来源
        D-->>M: 配置、端点引用和两项条件
        M-->>A: 当前配置、工具和来源 ETag
        opt 移入另一分组
            A->>M: POST …/move-preview · 两项条件
            M->>D: 核对工具、两组和来源
            D-->>M: 分组开关和写入条件
            M-->>A: 恢复可见的工具和 move_token
            Note over A,M: 取消即结束，确认后在 PUT 携带 X-Move-Token
        end
        A->>M: PUT · 工具与来源条件、完整配置
    end
    M->>D: 事务内锁定依赖和工具，复核条件
    alt 写入条件已失效
        D-->>M: 回滚，保留当前配置
        M-->>A: HTTP 412 · 刷新核对，不自动重试
    else 条件匹配
        D->>D: 原位更新，更换写入令牌并提交
        D-->>M: 当前记录与新令牌
        M-->>A: HTTP 200 · 修改完成
    end
    G->>D: 后续调用按公开名查询
    D-->>G: 当前有效的唯一工具定义
```

当前管理接口与本地命令复用校验和数据库写入逻辑。第四期增加身份及审计。

1. 创建时要求名称不存在。修改已有记录时先读当前配置，校验组、类型、来源、映射、处理器和允许的凭据引用。预览外部工具的网络操作在写事务之外完成。
2. 新增工具使用 `POST /tools`，分组和来源首次创建使用 `If-None-Match: *`。更新时使用 `If-Match`。数据库只保存当前行的随机 `write_token`，写入成功时自动替换。它只防止并发覆盖，不参与发现、执行或工具选择。条件失效时重新读取后再决定修改内容。
   - 单独启停通过 `PATCH /admin/v1/tools/{id}`，只更新开关。列表同一次查询得到工具和远程来源的写入条件，管理页直接提交所见条件。条件过期返回 412，刷新核对后再操作。启用前校验库中声明，停用不依赖处理器仍然可用。
   - 单项跨组保存先通过 `POST /admin/v1/tools/{id}/move-preview` 预览两组开关和恢复可见的工具，确认后随 PUT 提交 `X-Move-Token`。与批量导入按相同顺序锁定相关来源、两组和工具，在事务内核对目标配置及写入条件。接口示例见[管理接口](guides/ADMIN.md)。
3. 管理接口保存 HTTP、远程 MCP 或数据库工具时，随 `If-Source-Match` 提交预览或读取时的来源 ETag。修改有启用工具引用的来源前，使用 `GET /admin/v1/sources/{key}?impact=true` 核对影响清单，随更新提交 `X-Impact-Token`。写事务再次核对来源和每个关联工具的写入令牌，工具改名、同名目标改变或启停变化都需要重新确认。
4. 覆盖导入必须先预览并回滚。预览列出 `affected_tools` 和 `will_enable`，返回 `preview_token`。确认时复核归一化配置、工具新旧分组和来源、受影响记录和写入令牌，管理 API 和 CLI 还校验 YAML 原始正文。预览会列出跨组移动后恢复可见的工具。缺少必要条件返回 428，已有记录发生并发变更时返回 412。确认失败须重新预览，整批不写入。
5. 校验或事务失败时原值不变。提交后下一次请求重新查库，已分派的请求继续使用本次选定目标。配置错误时可先停用，再修正并启用。第四期在同一事务记录审计，仅描述操作者、对象和变更字段，不存历史配置。

**删除已登记工具。** 管理员确认后，网关按列表中的 UUID、ETag 和适用的来源条件锁定当前记录。在同一事务内，受限函数解除托管绑定并移除工具。仍有定义的发现项保留原发现项 ID，清除确认记录，换发 ETag，回到待发布状态。已下架且无定义的发现项同时移除。任何一步失败都回滚。网关不会调用上游删除接口。详细条件见[管理接口](guides/ADMIN.md)，数据库授权见[迁移 007](../src/kora_mcp_store/migrations/007_withdraw_tool.sql)。

### 6.2 第四阶段的访问控制

- 独立认证鉴权通过身份提供方、访问策略与审计接口接入，先单独完成 A14、A15、A20、A25。后台未部署时也可运行。前三期只使用现有实例级入口规则。正式认证失败后禁止降级到共享令牌。
- 每次请求从有效凭证确定 `principal_id`，客户身份绑定 `client_id`。工具和组授权取并集，停用优先。工具加入已授权的组前要复核可见范围。
- 共享来源默认使用部署账户。设为 `options.binding_mode=client` 的来源必须取得当前客户有效绑定，缺失时不可见，不能回退到共享账户。前三期不启用客户专属来源。
- 管理后台通过[管理接口](guides/ADMIN.md) 按项保存。调试先核对操作者权限，再按目标客户身份读取工具并调用。有副作用的操作需要显式确认。调试和诊断单独标识，默认业务统计不计入这些请求。

## 7. 部署、故障与实施顺序

### 7.1 运行状态

| 情况 | 存活检查 `/healthz` | 就绪检查 `/readyz` | 处理 |
| --- | --- | --- | --- |
| 正常运行 | 200 | 200 | 由 MCP 客户端使用初始化和 ping 验证协议链路 |
| 进程可响应，但网关库不可读或必要的鉴权依赖失效 | 200 | 503 | 停止接收业务流量，不使用过期授权或旧配置。依赖恢复并复核通过后恢复就绪 |
| 单个远程服务异常 | 200 | 200 | 仅相应工具返回错误。单个本地工具失败也不影响其他工具 |
| 摘流期间 | 200 | 503 | 新管理 API、预检和 MCP 请求返回 503，已有调用继续运行 |
| 关闭监听后 | 不再接收新连接 | 不再接收新连接 | 等待在途调用结束，关闭连接池 |

独立入口收到 SIGTERM 或首次 SIGINT 后立刻进入摘流状态。默认等待 1000 毫秒再关监听，`MCP_DRAIN_MS` 可设为 0–60000 毫秒。设为 0 时没有探针等待窗口。自定义 ASGI 宿主须在关闭监听前将 `app.state.draining` 设为真并自行安排等待。

两项探针均已实现。`/readyz` 用与路由查询相同的表、连接条件和字段执行 `LIMIT 0` 检查，验证运行账户可读，不加载工具记录或探测上游。未配置注册库时仍可初始化和 ping，此时 `/readyz` 返回 503。显式要求启动时加载 YAML 的部署需要可写的注册库。探针不输出路由、密钥或内部故障详情。进程意外退出后，外部动作的完成情况可能无法判定，按请求标识排查，禁止盲目补发。

### 7.2 分期实施

| 阶段 | 主要工作 | 对应需求与验收 |
| --- | --- | --- |
| 一 · 框架 | 保持现有握手与诊断，接入三张核心表，完成本地发现、按 ID 批量校验、选择性发现、分派与脱敏日志 | F01–F13，A01–A09、A26、A27 |
| 二 · 基础工具 | 交付时间、计算器、文档和金融分析工具，验证本地执行、文档访问、截断处理和金融计算口径 | T01、T02、T05–T09，A10、A11、A13、A28 |
| 三 · 通用集成 | HTTP 映射、OpenAPI 导入、只读数据库、远程 MCP 聚合，验证本地和远程共存及故障隔离 | I01–I04，A16–A19 |
| 四 · 独立认证鉴权 | 单独验证身份、凭证轮换、工具可见性、按名拒绝、客户绑定与审计 | S01–S04，A14、A15、A20、A25 |
| 四 · 平台化管理 | 单项维护、分页列表、授权与来源管理、调试和调用统计 | P01–P04，A21–A24 |

当前每进程注册库连接池最多 8 个连接、64 个等待者，取连接最多等待 2 秒。普通查询操作限时 5 秒，批量导入事务限时 60 秒。上线前按实际的声明大小、并发量与上游延迟压测。部署与验证方法见 [README](../README.md)。
