# 客户端 1.5.0 需求交接 · MCP 服务器管理与服务发现

> 历史版本。文中有关客户端管理服务器、免令牌读写完整配置的约定已取消。当前以[网关接入指南](../guides/UPSTREAM.md)和[客户端对接说明](../guides/CLIENT.md)为准。

| 项目 | 说明 |
| --- | --- |
| 交付团队 | 客户端前端 `客户端前端`（下称客户端前端）与后端 `客户端后端` |
| 评审基线 | 1.4.3 已有工具目录、工具启停、按 UUID 批查和 Agent 绑定 |
| 外部依赖 | `kora-mcp` 1.5.0。当前接入范围和认证方式以[客户端指南](../guides/CLIENT.md)为准 |
| 文档用途 | 独立交接稿，包含页面流程、接口映射、请求示例、异常处理与验收。无需访问网关项目即可拆分前后端任务 |

**交付目标**　管理员在客户端中填入一台远程 MCP 服务器的地址和凭据，测试连接，启用并查看发现结果，选择要登记的工具。工具启用后，搭建者在原有 Agent 编辑器中按角色选用。换凭据、暂停服务和确认远程变更也在客户端完成。

举例来说，订单和物流服务各有一个 `lookup`。管理员分别登记为 `orders_lookup` 和 `shipping_lookup`。停用订单服务后，已有 Agent 保留订单工具的原引用并显示不可用，物流工具仍可用。

## 1. 谁交付什么

| 组件 | 本期工作 |
| --- | --- |
| 客户端前端 | 在工作台工具管理中增加服务器、发现清单、任务记录和影响确认。处理表单、状态、分页、批量选择与失败反馈。浏览器只访问同源客户端 API |
| 客户端后端 | 提供第 4 节的页面 API。校验现有管理会话，调用服务端配置的网关，核对返回标识与结构，转交并发条件，过滤敏感字段，延续已有 Agent 绑定与校验 |
| kora-mcp | 保存服务器和加密凭据，实施出站策略，认证访问上游，执行健康检查和完整发现，维护差异与任务，原子登记工具，按 UUID 批查可用性，按公开名路由调用 |
| Kora | 沿用 1.4.3 运行协议。模型只接收公开名、说明与参数，运行时按公开名和业务参数调用网关 |

一套客户端继续只配置一个 `GATEWAY_URL`。这个值是网关基址。管理员在服务器表单中填的 `endpoint` 属于网关管理的上游地址，不能用来替换网关基址。客户端不建服务器、凭据、发现任务或工具定义的镜像表，不运行发现定时器。无新增 Kora 改造、团队权限体系、OAuth 授权、主动注册或注册中心接入。

```mermaid
flowchart LR
    W["客户端前端 管理页面"] -->|"同源页面 API"| N["客户端后端"]
    N -->|"配置与发现管理"| G["kora-mcp"]
    N -->|"按工具 UUID 批查"| G
    R["Kora 运行时"] -->|"按公开名调用"| G
    G -->|"上游独立凭据"| A["订单 MCP"]
    G -->|"上游独立凭据"| B["物流 MCP"]
    G --> D[("网关注册库")]
```

### 1.1 与现有工具页的关系

- 在已有管理工作台提供新入口。1.4.3 的公开工具目录、详情和全局工具启停仍按原约定工作。公开的 `tools.html` 页面和 Agent 选择器不得加载服务器列表、地址、远程名称、凭据状态、发现清单或服务器写入条件。
- 本期建议对**新增**接口沿用客户端现有管理会话及同源校验。本地模式使用现有工作台会话，启用团队模式时沿用现有管理员边界。服务器管理路径不加入公开工具操作白名单。会话失效清空敏感表单和管理数据。无需额外向用户索取 kora-mcp 登录令牌。
- 工具引用统计继续走原有 `GET /api/v1/tool-references?tool_id=…`，按已有读取权限过滤。服务器影响预览统计的是工具数。没有 Agent 读取权限时省略 Agent 名称和数量。

## 2. 客户端前端 页面需求

### W01　服务器列表与详情

列表按名称搜索，可按开关和健康状态筛选。列出服务器名称、认证方式、开关、健康、最近检查时间、最近完整发现时间、发现数和登记数。显示加载中、无匹配、未配置网关、版本不支持和请求失败等不同状态。失败时保留筛选和重试入口。

