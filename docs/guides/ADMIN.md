# kora-mcp 管理接口设计

**管理入口**　网关私有管理使用 `MCP_ADMIN_TOKEN`。私有接口仅供网关管理员调用。新服务器可从[本机管理页 → MCP 服务器](http://127.0.0.1:8765/admin/#servers)、[网关 CLI](UPSTREAM.md) 或[管理 API](../1.5.0/mcp-servers.openapi.yaml)接入。客户端只访问[公开目录、启停与调用](CLIENT.md)。

**服务器管理**　`GET /admin/v1/mcp-profiles` 为已登录的管理员提供连接预设和同源回调地址。HTTPS 管理页自动通过 `X-MCP-Admin-Base` 声明当前管理目录，服务端只返回与部署配置精确匹配的 HTTPS 回调。`GET /oauth/callback` 和带 OAuth 响应参数的 `GET /admin/index.html` 仅返回静态回调页，无需管理令牌。回调页清除地址栏中的授权参数，并把一次性证明传回同源、持有本次随机 state 的管理窗口。保存或更换连接时，网关仍须认证管理员、校验并消费一次性授权流程。具体步骤见[公网授权](UPSTREAM.md#公网授权)。

> 当前对接使用第 1、2、5 节。第 1 节末尾的角色矩阵以及第 3、4 节属于第四阶段规划。当前在线测试与失败记录见 [2.6](#26-在线测试已发布的只读工具) 和 [2.7](#27-查看工具失败记录)。

**工具身份**　管理接口按稳定 UUID 读写工具，采用[工具管理契约](../api/admin.tools.openapi.yaml)。业务客户端使用[公开目录](../api/public.catalog.openapi.yaml)，仅有公开摘要、详情与全局开关。入口认证规则见[客户端接入](CLIENT.md)。

**工具管理列表**　`GET /admin/v1/tools` 每行的 `side_effects` 为布尔值，`false` 表示只读，`true` 表示写入。该字段直接取自工具表。无论开关、分组、来源状态或完整配置能否解码，列表中的读写属性保持不变。管理详情通过 `config.side_effects` 返回相同值。启用写入工具后可以正常批查，仍然不能通过 MCP 执行。

**发布后读写属性固定**　工具首次写入数据库时确定 `side_effects`。之后禁止双向变更，停用和重新发现也不会解除限制。覆盖导入预览返回拟更新工具的 `tool_ids`，提交时同时核对预览中的 UUID 及原写入条件。

**每个工具名只对应 PostgreSQL 中的一条当前定义。** 管理员按 UUID 修改工具，提交成功后，后续发现和调用直接查询当前记录。工具的启停、重名冲突、来源登记和本地处理器校验都走同一套规则。

部署者可以在 `/admin/` 中管理分组、来源和工具，预览远程 MCP 工具、选择 OpenAPI 操作、浏览授权的只读查询目录及导入 YAML。管理页面外壳可直接打开，私有数据和管理操作需配置独立的 `MCP_ADMIN_TOKEN`。无效或重复凭据返回 401。业务身份访问私有路径返回 404。即使关闭私有管理，业务身份仍可访问公开工具列表、详情和全局启停。当前管理员可测试已启用的只读工具。第四期规划包含按客户端身份调试、权限隔离和审计统计。

[OpenAPI 3.1 契约](../api/admin.openapi.yaml) 同时保留当前接口及后续规划。数据结构见 [工具登记表](../../src/kora_mcp_store/migrations/001_gateway.sql) 及 [第四期访问控制与审计表](../../deploy/sql/002_access.sql)。工具调用入口见 [MCP 接口](MCP.md)。

在「工具」页可从下拉框选择分组和来源。托管 MCP 来源显示服务器名称，其他来源显示来源名。已停用的分组仍可筛选。选择后自动回到第一页，保留其他筛选条件。点击「清空」恢复全部工具，点击「刷新列表」可重新加载选项。

**查询入口按使用场景分开。** 管理页面需要浏览全部已登记的工具。Agent 的清单由应用预先配置，初始化时直接调用 [Agent 批量校验接口](../api/resolve.openapi.yaml)，无需获取管理员凭证或翻页筛选。

| 使用方 | 接口 | 返回范围 |
| --- | --- | --- |
| 管理页面 | `GET /admin/v1/tools?limit=50&cursor=…` | 部署者分页查看，含停用项，详情按工具 UUID 单独读取 |
| Agent 应用 | `POST /agent/v1/tools/resolve` | 按选定的 1 至 50 个 UUID 批查，返回状态和公开声明 |
| MCP 客户端 | `POST /mcp` 的 `tools/list` | 通过 `X-MCP-Tool-Names` 选取可用的只读工具。未指定时返回空列表 |

## 1. 访问边界

管理入口为 `/admin/v1`，下文省略此前缀。请求只发送一个 `Authorization: Bearer <MCP_ADMIN_TOKEN>`。部署者令牌和客户端令牌均只允许无空格的可见 ASCII 字符。响应包含关联标识 `X-Request-ID` 以及 `Cache-Control: no-store`。请求正文限 1 MiB，采用 UTF-8。除 YAML 导入外，有正文时使用 `application/json`，对象键不能重复。管理令牌用于当前部署的管理入口，来源的上游凭据另行配置。

**以下角色矩阵为第四期设计。** 网关从有效凭证确定操作者 `principal_id`。路径、查询或正文里的 `client_id` 只指定目标，不能改变身份。

| 资源 | 平台管理员 `platform_admin` | 客户端管理员 `client_admin` |
| --- | --- | --- |
| 工具 | 查看、登记和修改所有业务工具 | 只查看本方可用工具及公开字段 |
| 分组、来源、导入及发现预览 | 管理共享配置 | 无权访问 |
| 客户端与身份 | 管理所有客户端和身份 | 查看本方信息，仅管理本方普通调用身份及其凭证 |
| 工具和组授权 | 查看及变更 | 只读本方授权 |
| 来源绑定 | 管理所有客户端的绑定 | 管理本方绑定，只能使用部署方为本方登记的引用 |
| 调试、调用、统计、审计 | 在明确范围内操作 | 仅限本方 |

普通调用身份 `caller` 不能访问管理接口。平台管理员的 `client_id` 为空，其余身份必须归属于一个客户端。受限管理员未填写客户端过滤条件时，服务端自动限定到本方。单项读取、列表、汇总和后续翻页均先校验作用域。策略不可用时拒绝操作，后台调试也不能越过已停用的工具。

## 2. 按项登记和修改

**控制台表单**　工具和来源默认用表单编辑。新增时可选类型，示例用于说明各字段，保存前需核对名称和部署环境。修改已填写的类型前会要求确认重置。编辑现有配置时公开名称只读。分组和来源按需分页选择。「新增工具」默认打开 HTTP API，也可选择 PostgreSQL 只读查询。表单中的远程 MCP 选项供存量来源使用。新服务从「MCP 服务器」接入。表单以同一套管理 API 保存，启停、跨组移动、来源变更和查询范围确认均沿用下文条件。

| 类型 | 表单支持的操作 |
| --- | --- |
| 本地工具 | 通过代码发现或部署配置登记。表单展示输入参数和返回字段的类型、要求、描述及取值范围，可调整分组、描述、超时、启停状态和返回校验 |
| HTTP API | 填写方法和相对路径，逐行指定路径、查询、请求头及请求体映射，设置响应字段和允许空正文的状态码 |
| 远程 MCP | 新接入按[服务器管理接口](../1.5.0/OPERATIONS.md)发现并发布。旧表单只支持存量认证来源 |
| PostgreSQL | 选择只读来源，配置查询标识、行数、筛选列和工具参数。也可从查询目录生成草稿 |
| 来源 | 填入已部署的地址、连接串或令牌的环境变量名。表单添加 `env:` 前缀，密钥值保留在部署环境中 |

可编辑的参数和返回字段支持增删行、设置类型、描述和必填或必返状态。托管 MCP 工具的输入输出结构由服务器发现并经发布确认，在工具表单中只读。复杂的嵌套约束、引用和精确数值通过「高级 JSON」编辑。切换模式只转换草稿，不发起写入。无法无损处理的数值或重复键会阻止转换。编辑普通字段时保留未修改的原声明。本地工具的高级编辑区省略固定的 `kind`、`source_key`、`target`，保存和跨组预览时由页面自动带回原值。

**返回字段与执行状态**　返回声明可以留空。声明只约束成功结果，无法改变工具实际返回的内容。勾选「必返」表示结果对象中必须有这个键。字符串还需非空时，在高级 JSON 中设置 `minLength: 1`。允许 `null` 时在字段类型中列出 `null`，例如读到最后一页仍返回 `next_cursor: null`。缺少必返字段、类型不符或本地函数返回空文本均会触发 `OUTPUT_INVALID`。

工具成功且没有业务数据时可返回 `{}`。客户端先处理 HTTP 和 JSON-RPC 错误，再通过 `result.isError` 判断工具执行状态。普通 HTTP 接口若始终返回 200，网关不会猜测响应正文中的业务状态码。参见 [MCP 接口](MCP.md)。

![本地工具表单，查看输入参数和返回字段的描述、类型与要求](../assets/admin-form.png)

**查看已安装的本地工具声明**　`GET /admin/v1/local-handlers` 接受 `limit` 和 `cursor`，按声明的工具名升序分页。返回 `items` 和 `next_cursor`，每项包含 `name` 和 `config`。草稿始终停用，`config.target.handler` 为处理器标识。接口只读取当前进程的已安装声明，既不写注册库也不运行工具。它不能用于判断工具是否已登记或当前可调用。保存时仍校验处理器的输入声明与副作用。

| 对象 | 分页读取 | 读取或保存单项 | 用法 |
| --- | --- | --- | --- |
| 分组 | `GET /groups` | `GET`、`PUT /groups/{group_name}` | 组开关与工具开关同时开启时才可调用 |
| 来源 | `GET /sources` | `GET`、`PUT /sources/{source_key}` | 保存接入协议、端点和凭据引用。一个来源可由多个工具共用 |
| 业务工具 | `GET /tools`、`POST /tools` | `GET`、`PUT`、`PATCH /tools/{id}` | 首次登记后保存响应中的工具 UUID，详情、修改、启停和移组均使用该 UUID |

公开名、组名和来源键必须匹配 `^[A-Za-z0-9_-]{1,64}$`，区分大小写。`server_status` 为保留名。工具 ID 使用规范的小写 UUID。要让来源退出服务，可逐项停用其工具或停用相应分组。

**分页。** 集合接口使用 `limit` 和不透明的 `cursor`，默认 50 条，最多 200 条。响应含 `items` 和 `next_cursor`，后者为 `null` 时结束。分组、来源和工具分别按各自的键升序读下一页，过滤与分页在数据库内执行。工具列表支持组合使用 `q`、`group_name`、`source_key` 和 `enabled=true|false`。省略 `enabled` 返回所有状态。该字段只表示工具本身的开关。工具、分组、来源列表支持 `include_total=true`，响应增加筛选后的总数 `total`，翻页不扣除已读条数。管理列表累计读取量及含签名游标的完整响应均受 `MCP_MAX_RESPONSE_BYTES` 限制。遇到 413 `CATALOG_TOO_LARGE` 可保留游标缩小 `limit`，控制台对管理列表、远程发现和 OpenAPI 预览这三种只读操作自动缩小页长，返回上一页时恢复该页原有的游标和页长。

**来源条件。** `GET /sources` 的每一项附带 `etag`。从列表选中来源后，管理页在首次预览、翻页及改名重预览时都将其原样填入 `If-Source-Match`。OpenAPI 预览、MCP 发现和数据库目录支持这个可选头。来源已变时返回 412，需刷新列表并核对端点引用。未带该头的预览读取当前来源，保存前仍需核对其 `source_etag`。

例如，部署者首次请求 `GET /admin/v1/tools?limit=20&group_name=orders`，后续在相同过滤条件下携带返回的 `next_cursor` 作为 `cursor`。不可把换组前的游标用于另一组。页面如需完整配置，再调用 `GET /admin/v1/tools/{id}`。普通 Agent 不通过管理接口查询。

**写入。** 通过 `POST /tools` 提交 `{"name":"query_order","config":{…}}` 新增工具。下文工具配置片段对应 `config` 的值。更新时用 `PUT /tools/{id}` 提交完整配置，正文无需外层包装。分组与来源仍在路径中指定其键。

| 场景 | 请求头 | 结果 |
| --- | --- | --- |
| 首次登记工具 | 不带 `If-Match` 或 `If-None-Match`，非本地工具须带来源条件 | 成功返回 201 和新 UUID，不覆盖同名工具 |
| 首次登记分组或来源 | `If-None-Match: *` | 插入成功返回 201。键已存在返回 412 |
| 删除工具 | `DELETE /tools/{id}`，携带读取时的 `If-Match`，非本地工具还须 `If-Source-Match`，不带正文 | 成功返回 204，缺少条件返回 428，原记录不存在或条件过期返回 412 |
| 修改或停用 | `If-Match: "00000000-0000-4000-8000-000000000101"` | 原位更新成功返回 200。记录不存在或条件失效返回 412 |
| 更新时缺少条件或混用条件头 | 未传 `If-Match` 或混用两个条件 | 分别返回 428 或 400，数据库保持原状 |
| 创建、修改或启停 HTTP、MCP 或数据库工具 | 在以上条件之外加 `If-Source-Match`，保留来源 ETag 两端的双引号 | 缺少返回 428，格式错误返回 400，来源已变化返回 412 |
| 修改已有来源并影响启用工具 | 同时提供来源的 `If-Match` 和 `X-Impact-Token` | 未确认或影响范围已变返回 412 |
| 恢复已有分组且成员工具开关已打开 | 同时提供分组的 `If-Match` 和该组的 `X-Impact-Token` | 缺少影响确认返回 428，确认过期返回 412，影响范围超限返回 413 |
| 移动已有工具到另一组 | `If-Match` 和本次预览的 `X-Move-Token`，非本地工具另带来源条件 | 未预览返回 428，条件失效返回 412 |

ETag 以当前行随机生成的 `write_token` 为基础。托管 MCP 的 `source_etag` 直接使用服务器 ETag。HTTP 和存量环境 MCP 来源还绑定端点变量的当前地址，数据库来源绑定该来源所有查询的部署摘要。更换同一端点变量的地址会使旧预览和旧写入条件失效，单独轮换有效的上游令牌不影响 ETag。地址和令牌值不进入响应。部署方应隔离不同环境的引用，避免让已启用路由直接切换到另一环境。写入失败保留原值，网络超时时先重新 GET 核实结果。各条件头只发一次。

**恢复分组。** 先请求 `GET /groups/orders?impact=true`，同时保存响应头 ETag 和正文的 `impact_token`。核对 `affected_tools` 中每个开关已开启的成员、`source_key` 和 `side_effects`。本地工具的来源为 null。管理页提供可滚动的完整清单。此处列出可能受影响的工具，实际调用仍取决于部署绑定和查询范围。

确认后用 `PUT /groups/orders` 提交 `{"enabled":true}`，同时传入 `If-Match` 和 `X-Impact-Token`。清单为空时也建议提交令牌。成员增减、同名工具修改、来源或查询范围变化均需重新核对。恢复分组一次最多核对 4096 个成员，另受字节限制。超限时先分批停用或迁移。创建、紧急停用和保持启用无需影响令牌。

**声明大小与 Schema。** 单个工具的原始配置和补齐默认值后的配置分别按紧凑 UTF-8 JSON 计量，包含 JSONB 展开指数增加的字节，均不得超过 64 KiB。描述为 1–8192 个字符，不能全为空白。输入和可选输出须为 `type: object` 的 JSON Schema，采用 Draft 2020-12 校验。引用目标必须能在文档内部解析，不访问外部地址。工具的业务入参由对应处理器或上游服务校验。

**精确小数。** 金额等精确字段应在服务端直接输出十进制字符串。登记时可使用 `"output_schema":{"type":"object","required":["amount"],"properties":{"amount":{"type":"string"}}}`。若上游返回 `{"amount":0.29}`，调用返回 `OUTPUT_INVALID`。上游返回 `{"amount":"0.2900"}` 时保留全部尾零。导入第三方工具时，原声明为 `number` 的字段仍按数值契约处理。

**删除工具。** 仅网关管理员可删除。核对待删除工具的分组、名称、开关与 ID 后选择「确认删除」。工具从网关目录移除，服务器、凭据、分组及实际处理器保留。远程操作仍有声明时回到「待发布」，再次发布获得新 UUID。删除不能撤销已发出的请求。若启用了启动时 YAML 补缺，需同步从启动文件移除对应条目以免重启后重新登记。

**单独启停工具。** 列表每行包含 `kind` 和 `etag`，远程工具还包含同一次查询取得的 `source_etag`。对 `PATCH /tools/{id}`，使用所见行的 `etag` 作为 `If-Match`。管理页对 HTTP、MCP 和数据库工具都将同一行的 `source_etag` 作为 `If-Source-Match`。两个条件都保留原值中的双引号。所有非本地工具均强制校验来源。`GET /tools/{id}` 在一条 SQL 中取得工具定义、工具 ETag、`source_etag` 和 `source_endpoint_ref`。完整编辑沿用该来源条件，更换来源时先展示并确认新的端点引用。若出现 412，请刷新并核对分组、映射、来源和副作用，不要自动取最新条件重试。

正文只允许一个布尔字段，例如 `{"enabled":false}`。通常成功返回 200、当前完整记录和新 ETag。只更新开关和写入令牌，保留 Schema 中的数字。启用会重新校验声明。已移除的本地处理器仍可紧急停用。单项 PUT、PATCH 都不接受查询参数，携带 `dry_run` 会返回 400 且不写入。预览整批配置请使用第 2.4 节的导入接口。

**无法读取的旧声明。** 单项 GET 返回 422 `INVALID_CONFIG` 时，可从列表取得工具及来源条件。单独停用仍核对这两个条件。停用成功但无法返回完整配置时，响应为 204、空正文和新 ETag。请依据原始声明核对数值，用新 ETag 和当前来源条件完整 PUT 修正后的同组配置。建议先保持停用，核对保存结果后再启用。直接重新启用无效声明会失败。

**输入保真。** 管理页在格式化、保存和解析名称映射前检查重复键，上传 YAML 时严格检查 UTF-8。无法无损格式化数值的浏览器会保留原文并提示。管理 JSON、YAML、OpenAPI 和远程 MCP 声明均直接按十进制读写。可以精确登记 `1234567890.123456789`。预览比较十进制数值，`1.0e+23` 与整数 `100000000000000000000000` 相同，和 `99999999999999991611392` 不同。布尔值独立比较。

为限制 PostgreSQL JSONB 展开指数后的体积，非零小数与科学计数法展开后最多 324 位小数，最高有效位的十进制指数不超过 308。普通整数单独解析。超范围返回 422 `INVALID_CONFIG`，内联 OpenAPI 文本返回 `INVALID_OPENAPI`，远程发现将不兼容项列入 `issues`。业务 JSON 和数据库十进制字符串另按[工具接口](MCP.md)处理。历史上已经被其他程序舍入的记录需要从原始定义重新核对。

**单项跨组保存。** 例如把 `calculator` 从已停用的 `math` 组移到已启用的 `basics` 组。

1. 通过 `GET /tools/{id}` 取得当前记录，保留响应 ETag。将完整 `config` 的 `group_name` 改为 `basics`。
2. 用 `POST /tools/{id}/move-preview` 提交修改后的完整配置和 `If-Match`。所有非本地工具另带 `If-Source-Match`。预览不写库。下例的令牌仅示意格式。

```json
{
  "name": "calculator",
  "from_group": "math",
  "to_group": "basics",
  "from_enabled": false,
  "to_enabled": true,
  "will_enable": ["calculator"],
  "move_token": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

3. `from_enabled` 和 `to_enabled` 表示两个分组各自的开关。按工具与组开关判断，移动后恢复可见的工具列在 `will_enable`，实际可用性仍取决于部署配置。即使清单为空，跨组也需确认。取消确认不会修改任何记录。
4. 确认后向 `PUT /tools/{id}` 提交相同配置、相同条件头，另加 `X-Move-Token`，值为原样的 `move_token`。网关在写事务中复核工具、原组、目标组、新旧来源的实际部署条件、启用清单和规范化后的目标配置。原来源查询范围变化使工具暂停，或者分组关闭后再打开，都会使旧确认失效。收到 412 时重新读取和预览，不自动重试。同组更新和首次创建无需移动确认。

### 2.1 接入普通 HTTP 服务

示例服务可用 Java、Go、Python 或其他语言实现。以下三项按顺序首次登记。只有分组和来源的新增使用 `If-None-Match: *`。已有分组或来源时直接复用。

第一步，用 `PUT /groups/orders` 建立订单分组。

```json
{"enabled":true}
```

第二步，部署方为订单服务配置上游地址和凭据。带 Bearer 凭据的来源必须使用 HTTPS，部署环境分别提供 `ORDERS_URL` 和 `ORDERS_TOKEN`。例如前者设为 `https://orders.example.com/api`，后者由密钥管理服务注入。启动网关前，再用 JSON 声明该来源允许使用的组合。

```bash
export MCP_SOURCE_BINDINGS='{"orders_api":{"kind":"http","endpoint_ref":"env:ORDERS_URL","secret_ref":"env:ORDERS_TOKEN"}}'
```

| 来源类型 | 部署要求 |
| --- | --- |
| 有凭据 | `MCP_SOURCE_BINDINGS` 按 `source_key` 固定 `kind`、`endpoint_ref` 和 `secret_ref`。登记及使用时核对整组配置，端点和令牌均须可用 |
| 无凭据 | 省略 `secret_ref` 或设为 `null`。可以采用同样的精确绑定，也可只将端点变量名加入 `MCP_SOURCE_REFS`，例如 `MCP_SOURCE_REFS=SHIPPING_URL,INVENTORY_URL`。尚未批准或缺少值的无凭据端点可先登记，部署配置生效后才可用 |

带凭据的来源在工具登记、更新、移动预览、启用、YAML 导入和启动补录时均复核实际绑定。若撤销绑定，将拒绝这些操作及会开放相关工具的分组启用。仍可按最新条件 PATCH 停用。撤销前已开启且未停用的工具，在原绑定恢复后可重新使用。

同一来源已有精确绑定时，始终核对该绑定，不能通过 `MCP_SOURCE_REFS` 另配地址或拼接令牌。来源只保存环境变量引用，`env:` 后的变量名为 1–128 个字符，端点和令牌需使用不同变量。不得引用以 `MCP_`、`POSTGRES_`、`PGPASSWORD`、`PGPASSFILE` 或 `DATABASE_URL` 开头的变量。端点使用固定 HTTP(S) 地址，可包含路径，禁止内嵌用户信息、查询串和片段。网关拒绝上游重定向及压缩响应。

用 `PUT /sources/orders_api` 登记来源，正文如下。

```json
{
  "kind":"http",
  "endpoint_ref":"env:ORDERS_URL",
  "secret_ref":"env:ORDERS_TOKEN",
  "options":{}
}
```

第三步，用 `POST /tools` 保存名为 `query_order` 的工具。把来源 ETag 原样填入 `If-Source-Match`。以下片段为 `config`。新工具默认停用，示例显式启用。后续完整更新时要保留所需的开关值。

```json
{
  "group_name":"orders",
  "enabled":true,
  "kind":"http",
  "description":"按订单号查询发货状态",
  "timeout_ms":3000,
  "side_effects":false,
  "source_key":"orders_api",
  "input_schema":{
    "type":"object",
    "properties":{"order_id":{"type":"string"},"lang":{"type":"string"}},
    "required":["order_id"],
    "additionalProperties":false
  },
  "target":{
    "method":"GET",
    "path":"/orders/{order_id}",
    "path_params":{"order_id":"order_id"},
    "query":{"lang":"lang"},
    "headers":{"X-Locale":"lang"},
    "response_fields":["order_id","status","shipped_at"]
  }
}
```

`path_params`、`query`、`headers` 和 `body` 按“上游字段名 → 工具入参名”映射。`body` 只适用于 POST、PUT、PATCH，未指定 `response_fields` 时返回完整 JSON。调用时，网关校验 MCP 请求外层，HTTP 工具适配器对路径和查询参数进行编码。缺少构造路径必需的 `order_id` 时适配器返回工具错误。订单号格式和订单状态由订单服务校验。查询结果只返回映射指定的字段。

**请求体。** 手工配置 `body` 后，`body_required` 默认为 `true`，没有映射到字段时会发送 `{}`。设为 `false` 后，缺少所有体字段时省略正文和 JSON Content-Type。要约束发送正文时必须具备的字段，在 `required_body_fields` 中填写 `body` 的上游键名，不能重复。缺少必填项时适配器返回 `INVALID_ARGUMENT`，不发起请求。

**业务请求头。** `headers` 支持 1–32 个显式映射，不使用时省略。上例中 `lang=zh` 同时生成查询参数和 `X-Locale: zh`。允许 `Accept-Language`、`Content-Language`、`Idempotency-Key` 及受限的 `X-*` 业务头。名称忽略大小写去重。授权、Cookie、转发、代理、请求改写、会话等保留用途不可映射。请仅声明上游明确定义的业务字段，切勿映射任何身份或权限标记。

缺少参数时跳过该头。提供时仅接受字符串、布尔值或数字，转换后须为 1–4096 个无首尾空格的可见 ASCII 字符。每个映射头按名称、值和 4 个分隔字节计量，与完整 URL 和 JSON 请求体共用 `MCP_MAX_OUTBOUND_BYTES`。构造失败不发送请求。

#### 修改共享来源前确认影响

先读 `GET /sources/orders_api?impact=true`。响应头的 `ETag` 标识来源当前记录，正文额外返回 `affected_tools` 和 `impact_token`。以下令牌和 ETag 仅示意格式，实际保存必须使用刚读到的值。

```json
{
  "source_key":"orders_api",
  "config":{
    "kind":"http",
    "endpoint_ref":"env:ORDERS_URL",
    "secret_ref":"env:ORDERS_TOKEN",
    "options":{"binding_mode":"shared"}
  },
  "affected_tools":["query_order"],
  "impact_token":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

确认清单后 `PUT /sources/orders_api`，正文仅包含修改后的完整配置。变更后的配置须符合部署绑定。

```http
If-Match: "00000000-0000-4000-8000-000000000102"
X-Impact-Token: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

影响清单按工具自身的 `enabled=true` 统计，含已停用分组里的启用工具。管理页面会显示清单，非空时要求确认。令牌绑定来源键、当前 ETag、每个受影响的工具名和对应的写入令牌。只更换同名工具的方法、路径或副作用标志也需要重新确认。服务在写入事务内再次核对，返回 412 时应重新读取并确认。清单最多 4096 条，另受累计字节预算限制。超过任一上限返回 413，需分批停用或迁移工具后再修改。只要仍有工具引用来源，即使工具已停用，也不能直接切换来源协议。

### 2.2 登记本地工具

本地处理器声明 `side_effects=True` 时，登记的工具及别名必须设置 `side_effects=true`，降为只读会返回 422。已登记的声明若与新代码冲突，预检、发现和直接调用都按不可用处理。可凭当前 ETag 单独停用，修正后重新启用。只读处理器允许标记为有副作用。

本地时间、计算等工具由网关执行。以已安装的 `math.calculate` 为例，假设 `basics` 组已存在。新增时通过 `POST /tools` 提交 `name=calculator` 和以下 `config`。若已自动登记，读取工具 UUID，携带 ETag 修改。

```json
{
  "group_name":"basics",
  "enabled":true,
  "kind":"local",
  "description":"计算算术表达式",
  "timeout_ms":1000,
  "side_effects":false,
  "source_key":null,
  "input_schema":{
    "type":"object",
    "properties":{
      "expression":{"type":"string","minLength":1,"maxLength":512,"description":"要计算的四则表达式。"},
      "precision":{"type":"integer","minimum":0,"maximum":18,"default":6,"description":"结果保留的小数位数。"}
    },
    "required":["expression"],
    "additionalProperties":false
  },
  "output_schema":{
    "type":"object",
    "properties":{
      "value":{"type":"string","description":"四舍五入后的十进制结果。"},
      "precision":{"type":"integer","minimum":0,"maximum":18,"description":"结果实际保留的小数位数。"}
    },
    "required":["value","precision"]
  },
  "target":{"handler":"math.calculate"}
}
```

本地工具首次登记时须使用已安装的处理器。别名不能占用另一个已安装函数声明的工具名。登记后，工具名和别名均固定绑定原处理器。单项保存、跨组预览和 YAML 覆盖导入都禁止更换处理器，或在本地与外部工具之间切换。违反此规则时返回 422，批量导入整批取消。停用工具也不会解除绑定。

本地输入声明须与已安装处理函数匹配，标题或描述可调整。处理器已移除或签名不匹配时该工具不可用。仍可读取原配置，仅将 `enabled` 从 `true` 改为 `false`，用原工具 ETag 提交。其余字段不允许一起改动，过期条件仍返回 412。修复处理器后须按正常流程显式启用。禁止通过接口上传代码、指定文件或导入任意模块。远程工具须引用已登记且类型一致的来源。当前支持 `http`、`mcp`、`database` 及共享绑定。数据库工具使用 `kind=database` 和已登记的只读查询 `query_id`，不接受调用方提供的 SQL。

### 2.3 预览 OpenAPI 或远程 MCP 工具

#### 新建托管 MCP 连接

下图展示使用静态凭据的最短管理流程。管理 API 的基础路径为 `/admin/v1`，请求体、条件头和状态码见[服务器管理契约](../1.5.0/mcp-servers.openapi.yaml)。使用 OAuth 时，先按[授权时序](UPSTREAM.md#6-请求和存储边界)完成浏览器交互。

**图 8　从新建服务器到发布工具**

```mermaid
sequenceDiagram
    participant A as 管理员或流水线
    participant G as 网关管理 API
    A->>G: POST /mcp-servers
    G-->>A: 停用的服务器及写入条件
    A->>G: POST /mcp-servers/{sid}/jobs 发起测试
    loop 等待测试任务终态
        A->>G: GET /mcp-jobs/{jid}
        G-->>A: 任务状态和错误码
    end
    alt 测试失败
        A->>G: 核对服务器，必要时更新原连接
    else 测试成功
        A->>G: POST /mcp-servers/{sid}/impact
        G-->>A: 影响范围和确认令牌
        A->>G: PATCH /mcp-servers/{sid}/enabled
        G-->>A: 启用并安排发现任务
        A->>G: 等待完整发现成功后 GET /mcp-items
        A->>G: GET /mcp-items/{iid}
        G-->>A: 候选声明、差异和发布条件
        A->>G: POST /mcp-servers/{sid}/publications
        G-->>A: 已登记的工具 UUID
    end
```

`sid` 是服务器 ID，`jid` 是一次任务的 ID，`iid` 是发现项 ID。应用需要长期绑定时保存发布结果中的 `tool_id`。批量发布在一个事务中完成，启用新工具是后续的独立操作。若启用失败，请读取原工具开关后处理。

#### 普通来源和存量 MCP 预览

以下端点采用逐项预览和保存。已托管的 MCP 来源走上图的服务器接口。

- `POST /openapi/preview` 使用已登记的 HTTP 来源，支持按分组预览全部操作或逐项指定名称和分组。忽略文档声明的服务地址和凭据，拒绝远程引用。
- `POST /sources/{source_key}/discover` 使用已登记的 MCP 来源。网关按来源配置协商协议并分页读取上游工具。通过 `names` 筛选上游原名，省略时可逐页浏览。`public_names` 为选中条目显式指定名称，其余条目使用 `prefix` 加上游原名。

以下预览示例仅适用于已存在的 `shipping_mcp` 来源。该来源须绑定 HTTPS 地址和 Bearer 令牌，并满足 `MCP_UPSTREAM_TARGETS`。已接管来源使用服务器接口，旧发现和写入返回 `409 MANAGED_SOURCE`。

确认目标分组 `orders` 已存在，再用 `POST /sources/shipping_mcp/discover?limit=20` 预览物流查询。

```json
{
  "group_name":"orders",
  "names":["lookup"],
  "public_names":{"lookup":"shipping_lookup"}
}
```

**翻页。** `names` 最多 200 个不重复的上游名，`public_names` 最多 200 项。给出 `names` 时，映射键必须在清单内。`limit` 限制单次所取的上游工具条数，先切分当前上游页，再过滤和校验。默认 50，最大 200，管理页首次请求最多 20 条。发现预览返回 413 `CATALOG_TOO_LARGE` 时，页面保留原游标及筛选条件，逐级缩小页长，最小 1 条。即使 `items` 为空也需检查 `next_cursor`。继续时保持正文筛选条件不变，通过 `cursor` 提交原游标。

每次请求开启独立上游会话，从头回读到目标页，校验已扫描页的内容摘要和是否仍有下一页。网关只返回签名游标，页面无需保存上游会话或上游游标。上游访问在数据库事务外进行。

| 限制或变化 | 行为 |
| --- | --- |
| 来源 ETag、来源键或筛选条件变化，或游标损坏 | 来源条件头过期返回 412，仅游标失效返回 400。重新核对后从第一页预览 |
| 此前已读的上游页内容发生变化、目标页提前消失 | 返回 409 `PREVIEW_CHANGED`。管理页清空候选和翻页历史，保留筛选条件，重新预览从第一页开始 |
| 每次请求含回读最多扫描 32 个上游页、8192 个工具、8 MiB 规范化页数据 | 任一超限返回 502 `PREVIEW_LIMIT`，缩小上游清单或手工登记。仅缩小 `limit` 或使用 `names` 无法降低回读量 |
| 单次上游会话限时 30 秒，单个上游响应受 `MCP_MAX_RESPONSE_BYTES` 限制，默认 1 MiB | 上游超时、响应过大或游标循环返回 502。相邻重复与跨页循环均为 `INVALID_CURSOR`，管理页清理候选和历史并保留筛选条件 |
| 网关返回的候选结果超过 `MCP_MAX_RESPONSE_BYTES` | 返回 413 `CATALOG_TOO_LARGE`，可减小 `limit` |

响应包括 `items`、`issues`、`next_cursor` 和带双引号的 `source_etag`。候选项默认停用，`side_effects` 默认为 `true`。无效候选列在 `issues` 中。新工具标为 `new`，同名且来源和上游名相同标为 `existing`。与已有其他映射重名，或已扫描的上游页中存在重复公开名时，当前候选标为 `conflict`。尚未扫描的页仍可能出现重名，最终由保存时的条件写入防止覆盖。

**核对更新。** 重新发现时，已登记工具可按需查看描述、输入和输出声明的差异。管理页只合并勾选的字段，保留原工具名、映射、分组、开关、超时和副作用设置。使用当前工具和来源的条件头保存，有变化时重新核对。上游声明含无法无损登记的小数时，该工具列入 `issues`，同页其他工具仍可登记。

**登记。** 核对候选的来源、远程名、输入输出声明及读写属性。通过 `POST /tools` 提交 `name` 和 `config`，将预览响应中的 `source_etag` 原样放入请求头。

```http
If-Source-Match: "00000000-0000-4000-8000-000000000102"
```

例如 JSON 中的 `"source_etag":"\"00000000-0000-4000-8000-000000000102\""` 解码后即为该头的值，保留双引号。手工登记时可从 `GET /sources/shipping_mcp` 的响应头获取来源 ETag。编辑或启停 MCP 工具时，`GET /tools/{id}` 同时给出工具自身的响应头 `ETag` 和正文中的 `source_etag`，分别填入 `If-Match` 和 `If-Source-Match`。来源变化后需重新发现并确认。发现失败、预览为空或取消登记都不改变工具表。

#### 从 OpenAPI 选择操作

先确认 HTTP 来源和目标分组已登记。`POST /admin/v1/openapi/preview` 接受 JSON，整个请求上限为 1 MiB。`document` 可以是内联对象或原始 JSON、块式 YAML 文本。两种模式只能选一个。

| 请求字段 | 使用场景 |
| --- | --- |
| `source_key`、`document`、`group_name` | 按路径出现顺序枚举文档中的操作。优先从 operationId 生成公开名，缺省时使用方法和路径 |
| `source_key`、`document`、`operations` | 选择 1–200 个不同的方法与路径组合，每项明确给出 `method`、`path`、`name` 和 `group_name` |

例如，在项目根目录使用[订单文档](../../examples/orders.openapi.json)只预览查询操作。下面的命令仅调用管理接口，未发起订单请求。

```bash
jq -n --slurpfile spec examples/orders.openapi.json \
  '{source_key:"orders_api",document:$spec[0],operations:[{method:"GET",path:"/orders/{order_id}",name:"query_order",group_name:"orders"}]}' |
  curl -fsS -H "Authorization: Bearer $MCP_ADMIN_TOKEN" -H 'Content-Type: application/json' \
  --data-binary @- 'http://127.0.0.1:8765/admin/v1/openapi/preview?limit=20'
```

**预览结果。** `items` 的每项包含 `name`、`method`、`path`、`status`、`config` 和 `changes`。同名且来源、方法、路径一致为 `existing`，返回当前 `etag`、`current_group`、`current_enabled` 和发生变化的字段，例如 `input_schema.required`。其他映射占用该名称、候选重名或同名存量配置无法读取时标记 `conflict`，不签发更新用的 ETag。请修正原配置或改名后重新预览。同页的其他候选仍可查看，异常声明占用的字节仍计入读取上限。新增项为 `new`。无法转换的操作列在 `issues`，按文档中的 JSON Pointer 定位。

每份文档最多 8192 项。分页使用 `limit` 和 `cursor`，沿用相同正文及字段顺序，游标绑定来源 ETag 和文档，修改任一项后需从头预览。页面按操作数切分，仅有错误的页也可能返回 `next_cursor`。文档版本或顶层结构无效时整次返回 422。仅可转换项参与名称冲突判定，每页最多额外核对 200 个跨页同名操作，超过上限的未决项会提示单独选择或拆分文档。

**兼容范围。** 支持 OpenAPI 3.0.x 和 3.1.x 的 GET、POST、PUT、PATCH、DELETE。路径、查询参数和业务请求头支持简单标量。JSON 请求体平铺一级对象属性，忽略一级只读字段。`requestBody.required` 单独映射到 `body_required`，缺省为 `false`。可选体内的必填字段通过 `if` 和 `then` 对外声明，传入任一体字段时才检查。仅转换一致的 2xx 成功结果声明，JSON 对象有明确字段时按一级属性投影并排除只写字段。`minProperties` 和 `maxProperties` 按非负整数值校验，`1`、`1.0` 和 `1e0` 含义相同。排除只写字段后仍须满足数量约束。无法保证必填字段、属性数量、枚举或常量约束时，该操作列入 `issues`。

**响应正文。** 网关固定发送 `Accept: application/json`。对于文档中没有内容声明的成功状态，导入会生成 `target.empty_response_statuses`。例如 `[201,202]` 允许这两个状态下的零字节正文返回 `{}`，`"2XX"` 匹配全部成功状态。`[]` 表示必须返回 JSON。手工声明或旧记录未填写时默认 `[204]`。非空正文必须是合法 JSON，未配置字段投影时核对完整返回范围。空正文与必须返回 JSON 的成功声明混用时需手工处理。有副作用的调用失败后请先核对上游结果，网关不会自动重试。

只解析本文件 `#/components/` 下的路径、参数、请求体、响应和 Schema 引用。限制引用链 16 层、Schema 嵌套 24 层和展开后 512 个节点。循环、外部引用、组合类型、正则等不支持的结构按操作报告。服务器、凭据方案、示例和默认值不用于构造请求。

**确认写入。** 预览返回停用草稿，非 GET 操作标为有副作用。确认某项后用其 `config` 逐项 PUT，来源条件使用预览的 `source_etag`。新增发 `If-None-Match: *`，已有项发 `If-Match`，跨组更新另走移动确认。管理页确认更新时已有的启用项也会停用，请核对后重新启用。未选中、预览失败或文档中消失的操作均不会被自动删除。多项 PUT 相互独立，需要整批原子更新时可改用第 2.4 节的 YAML 导入。

#### 浏览业务库并生成工具

部署方先按 [数据库接入](TOOLS.md#接入只读-postgresql)设置 `MCP_DATABASE_BINDINGS` 和独立连接变量。首次 `PUT /sources/inventory_db` 使用 `If-None-Match: *`，只提交连接引用，不填 `secret_ref`。

```json
{"kind":"database","endpoint_ref":"env:INVENTORY_DSN"}
```

使用 `GET /sources/inventory_db/catalog` 读取获准查询和列，不传查询参数。结果含 `source_etag`、`max_rows`、`timeout_ms`、`queries`。每个查询返回 `query_id`、`schema`、`table`、`filters`、`columns` 和 `available`。没有读取权限、缺失或不支持的列显示为 `available=false`、`type=null`，该查询不能在管理页生成草稿。连接异常返回 502，超时返回 504。目录不分页，超出响应上限时返回 413，可减少单来源查询数、缩小列清单或调整 `MCP_MAX_RESPONSE_BYTES`。

在 `inventory` 组下选择查询，用 `POST /tools` 提交 `name=inventory_by_sku` 和以下 `config`，携带目录返回的来源条件 `If-Source-Match`。以下示例将上游列 `sku` 映射到同名入参。

```json
{
  "kind":"database","group_name":"inventory","source_key":"inventory_db",
  "description":"按商品编码查询各仓库存","enabled":false,"side_effects":false,
  "input_schema":{"type":"object","properties":{"sku":{"type":"string"}},"required":["sku"],"additionalProperties":false},
  "target":{"query_id":"inventory_by_sku","params":{"sku":"sku"},"max_rows":2}
}
```

每个筛选列绑定一个不同的必填参数，`properties` 和 `required` 必须与所有参数名一致。无筛选条件时传 `params: {}`。行数上限为 1–1000，工具不能超过来源上限。工具只可声明 `side_effects=false`。每个参数必须显式声明 `string`、`integer` 或 `boolean`。整数、布尔列分别使用后两种类型，其余支持的列均使用字符串。精确小数 `numeric` 同样声明为 `{"type":"string"}`，输入和结果都采用十进制字符串，例如 `"3.50"`。浮点列 `real` 和 `double precision` 不可用。详见[示例声明](../../examples/database.yaml)和[列权限](DATABASE.md)。

**升级与变更确认。** 目录、来源列表、工具列表和详情返回一致的来源条件。部署方更改查询范围后，旧条件失效。工具列表和详情对受影响项显示 `policy_changed: true`，原启停开关仍保留。未记录查询摘要的旧工具按相同规则处理。即使开关开启，该工具也会暂停预检、发现和执行。仍获批准的查询在工具详情中显示 `database_query`，含查询标识、表、结果列、筛选列和来源限制，不读取业务数据。

1. 核对新范围，旧的小数参数从 `number` 改为 `string`。手动新增或换查询时，管理页读取目录，需要业务库可连接。管理 API 和 YAML 只检查部署声明与连接配置。
2. 使用最新的工具及来源条件完整 PUT，或通过 YAML 覆盖预览重新确认。单独 PATCH 启用不能确认新范围。恢复原部署配置时，之前已确认的相同范围仍然有效。
3. 紧急停用时，即使绑定已撤销，也可以重新读取当前工具与来源条件，单独 PATCH 停用。

### 2.4 YAML 批量导入

`POST /admin/v1/import` 接收 UTF-8 的 `application/yaml` 原文，最大 1 MiB。顶层按名称组织 `groups`、`sources` 和 `tools`，可只提供其中一类。禁止重复键、YAML 别名或可执行代码。HTTP 默认 `dry_run=true`、`update=false`，两项参数只接受小写的 `true` 或 `false`。

配置中的 `1e-6`、`1.0e-6` 为数字，`"1e-6"` 为字符串。输入或输出声明含小数或科学计数法时，HTTP 预览可返回 `schema_literals`，其中 `number` 和 `string` 分别统计这两类值。预览不会回显这些值。未加引号的 `1e-400` 超出声明范围，作为业务库金额示例时请写成 `"1e-400"`。

```bash
curl -sS -H "Authorization: Bearer $MCP_ADMIN_TOKEN" \
  -H 'Content-Type: application/yaml' --data-binary @examples/local.yaml \
  'http://127.0.0.1:8765/admin/v1/import?dry_run=true&update=false'
```

在空库中执行预览，`examples/local.yaml` 会列出七个待建分组和九个待建工具。时间、计算器和[金融计算工具](FINANCE.md)将启用，文档解析工具保持停用。部署配置见[启用文档解析](TOOLS.md#启用文档解析)。预览执行校验后回滚，返回示例如下。

```json
{
  "created":16,
  "updated":0,
  "skipped":0,
  "dry_run":true,
  "will_enable":[
    "calculate_market_metrics","calculate_performance","calculate_valuation","calculator",
    "convert_timezone","date_calculate","get_current_time","simulate_portfolio"
  ],
  "affected_tools":[],
  "preview_token":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

`will_enable` 列出本次将打开工具开关的名称，以及因分组启用、跨组迁移或重新确认数据库范围而恢复可见的工具。涉及新增或更新数据库工具时，`database_queries` 按来源和查询列出受影响工具及实际表、列和限制。若预览后原分组被停用、待恢复分组的成员来源发生变化或数据库查询范围变化，即使工具本身未修改，旧预览也不能提交。`affected_tools` 列出来源变更前引用该来源的启用工具。同一工具可能出现在两份清单中。实际可用性还取决于分组、处理器和来源配置。

| 模式 | 预览与提交 |
| --- | --- |
| `update=false` | 只添加缺失项，内容相同则跳过，同名不同内容返回 412。正式提交可带 `X-Preview-Token` 复核预览，也可直接提交 |
| `update=true` | 允许覆盖。先用 `dry_run=true&update=true` 预览，确认影响清单后才用 `dry_run=false&update=true` 提交。必须将本次 `preview_token` 原样放在 `X-Preview-Token` 中，缺少返回 428 |

例如，要覆盖已有配置，先用下列命令预览。以下示例使用 `jq` 提取摘要，令牌只用于本次确认。

```bash
url=http://127.0.0.1:8765/admin/v1/import
preview=$(curl -fsS -H "Authorization: Bearer $MCP_ADMIN_TOKEN" \
  -H 'Content-Type: application/yaml' --data-binary @examples/local.yaml \
  "$url?dry_run=true&update=true")
printf '%s\n' "$preview" | jq 'del(.preview_token)'
```

核对新增、替换、跳过数量以及两份工具清单后，使用同一份 YAML 原文提交。

```bash
token=$(printf '%s\n' "$preview" | jq -er '.preview_token')
curl -fsS -H "Authorization: Bearer $MCP_ADMIN_TOKEN" \
  -H "X-Preview-Token: $token" \
  -H 'Content-Type: application/yaml' --data-binary @examples/local.yaml \
  "$url?dry_run=false&update=true"
```

预览令牌绑定 YAML 原文字节、`update` 开关、规范化配置及相关记录的写入条件，包含工具的新旧分组和来源。正文变化（包括换行）、开关变化或相关记录被修改时，原令牌失效。管理页面更改内容或开关后会重新预览。正式导入在同一事务内复核并写入，条件不符返回 412，整批回滚，需重新预览。成功时仅返回 `created`、`updated`、`skipped` 和 `dry_run=false`。未列项保留。

单项保存仍使用第 2 节的条件头。每次启动配置了 `MCP_CONFIG_FILE` 的网关时，网关先检查文件的格式和结构，再校验并补充缺失的声明，已有名称直接跳过。文件中仍保留的旧处理器声明不会覆盖现有记录。详见[文件加载与托管发布](../DESIGN.md#publication)。

### 2.5 登记结果日志

单项保存、单独启停、跨组预览、YAML 导入、启动补录和本地自动发现各记录一条登记结果。管理 API 使用 `request_id` 关联请求日志。通过入口凭证检查并进入登记处理后，非法名称、正文超限、媒体类型或编码错误、解析失败均计入一次失败。被入口凭证拒绝的请求不计入登记。跨组预览记为 `put.tools dry_run=true`，实际保存另记。命令行将统计写到标准错误流，标准输出仍为原有 JSON。日志不含正文、密钥、预览令牌或工具清单。

| 情况 | 计数规则 |
| --- | --- |
| 正常提交 | `unit=record`，按分组、来源和工具记录合计 `created`、`updated` 和 `skipped`，`failed=0` |
| 成功预览 | `dry_run=true`，各计数表示计划变更。预览主动回滚，不能计入实际写入量 |
| 预览响应超限 | 完整响应编码后检查大小，超限返回 413。日志中的计划新增、更新和跳过均为 0，已知的提交项计入 `failed`，`failure=CATALOG_TOO_LARGE` |
| 已知记录数，校验失败或事务回滚 | `unit=record`，整批未生效的提交项都计入 `failed`，含尚未处理的项。前三项均为 0。单项保存失败计 1 |
| 无法确定记录数，如文件不可读、YAML 解析失败或缺少预览条件 | `unit=batch`，`failed=1` 表示整批失败，按批单独统计 |

例如，提交 7 项，执行第一笔写入后事务中止，日志记录 `created=0 updated=0 skipped=0 failed=7`。排查失败原因看 `failure` 错误码。单凭失败数量无法判断有几条配置写错。

### 2.6 在线测试已发布的只读工具

在「工具」列表或工具详情中点「测试」。在「MCP 服务器 → 管理 → 发现的工具」中，已发布且声明一致的工具也可从列表和「查看」弹窗进入。桌面端左栏保留工具详情，右栏独立填写测试参数。窄屏点击「收起测试」返回详情。

- 每次展开测试面板时，页面会核对已保存工具的所属分组。分组停用或状态无法确认时，「运行测试」保持禁用，工具自身开关不变。恢复分组后，收起并重新展开面板即可复核。若提交前分组被其他人停用，网关仍会拒绝执行，页面会重新检查分组状态。
- 参数表来自已保存的 `input_schema`。必填项优先展示。未填的选填项不提交，默认值作为提示展示。枚举和布尔值从下拉框选择，对象与数组使用 JSON。需要传空字符串、显式 `null` 或额外字段时可切换至 JSON。
- 点击「运行测试」后才实际调用一次，可能使用上游额度。测试不会保存左侧草稿、启用工具或发布工具。停止等待和关闭弹窗会结束浏览器等待，已送达上游的请求可能继续执行。页面不自动重试，关闭详情后清空本次输入与结果。
- 仅管理员可以使用 `POST /admin/v1/tools/{id}/test`。携带详情的 `If-Match`，非本地工具另带 `If-Source-Match`。两个条件均须使用从管理详情获取的原始带引号值。正文只接收 `arguments` 对象。下例为自定义搜索工具，参数以该工具已发布的声明为准。

```json
{
  "arguments": {
    "query": "Python tutorial",
    "objective": "查找 Python 官方入门教程",
    "numResults": 1
  }
}
```

网关按 ID 查询可执行定义，同时校验工具和来源条件。只读标记、分组、开关、上游可用性、调用超时和结果校验沿用 MCP 调用规则。未满足条件返回 428，定义已变更返回 412，工具不可用或非只读返回 409。HTTP 200 时根据 `result.isError` 判断调用结果，`result.content[0].text` 保存完整结果字符串。响应包含 `request_id` 和 `elapsed_ms`，日志按 `tools/test` 记录，不记录参数和结果正文。

### 2.7 查看工具失败记录

进入「工具 → 失败记录」，用工具名、请求 ID 或错误码筛选。点击「刷新」获取最新记录，不会再次调用工具。在线测试返回 `result.isError=true` 时，测试面板直接展示 `diagnostic`，无需再翻日志。

管理员可调用 `GET /admin/v1/tool-failures`。响应 `items` 按完成时间倒序排列，`limit` 为保留上限。每个网关进程仅在内存保留最近 200 条 `tools/call` 和 `tools/test` 失败记录，重启后清空。入口凭证检查之前的失败不计入工具调用。客户端令牌无法读取记录，普通 MCP 结果不附带诊断信息。

| 字段 | 用途 |
| --- | --- |
| `time`、`tool`、`method`、`request_id` | 按 UTC 时间、公开工具名、调用入口和请求 ID 关联请求日志。页面按浏览器本地时间展示 |
| `status`、`failure` | 网关 HTTP 状态和对外错误码。即使 HTTP 200，MCP 也可能返回执行失败 |
| `stage`、`cause`、`message` | 失败阶段、诊断码和排查建议。握手阶段的认证失败应先检查服务凭据，调用阶段的 403 应核对相应工具权限 |
| `upstream_http`、`rpc_code`、`upstream_code` | 已收到的上游 HTTP 状态、JSON-RPC 错误码和可识别的数字业务错误码。没有相应信息时为 null |
| `summary` | 仅管理员可见的上游错误短句或本地参数校验提示。含地址、疑似凭据、回显参数或不适合展示的内容会被省略。文本归类仅作排查线索 |
| `elapsed_ms`、`timeout_ms`、`dispatched` | 网关总耗时、工具实际时限和 MCP 调用是否已通过发送前检查。超时时应向提供方核对业务执行结果 |

## 3. 第四期 · 身份、权限与来源绑定

> 本节及第 4 节为规划接口。当前实例没有按客户端分配工具或凭据的功能。

| 资源 | 读写方法 | 行为 |
| --- | --- | --- |
| `/clients`、`/clients/{client_id}` | GET、POST 集合，PATCH 单项 | 新客户端没有业务权限。停用客户端后，下一个请求不得使用其身份 |
| `/principals`、`/principals/{principal_id}` | GET、POST 集合，PATCH 单项 | 仅允许修改名称和启停状态。创建身份与签发凭证分开 |
| `/principals/{principal_id}/credentials` | GET、POST | 创建时提交 `expires_at`，指定未来时间或 `null`。响应 201 仅一次返回令牌，附 `Cache-Control: no-store`。后续查询只列元数据 |
| `/credentials/{credential_id}` | DELETE | 轮换时先签发新凭证，切换调用方后撤销旧凭证。撤销立即影响后续请求，重复撤销返回 204 |
| `/clients/{client_id}/grants` | GET、PUT | GET 返回授权集合及 `grants_revision` 对应的 ETag。PUT 带 `If-Match` 整体替换，工具名与组名取并集。空集合撤权，禁止通配符 |
| `/clients/{client_id}/bindings/{source_key}` | GET、PUT | 首次创建携带 `If-None-Match: *`，后续修改或停用携带该绑定的 `If-Match`。只能绑定可访问且已登记的端点和密钥引用 |

例如，读取授权得到 `ETag: "1"` 后，用 `If-Match: "1"` 提交以下授权集合。

```json
{"tool_ids":["ec937455-b7ca-44e1-8359-7a5772ecf174"],"group_names":["orders"]}
```

按单个工具授权时使用工具 UUID。按分组授权时，后续加入该组并启用的工具遵循分组授权。

```json
{"enabled":true,"endpoint_ref":"env:TEAM_A_ORDERS_URL","secret_ref":"env:TEAM_A_ORDERS_TOKEN"}
```

## 4. 第四期 · 调试、统计与审计

> 以下平台级调试与审计接口尚未开放。已有的单工具管理测试请使用 `POST /admin/v1/tools/{id}/test`。

`POST /debug/calls` 按工具名查询当前定义。服务端先检查操作者的调试权限，再检查目标客户端对工具和来源的实际访问权。对有副作用的工具，展示确认界面，取消时不发请求，明确确认后才传 `confirm_side_effects: true`。服务端以当前记录的副作用标志为准。

```json
{
  "client_id":"00000000-0000-4000-8000-000000000201",
  "name":"query_order",
  "arguments":{"order_id":"A100","lang":"zh"},
  "confirm_side_effects":false
}
```

调试执行经过同一工具调度路径。HTTP 200 表明取得执行终态，按 `outcome` 区分成功、异常和超时。响应带请求标识、耗时和已脱敏的结果。拒绝执行返回非成功状态码。调试不自动重试。记录中 `principal_id` 始终为实际操作者，`client_id` 是目标客户端。

| 接口 | 时间范围与过滤条件 | 输出 |
| --- | --- | --- |
| `GET /calls` | 按 `started_at`，支持 `client_id/name/source_key/channel/outcome/request_id` | 每次调用一条终态记录，包含耗时和错误码。无请求或响应正文 |
| `GET /stats` | 按 `started_at`，支持 `client_id/name/source_key/channel` | 返回当前过滤范围的计数、成功率和耗时分位数 |
| `GET /audits` | 按 `occurred_at`，支持 `client_id/principal_id/request_id/action/decision` | 记录操作者、资源、决策和原因。可按同一 `request_id` 与调用记录关联 |

三个接口必传带时区的 `from` 和 `to`，包含起点，不含终点。调用记录和统计默认按业务渠道 `business` 筛选，显式指定 `debug` 可查调试记录，`diagnostic` 可查诊断。分页列表使用 `limit` 和不透明的 `cursor`，响应 `next_cursor` 为空时结束。游标绑定过滤条件及可见范围，调用记录按起始时间和请求 ID 倒序，审计按事件时间和审计序号倒序。

查询和统计按完整公开名精确过滤。仅可识别为 `tools/call` 的请求纳入业务统计。网关拒绝外层错误或无权访问的调用时记 `rejected`，缺失或无效的名称记 `null`。分派至工具适配器后即计执行，工具校验字段失败记 `error`。

`executed = success + error + timeout`，`total = executed + rejected`。成功率为成功数除以执行数，耗时分位数只统计已执行的请求。执行数为零时，成功率和分位数均返回 `null`。例如 8 次成功、1 次异常、1 次超时和 2 次拒绝得到 `total=12`、`executed=10`、`success_rate=0.8`。

## 5. 失败语义

失败响应采用 `{"code":"PRECONDITION_FAILED","message":"当前记录已经变更，请重新读取。","request_id":"00000000-0000-4000-8000-000000000001"}`。不返回内部堆栈、上游原始报错、凭证明文或摘要。

| HTTP | 条件 | 客户端处理 |
| --- | --- | --- |
| 400、413、422 | 请求格式无效、内容超限或配置不合法 | 按错误位置修正或缩小输入。预览中的单项问题见 `issues` |
| 401、403、404 | 缺少有效凭证、操作未获授权、资源不存在或跨域不可见 | 不允许客户端切换目标 ID 来改变权限 |
| 409 | 发现时已读页面发生变化，或第四期调试缺少副作用确认 | 从第一页重新预览。调试不得自动重试 |
| 412、428 | 写入条件失效、影响范围未确认或缺少必要条件头 | 重新读取目标和来源 ETag、核对最新清单，或重新预览 YAML |
| 502、503 | 上游预览失败或超限、注册库不可用 | 预览失败不影响现有工具。写入结果未知时重新读取当前记录 |