详情展示连接地址、凭据是否已配置、前缀、超时、周期设定、最近错误和进行中的任务。提供「测试连接」「启用 / 停用」「立即发现」「编辑」「更换连接」「查看工具」「任务记录」。没有硬删除操作。

| 表单字段 | 格式及交互 |
| --- | --- |
| 服务器名称 `name` | 必填，去首尾空格后 1–128 字符。名称与规范化地址分别唯一 |
| 服务地址 `endpoint` | 完整 HTTPS MCP 地址，如 `https://orders.example.com/mcp`。只支持 Streamable HTTP。禁止查询串、片段和内嵌凭据，最终网络校验由网关执行 |
| 认证方式 `auth_type` | `bearer` 或 `api_key`，后者对应固定的 `X-API-Key` 请求头。禁止匿名接入 |
| 凭据 `secret` | 创建和替换时必填。输入原值，无需填写 `Bearer` 前缀。1–4096 字节，API Key 为可见 ASCII 且无空白。输入框遮罩，编辑时不回填 |
| 工具前缀 `prefix` | 默认空，0–63 个英文字母、数字、下划线、连字符。只影响新工具的建议名 |
| 超时 `timeout_ms` | 整数毫秒，默认 30000，范围 1000–300000 |
| 自动发现 `auto_discover` | 默认关闭。打开后由网关定时执行。首次启用和重新启用均触发一次完整发现 |
| 间隔 `interval_seconds` | 整数秒，默认 600，范围 60–86400。健康检查由网关每 300 秒执行一次，页面无需代发 |

### W02　接入、启停和换密钥

```mermaid
sequenceDiagram
    actor U as 管理员
    participant W as 客户端前端
    participant N as 客户端后端
    participant G as kora-mcp
    U->>W: 填写名称、地址与凭据
    W->>N: 创建服务器
    N->>G: POST mcp-servers
    G-->>N: 201 已创建且停用
    N-->>W: 服务器 ID 和当前编辑条件
    W->>N: 发起连接测试
    N->>G: 提交 probe 任务
    G-->>N: 202 任务 ID
    N-->>W: 返回任务 ID
    loop 直到终态或离开页面
        W->>N: 按任务 ID 查询
        N->>G: 读取任务状态
        G-->>N: 当前状态和脱敏错误码
        N-->>W: 更新测试结果
    end
    alt 测试成功
        W->>N: 获取启用影响预览
        N->>G: 提交当前服务器条件
        G-->>N: 影响清单、数量和确认令牌
        N-->>W: 显示影响范围
        U->>W: 确认启用
        W->>N: 携带原条件和确认令牌
        N->>G: 启用并安排完整发现
        G-->>N: 200 新条件与发现任务 ID
        N-->>W: 等待发现完成，再刷新清单
    else 测试失败
        W-->>U: 保持停用，显示修复提示
    end
```

1. **保存**后清除凭据输入。新建成功只代表配置已登记，初始停用。显式测试可在停用时执行。测试仅验证连接和首个清单页，空清单也可以成功。
2. **启用**要求当前连接最近 5 分钟内测试成功。读取影响预览，确认后提交。启用响应带首次发现任务 ID，沿用该 ID 查询进度。不要再提交第二个发现任务。显示“已启用，等待完整发现”，直到 `catalog_ready=true`。
3. **停用**提示“将阻止该服务器下工具的后续调用，已发出的请求仍可能完成，Agent 绑定保留”。确认后用原 `If-Match` 提交，不依赖成功测试、影响令牌或可解密的凭据。停用后清空当前可提交选择，保留原工具开关。
4. **普通编辑**仅修改名称、前缀、超时和周期设置。**更换连接或凭据**先停用，提交拟用地址和认证方式预览影响，确认后提交完整新连接，再测试和启用。旧密钥不得随地址迁移。同地址同认证方式轮换，完整发现确认未变的工具可恢复。改变目标或认证方式，原绑定进入待复核。
5. 影响确认页显示动作、服务器、受影响工具总数和分页明细。影响令牌有效期 5 分钟。输入目标改变、条件过期、分页时集合变化均须重新预览。停用或恢复服务器禁止逐个调用工具开关。

### W03　服务发现与任务记录

启用的服务器可「立即发现」。详情和任务页显示触发来源、进度、页数、工具数、变动数、耗时、起止时间和脱敏错误。手动请求返回 202 后按任务 ID 查询，建议从 2 秒逐步放缓至 10 秒。终态、退出、切换资源或会话失效后停止轮询。页面刷新从 `active_job_id` 或任务记录恢复。迟到响应不能覆盖当前服务器或新筛选结果。

| 状态 | 页面行为 |
| --- | --- |
| `queued / running` | 显示排队或执行中，避免重复提交。`reused=true` 时跟踪原任务 |
| `succeeded` | 测试只刷新健康与验证结果。发现任务刷新服务器统计和候选清单 |
| `failed / cancelled` | 显示任务终态及原因。保留上次成功清单，允许按条件重试。任务查询 HTTP 200 只表示读取成功 |
| `auth_blocked=true` | 说明上游认证或权限不足，暂停相关业务调用。可检查连接或重新发现，只有完整成功才解除阻断 |
| 分页失败、超时、网络异常 | 区分最近一次失败与上次成功时间，不把旧清单置空。成功的空清单才可能导致已登记项缺失 |

### W04　差异、登记和更新

按服务器、差异状态及关键字筛选，查询用游标分页。详情并排显示当前已发布和上游最新的说明、输入输出字段、类型、必填、约束及读写提示。参数和说明按纯文本渲染。候选定义只读，保留准确数值文本，不能把经 JavaScript 舍入后的 Schema 回写。

| 状态 | 页面可执行操作 |
| --- | --- |
| `new` 待登记 | 使用建议名或另填合法公开名，选择一个已有分组，逐项确认只读或写入。建议名冲突需修正 |
| `current` 已同步 | 查看关联的工具 UUID 和开关，可到现有工具管理页启停。禁止重复登记 |
| `changed` 待更新 | 显示变化路径。审批前暂停调用，确认后保持原工具 UUID、公开名、分组、超时、开关和读写性质 |
| `missing` 上游缺失 | 提示“当前凭据下不可见”，保留绑定，禁止发布和调用。不能自动删除 Agent 引用 |
| `review` 待复核 | 同名重现、变更目标或旧来源接管均需确认原业务语义。候选为空时等待完整发现，有冲突禁止确认 |

批量操作限同一服务器 1–50 项。跨页按发现项 UUID 保留选择，离开或切换服务器时提示放弃未提交选择。每个新增项的公开名须匹配 `^[A-Za-z0-9_-]{1,64}$`，全网关唯一且不可使用 `server_status`。明确读写提示冲突时禁止发布，首次发布后属性锁定。分组下拉显示开关，空分组列表提示先准备分组，不能凭空创建。停用分组内的工具即使单独启用也不可用。

整批一次提交。成功后按返回的 `tool_id` 刷新工具列表，新工具默认停用。更新项沿用原开关。冲突时保留选择，突出 `item_index` 指向的原提交行。重读最新条件和差异后由操作者重新确认。禁止自动拆批写入、静默跳过失败项或重新匹配同名记录。

### W05　接管 1.4.3 的环境来源

从“接管已有来源”分页读取未托管的 MCP 来源，管理员选择来源、填写新地址和认证方式，预览原关联工具和冲突项。冲突包括同一远程名称对应多个旧工具 UUID。存在冲突时不可提交。无冲突再填写新凭据并确认接管。成功后服务器处于停用，按测试、启用、完整发现和复核流程恢复。保留原工具 UUID，不导出旧密钥。

## 3. 客户端后端 后端接入

### K01　连接、校验和敏感数据

- 从服务端 `GATEWAY_URL` 构造固定目标，按第 4 节逐条注册路径、方法、参数和允许的响应字段。Web 请求也不能指定网关基址或任意转发路径，不透传页面 Cookie、Authorization、Host 或自定义请求头。管理链路使用受保护通道，禁止跟随重定向。
- 仅创建和完整替换连接可以接收 `secret`。该字段只在处理本次提交时转交网关。禁止写入客户端数据库、缓存、日志、埋点、异常、草稿、页面存储或浏览器历史。校验错误只返回安全字段位置，禁止回显输入。服务端对返回字段作白名单投影，管理响应设置 `Cache-Control: no-store`。
- 地址仅在受保护的服务器详情和必要的提交表单使用。禁止将网关基址、环境变量引用、加密材料或上游原始错误返回给浏览器。上游任务的凭据拒绝通过任务状态反馈，不应导致客户端用户被登出。
- 新接口按操作识别 200、201、202。校验路径与响应的标识、分页结构、枚举和条件头。`Location` 如需返回必须改写为客户端同源 API。保留现有超时和响应容量保护，发现任务采用提交通知与查询分离，无需在请求内等到发现结束。

### K02　ID 和并发条件

| 数据 | 使用规则 |
| --- | --- |
| `server_id` 或服务器响应 `id` | 一台上游服务器。不得填入草稿的 `tool_id` |
| `job_id` 或任务响应 `id` | 本次检查或发现。不能作为服务器、工具或版本号使用 |
| `item_id` 或候选响应 `id` | 当前发现项。新登记带该 ID，更新在此基础上核对原 `tool_id` |
| `tool_id` 或已登记工具 `id` | 网关唯一业务工具 UUID。草稿及发布配置仍只保存 `roles[].tools[].tool_id` |
| `source_key` | 仅接管旧环境来源时由选择结果提供。按 `^[A-Za-z0-9_-]{1,64}$` 校验。新服务器不要求手填来源键 |
| `ETag / If-Match` | 新服务器接口保留带双引号的原条件。详情 `etag` 与 HTTP `ETag` 一致。提交时原样回传，不能取最新条件替换用户读到的旧值 |
| `If-Source-Match` | 旧来源接管使用该来源的原 `etag`，批量发布使用同一服务器的 `source_etag` |
| `X-Impact-Token` | 启用、换连接、接管需与对应预览配套。停用不需要。只放请求头，禁止放 URL 或日志 |
| `item_etag, tool_etag` | 同一批每项分别校验。更新还要核对所选项当前绑定的工具 UUID。写入条件只用于防并发覆盖 |

以上 UUID 采用标准小写格式。新受保护接口中传递的条件仅限各自资源和操作。**保留 1.4.3 的工具启停接口**。Web 通过原工具详情取得客户端编辑条件，原样回传 `If-Match`。客户端再映射出工具与来源的原始条件。新批量接口返回的 `tool_etag` 不能直接替代原工具页的编辑条件。

### K03　与 Agent 选用和运行衔接

1. 新增工具由网关生成原始 UUID。客户端只通过现有目录选用已发布工具。启停和编辑继续通过原路径。候选、待复核项、服务器连接信息、认证方式和远程名称均不进入模型或 Agent 快照。
2. 选择器和运行校验继续按原 ID 去重，每批 1–50 个提交 `POST /agent/v1/tools/resolve`。核对返回的数量、顺序、ID 和状态。只放行 `valid=true` 且 `sideEffects=false` 的工具。写入工具可以管理，不能供 Agent 选用或执行。
3. 服务器停用、凭据阻断、清单未就绪、待确认或缺失时，原引用显示不可用。网关读取失败显示未知。均保留引用并允许移除。没有工具绑定的 Agent 不发批查。原工具恢复后经重新核验即可使用。
4. 维持整个 Agent 内调用名称唯一的规则。发布、回退、启动和恢复按原 ID 查询当前定义。模型只见公开名和业务定义，Kora 通过 `params.name` 指定公开名，`params.arguments` 只传业务参数。客户端不代为执行远程业务，不在网关故障时按名称回退。

## 4. 页面 API 与网关接口对照

**读表方法**　下表第二列统一加 `/api/v1/tool-admin`，第三列统一加 `/admin/v1`。例如获取服务器列表时，浏览器请求 `GET /api/v1/tool-admin/mcp-servers`，客户端后端 请求 `GET /admin/v1/mcp-servers`。除标明投影的字段外，保留下文约定的业务字段名和 HTTP 状态。`{sid}`、`{jid}`、`{iid}` 依次为服务器、任务和候选 UUID。最后一行的 `{id}` 原样取路径中的 `{tool_id}`。

| 方法 | Web → 客户端后端 | 客户端后端 → kora-mcp | 参数、条件及成功结果 |
| --- | --- | --- | --- |
| GET | `/mcp-servers` | `/mcp-servers` | `q,enabled,health`，200 分页 |
| POST | `/mcp-servers` | `/mcp-servers` | 名称、设置与 `connection`，201 详情及 ETag。接管增加 `adopt_source_key`、`If-Source-Match`、`X-Impact-Token` |
| GET | `/mcp-servers/{sid}` | `/mcp-servers/{sid}` | 200 详情及 ETag |
| PATCH | `/mcp-servers/{sid}` | `/mcp-servers/{sid}` | `If-Match`。仅 W02 普通编辑字段的非空子集。200 新详情及 ETag |
| POST | `/mcp-servers/{sid}/impact` | `/mcp-servers/{sid}/impact` | `If-Match`。`action=enable`，或 `action=connection` 加 `endpoint,auth_type`。200 分页影响清单，绝不带密钥 |
| PUT | `/mcp-servers/{sid}/connection` | `/mcp-servers/{sid}/connection` | `If-Match` 和 `X-Impact-Token`。正文为顶层 `endpoint,auth_type,secret`。200 新详情及 ETag |
| PATCH | `/mcp-servers/{sid}/enabled` | `/mcp-servers/{sid}/enabled` | `If-Match`，启用另加 `X-Impact-Token`。仅 `enabled` 布尔值。200 返回 `id,enabled,etag,job_id` |
| POST | `/mcp-servers/{sid}/jobs` | `/mcp-servers/{sid}/jobs` | `If-Match`，`kind=probe` 或 `discover`。202 返回 `id,server_id,kind,status,reused` |
| GET | `/mcp-jobs` | `/mcp-jobs` | `server_id,kind,status`，200 分页 |
| GET | `/mcp-jobs/{jid}` | `/mcp-jobs/{jid}` | 200 任务进度或终态 |
| GET | `/mcp-items` | `/mcp-items` | `server_id,status,q`，200 分页 |
| GET | `/mcp-items/{iid}` | `/mcp-items/{iid}` | 200 当前候选、已发布定义、差异和条件 |
| POST | `/mcp-servers/{sid}/publications` | `/mcp-servers/{sid}/publications` | `If-Source-Match` 与选择项，200 原子批量登记或更新 |
| GET | `/mcp-groups` | `/groups` | 200 分页。每项仅投影 `group_name,config.enabled` 为 `group_name,enabled` |
| GET | `/mcp-legacy-sources` | `/sources` | 200 分页。只返回 `config.kind=mcp` 且未托管项的 `source_key,etag`，排除环境引用 |
| POST | `/mcp-legacy-sources/{source_key}/adoption-impact` | `/sources/{source_key}/adoption-impact` | `If-Source-Match`，仅 `endpoint,auth_type`。200 分页预览及冲突清单 |
| GET | `/mcp-bindings/{tool_id}` | `/tools/{id}` | 从已登记工具定位服务器。校验响应 ID，仅向受保护的管理视图投影 `tool_id,server_id,remote_name,discovery_status,blocked_reason`。非托管项不提供管理跳转 |

**分页与响应**　列表及影响预览用 `limit,cursor`，新接口默认 50、范围 1–200，返回 `items,next_cursor`，末页游标为 `null`。游标仅用于原筛选，不解析、不改写。若后端过滤后空页仍有游标则允许继续。预览翻页的正文和条件保持一致。所有正文均为 UTF-8 JSON 对象，拒绝重复键和未知写字段。时间使用 UTC RFC 3339，页面转为本地时间。

| 数据 | 必须可用的字段 |
| --- | --- |
| 服务器摘要 | `id, name, auth_type, enabled, health, last_checked_at, last_discovered_at, discovered_count, registered_count, etag`。发现数指完整清单中的可见项，登记数含停用或缺失项 |
| 服务器详情 | 摘要加 `endpoint, transport, credential_configured, prefix, timeout_ms, auto_discover, interval_seconds, verified, auth_blocked, catalog_ready, last_error_code, active_job_id`。不回传新建服务器的内部来源键 |
| 影响预览 | `action, affected_count, items, next_cursor, impact_token, expires_at`。行含 `tool_id, name, enabled, group_name, remote_name`。接管附 `conflicts[]`，含 `code,remote_name,tool_ids`。发生冲突时令牌为空 |
| 任务详情 | `id, server_id, kind, trigger_kind, status, created_at, started_at, finished_at, duration_ms, page_count, tool_count, changes, error_code`。触发来源为 `manual/timer/enable/recovery`，完整成功后 `changes` 提供 `new,changed,missing,review` 变动数 |
| 候选 | `id, server_id, remote_name, suggested_name, status, blocked_reason, item_etag, source_etag`。详情增加 `candidate, published, changed_paths`。候选含 `description,input_schema,output_schema,read_only_hint`。已发布项含 `tool_id,tool_etag,name,group_name,enabled,timeout_ms,side_effects` 及说明和输入输出定义 |
| 健康 | `unknown, healthy, auth_failed, forbidden, unreachable, protocol_error`，分别显示未检查、正常、认证失败、权限不足、网络异常、协议异常。开关、健康、阻断和清单就绪独立显示 |

**现有接口保持原约定**　`GET /api/v1/tools` 和详情用于选用，`GET /api/v1/tool-admin/tools` 和详情用于工具管理，`PATCH /api/v1/tool-admin/tools/{tool_id}` 只修改工具开关，成功返回 204。原 Agent 草稿及 `GET /api/v1/agents/{agent_id}/draft/tool-status` 一并回归。

### 4.1 前后端联调报文

**登记服务器**　`POST /api/v1/tool-admin/mcp-servers`。示例凭据仅为占位值。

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
    "secret": "EXAMPLE_TOKEN_ONLY"
  }
}
```

**启用并查看进度**　测试成功后，先向 `POST /api/v1/tool-admin/mcp-servers/{sid}/impact` 提交 `{"action":"enable"}`，带原 `If-Match`。确认后向 `PATCH /api/v1/tool-admin/mcp-servers/{sid}/enabled` 提交 `{"enabled":true}`，携带同一 `If-Match` 及 `X-Impact-Token`。下面的成功响应表示完整发现已排队。

```json
{
  "id": "10000000-0000-4000-8000-000000000001",
  "enabled": true,
  "etag": "\"20000000-0000-4000-8000-000000000002\"",
  "job_id": "30000000-0000-4000-8000-000000000001"
}
```

**批量确认**　以下示例来自后续一次发现，同时新增和更新两项。`POST /api/v1/tool-admin/mcp-servers/{sid}/publications` 带 `If-Source-Match: "20000000-0000-4000-8000-000000000002"`。写入时无需传递 Schema、目标地址、密钥或其他工具配置。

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

成功响应为 包含 `items` 数组和 `source_etag` 的对象。按提交顺序逐行返回 `item_id, item_etag, tool_id, tool_etag, name, enabled, status`。客户端核对数量、顺序、更新项的原工具 ID 以及 `status=current`，不得把 `item_id` 当成 `tool_id`。读取新工具的现有管理详情后，再由用户显式启用。

## 5. 异常处理与实施注意点

客户端保留现有安全错误结构，向 Web 返回 `code, message, trace_id, retryable`。批次错误可附从 0 开始的 `item_index`。网关的 `request_id` 仅供后端关联日志，错误文案使用可控的本地映射。校验异常不得回传密钥等原始输入。

| 场景 | Web 和客户端后端 的约定 |
| --- | --- |
| 管理会话失效或无权 | 按客户端的 401、403 流程处理。网关上游认证错误作为任务失败处理，不混同页面会话 |
| 400、404、422 | 指明无效输入、资源不存在、目标被拒绝或配置问题。已知网关仅支持旧版时提示缺少 1.5.0 管理能力，不把单项 404 一律归为接口缺失 |
| 409 | 区分名称或地址冲突、`JOB_BUSY`、`TEST_REQUIRED`、`DISCOVERY_REQUIRED`、`BINDING_CONFLICT` 和 `SIDE_EFFECTS_CONFLICT`。按问题提供查看任务、重测、刷新或修正输入 |
| 412、428 | 条件过期或缺少。保留非敏感草稿，重新读取和确认，不自动换成新条件重发 |
| 413 | 只读列表可缩小页长。发布整批超限提示重新选择，不代用户拆为多个写请求 |
| 读取失败、返回 ID 错配、结构不完整 | 无法连接时 503，协议异常时 502。保持已选工具。不可降级为无工具或错误地显示成功 |
| 写请求已发出后断线、超时或收到损坏的成功响应 | 返回 503 `MCP_WRITE_RESULT_UNKNOWN` 和 `retryable=false`。提示刷新核实。创建查列表，启停和换密钥查详情，入队查任务，发布查候选和工具。读不到密钥原值时用新测试验证。禁止自动重发写请求 |

**需特别核对的现有实现**

| 项目位置 | 实现要求 |
| --- | --- |
| `客户端前端/api.js` | 请求封装当前主要向异常对象附加 HTTP 状态，新流程还需要结构化错误码、批次行号、追踪 ID 和重试标识。继续读取 HTTP ETag，不能只靠文案推断 |
| `客户端前端/tools.html`、`tool-catalog.js` | 复用已有目录和工具启停。新增服务器管理放在受保护的工作台入口，不在公开工具页预加载管理信息 |
| 客户端 API 路由 | 注册固定路由和请求模型，保留原公开目录白名单 |
| 客户端网关适配器 | 根据具体资源处理响应状态与正文 |
| 工具管理 | 工具启停、服务器变更和批量确认独立传递条件 |

## 6. 交付验收

| 编号 | 验收动作 | 预期结果 |
| --- | --- | --- |
| K15-01 | 匿名访问原工具页，检查网络记录，直接请求新管理路径 | 原公开功能可用，新管理能力受既有管理会话保护。浏览器零次直连 kora-mcp 或上游 |
| K15-02 | 分别以 Bearer 和 API Key 新建服务器，检查读取、编辑、校验失败和日志 | 地址只出现在管理路径。凭据只随创建或替换提交，不回显、不持久化到客户端，不转发用户会话 |
| K15-03 | 新建、测试、预览、启用，刷新页面 | 正确处理 201、202 和 200。启用只安排一次完整发现，刷新后可找回活动任务。完整成功前不可调用 |
| K15-04 | 两台服务器均提供 `lookup`，从不同页选择登记 | 两个合法公开名对应两个独立工具 UUID。新项停用，启用后可用只读项进入选择器 |
| K15-05 | 多人同时登记或更新，第二项冲突，影响预览过期 | 显示对应行或整批错误，不产生半批结果。保持非敏感选择，不自动覆盖 |
| K15-06 | 发现新增、说明或参数变化、消失、同名重现 | 状态、可选操作和差异一致。变更需确认，缺失保留引用，重现需复核。更新保持原 UUID 与开关 |
| K15-07 | 上游 401 或 403、第二页超时、成功空清单 | 区分认证阻断、上次清单仍有效、上游项确实不可见。客户端会话不被误清理 |
| K15-08 | 发现时停用、同地址换密钥、更换目标并重新启用 | 不逐个改工具开关。失效任务无法覆盖新结果，换目标须复核原绑定 |
| K15-09 | 旧来源选择页过滤后第一页为空，接管存在重复映射的来源，再接管正常来源 | 可继续翻页，冲突明确阻止提交，正常接管保留工具 ID，无环境变量与旧凭据泄露 |
| K15-10 | 测试未配置网关、旧网关、损坏的 200 响应和写入断线 | 展示具体故障，无法确认写入时由用户刷新核实，不自动重发。无工具 Agent 继续正常工作 |
| K15-11 | 直接提交写入工具，停用已绑定工具，再恢复原 ID | 写入项不可选用和运行，已停用绑定保留，恢复后可以复核。工具状态不覆盖草稿 |
| K15-12 | 调用不存在的公开名，或 G2 成功后立即停用 | 真实联调确认网关零次业务分派。页面和运行日志保持调用结果一致，不泄露上游连接信息 |

前端可先根据第 4 节构造响应进行组件测试。后端用模拟网关覆盖条件转发、断线、错误码、ID 错配及敏感数据过滤。交付前用真实 1.5.0 网关完成至少一次“接入 → 发现 → 登记 → 启用 → Agent 选用 → 调用 → 停用 → 恢复”联合验收。模拟通过与真实联调结果分别记录。
