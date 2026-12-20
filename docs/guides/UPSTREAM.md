# 在网关接入富途、Tushare 和其他远程 MCP

**服务器和凭据仅由网关管理员维护。** 连接、授权、工具发现和选择发布全部在 kora-mcp 完成。客户端只接触已发布的工具。部署方将网关的管理令牌、注册库、日志、配置、出站代理及 CLI 限制在管理环境内。客户端不持有管理令牌、数据库账号或第三方凭据。

[客户端接入说明](CLIENT.md) · [网关管理契约](../1.5.0/mcp-servers.openapi.yaml) · [迁移 006](../../src/kora_mcp_store/migrations/006_upstream_auth.sql) · [迁移 007](../../src/kora_mcp_store/migrations/007_withdraw_tool.sql)

## 1. 安装与部署

在网关项目根目录安装新版代码。已有环境沿用原有注册库、上游加密密钥及运行账户密码。安排维护窗口，停旧进程后执行迁移。使用独立的迁移账户和运行账户。

```bash
.venv/bin/python -m pip install -e .
MCP_DATABASE_URL="$OWNER_DSN" .venv/bin/kora-mcp init-db --provision-runtime
```

迁移 006 保留工具、服务器 UUID 及旧凭据。它扩展认证方式和密文容量，新增刷新租约及临时授权表。迁移命令可重复执行。仅升级代码时，旧数据库不满足就绪检查。迁移 007 增加按条件删除工具的函数，需要刷新运行账户授权。

[迁移 008](../../src/kora_mcp_store/migrations/008_inherit_timeout.sql) 增加工具超时继承开关。升级时保留已有工具的时间，更新运行账户授权后再启动网关。

| 变量 | 配置位置与用途 |
| --- | --- |
| `MCP_TOKEN` | 客户端令牌。非回环监听必填，回环监听留空时允许匿名使用业务接口 |
| `MCP_ADMIN_TOKEN` | 网关管理令牌。管理页、私有 API、命令行使用同一个值。未配置时私有管理关闭。禁止下发给客户端 |
| `MCP_UPSTREAM_KEY_ID`、`MCP_UPSTREAM_KEYS` | [库外密钥](../1.5.0/OPERATIONS.md#2-首次配置)。所有网关进程一致，旧密钥须保留至重加密及进行中的授权结束 |
| `MCP_UPSTREAM_TARGETS` | 远程 MCP 的 HTTPS 出站策略。可允许全部公网 HTTPS，或指定主机、端口与网段。留空拒绝全部 MCP 出站。更改策略后重启所有网关进程 |
| `MCP_UPSTREAM_WORKERS` | 至少一个管理实例配置大于零，负责执行测试、发现及清理过期授权 |
| `MCP_ADMIN_URL` | 仅在 CLI 端设置，默认 `http://127.0.0.1:8765/admin/v1`，远程只允许 HTTPS，必须直连网关管理入口 |
| `MCP_ADMIN_TOKEN_FILE` | CLI 可从本机文件读取管理令牌。优先于 CLI 环境中的 `MCP_ADMIN_TOKEN` |
| `MCP_UPSTREAM_OAUTH_REDIRECT_URI` | 远程管理页使用同源 HTTPS 地址，例如 `https://admin.example.org/oauth/callback`。本机 127.0.0.1 管理页及 CLI 使用回环地址，无需设置 |

### 公网 HTTPS 和内网上游

这台 Mac 的网关允许从内网连接任意公网 HTTPS 上游。添加公网服务器时，直接在管理页填写地址和凭据，无需逐个登记域名或端口，也无需重启。只有网关管理员能配置上游。此策略不改变客户端访问网关的认证、独立网页读取工具的域名清单或系统防火墙。

其他部署要启用相同策略，可以设置 `MCP_UPSTREAM_TARGETS='{"public_https":true}'`。Mac 启动器从下文的 JSON 文件读取同一配置。管理端、任务进程和工具调用端必须使用一致的策略。服务地址、OAuth 发现和授权请求仍需通过 HTTPS 与证书校验，禁止重定向。请核对填入的服务地址，凭据会发给该上游。

若还需连接一台内网 MCP 服务，用 `rules` 单独声明它的主机、端口和网段。例如下面的规则同时允许所有公网 HTTPS 和指定内网上游。

```json
{
  "public_https": true,
  "rules": [
    {"host": "orders.example.internal", "port": 8443, "cidrs": ["10.20.16.0/24"]}
  ]
}
```

每次连接都会重新解析域名并检查全部返回地址，存在未获准的地址就拒绝连接。即使配置了内网规则，网关自身、回环、链路本地和云元数据地址也不可访问。

### 仅允许指定目标

直接使用规则数组或将 `public_https` 设为 `false`，可以限定公网与内网的访问范围。开启公网访问时，`rules` 中现有的公网规则不会限制其余公网域名或端口。

[两个服务的出站配置示例](../../examples/upstream-targets.json)仅允许四个精确主机的 443 端口，兼容公网 IPv4 和 IPv6 地址变动。保留现有出站规则时，合并数组并去重。只接 Tushare Token 时只需 `api.tushare.pro`。Tushare 浏览器授权另需 `tushare.pro`。富途需要 `mcp.futunn.com` 与 `webapi.futunn.com`。服务地址、发现元数据及授权端点都受策略限制，固定已核对的解析地址，校验证书并拒绝重定向。

新部署可以在启动前导入示例。密钥、数据库、管理令牌等环境按上表配置。

```bash
export MCP_UPSTREAM_TARGETS="$(cat examples/upstream-targets.json)"
MCP_DATABASE_URL="$RUNTIME_DSN" .venv/bin/kora-mcp serve
```

这台 Mac 的启动器读取 `~/.local/share/kora-mcp/private/upstream.targets.json`。同一个网关进程监听本机 HTTP 和内网 HTTPS。本机管理使用独立管理令牌，内网只提供带客户端令牌的工具接口。更新项目目录后还需要同步部署副本并重启一次网关。详见[Mac 单进程部署](DEPLOY.md#mac-单进程部署)和[接入说明](CLIENT.md)。

## 2. 在管理页接入

1. 打开[本机管理页 → MCP 服务器](http://127.0.0.1:8765/admin/#servers)，用网关管理令牌登录。这台 Mac 可用 `pbcopy < "$HOME/.local/share/kora-mcp/private/admin.token"` 复制令牌。粘贴后清空剪贴板。网关管理令牌只用于登录。
2. 在服务卡片里选择一个入口。预设已固定地址和认证方式。高级设置可指定超时、工具建议名前缀和定时发现间隔。
   - **富途**　点「授权并接入」，允许本站弹窗。保持管理页打开，在同一浏览器中登录富途，只授权 `quote:read`。回调完成后自动返回。网关在测试、发现或调用前按需续期，收到两小时有效期和刷新令牌时会在最后一分钟开始尝试刷新。若刷新凭据已失效，按下文重新授权。
   - **Tushare**　从[个人中心复制官方配置](https://tushare.pro/document/1?doc_id=553)。在遮蔽输入框粘贴 Token、完整 URL 或仅含一个服务的 `mcpServers` JSON，点「连接并发现工具」。页面只把拆分后的 Token 和无查询串的地址提交给网关。不要把 Token 填到名称、公开说明或分组里。
   - **自定义 MCP**　填写 HTTPS 服务地址和认证方式。OAuth 还需填写申请范围。
3. 网关先保存停用的服务器，再测试连接。新的空服务器通过测试后自动启用并完整发现工具。可在「任务记录」查看结果。停止等待不会撤销已提交的后台任务。测试失败时直接打开这条记录，检查设置或更新凭据，不要重复创建。
4. 在「发现的工具」按名称或状态筛选。点单项「发布」，或勾选当前页的多项并点「核对并发布」。首次发布时，网关按每个工具的发现描述自动填写「公开说明」，过滤已识别的来源署名和链接。可以直接修改，没有可用草稿时请手动填写。核对更新时保留已发布的说明，可点「使用最新发现的说明」替换草稿。请核验公开内容、参数和读写属性，选择或新建分组，只对已确认只读的工具提交发布。自动发现不会自动发布或接受后续变更。
5. 若要立即调用，勾选「发布后启用新增工具」并确保分组已启用。工具发布与启用分开执行，若部分启用失败，按提示到「工具」页核对开关，无需重复发布。客户端通过已发布的工具 UUID 绑定。

**批量选择。** 「全选本页」会选中当前页中可发布或可核对更新的工具，最多 50 项。已同步、已下架、被阻断或标记为写入的工具自动跳过。取消勾选可移除单项，点击「清空选择」可全部取消。翻页、重新筛选或切换服务器后需重新选择。全选不会自动发布，上游未标记读写的工具仍需核实。

**富途行情。** 在「管理 → 发现的工具」中选择「常用行情」，可从四个上游标明只读的工具中选择。`quote_stock_quote` 查询实时报价，`quote_market_snapshot` 查询行情快照，`quote_cur_kline` 和 `quote_history_kline` 分别查询当前和历史 K 线。「全部只读行情」按 `quote_` 前缀及只读声明筛选。筛选可叠加搜索和发现状态，页脚显示第几页、总页数与匹配数。勾选并核对后才会发布。发现列表可以含账户工具，能否调用取决于[富途授权范围](https://open.futunn.com/zh-cn/mcp-docs/authentication)及相关市场权限。

**核对输入和输出**　在「MCP 服务器」的工具详情展开「最新发现」。有声明变更时，可与「当前已发布」对照。工具管理页展示已发布的字段、类型、必填性和说明。托管工具的参数随发现和发布更新，编辑表单只允许调整分组、超时和开关。

**调整超时**　新发布工具默认勾选「跟随服务器超时」。在「MCP 服务器」的高级设置中修改超时（秒）后，所有跟随该服务器的工具同步调整。若某个工具需要更长时间，在「工具管理 → 编辑」取消勾选，填写毫秒数并保存。比如服务器为 30 秒，单个工具可填 `60000` 等待 60 秒。重新勾选即可恢复跟随。重新发布会保留这一选择。客户端本身的等待时间也应足够长。

输入声明为 `{"type":"object","properties":{}}` 时可以传空对象 `{}`。缺少 `outputSchema` 代表上游未声明返回结构，执行后仍可返回业务数据。部分工具在 `fields` 入参里描述可返回的列，页面会单独展示这段说明，不据此推断必返字段或添加校验规则。

**核对公开工具名**　可以直接沿用 `tavily_crawl`、`tavily_search` 等原名。客户端和模型可以看到公开工具名，可能据此推断服务商。需要隐去品牌时，可以在首次发布前另取全局唯一的名称。工具名与分组名均不得包含凭据。

**选择目标分组**　分组名可以含上游标识，例如 `tushare` 或 `FUTU_quotes`。客户端的工具列表和详情会原样展示分组名。请勿在分组名中填写凭据。同一批次的新增工具共用一个目标分组。可以选择已有分组，也可以点「新建分组」直接创建并选用，已填写的说明会保留。若发布校验失败，整批工具均不会发布，已单独创建的分组会保留。

**更换凭据**　在原服务器点「管理 → 停用」。确认影响后点「重新授权」或「更新凭据」。连接测试通过后点「启用」，核对受影响的工具，等待重新发现完成。已发布工具保留 UUID 和开关。声明变化的工具须单独复核。

**富途授权范围**　富途预设仅申请行情查询 `quote:read`。[富途的令牌响应示例](https://open.futunn.com/zh-cn/api/overview/getting-started)在权限字段中还包含账户限定项。网关仅对富途的只读行情预设接受一个 `accid:数字` 限定项，随凭据加密保存。续期时若富途省略整个 `scope` 字段，沿用上次的范围。若明确返回了范围，已绑定的账户和权限必须保持一致。额外交易权限、写入权限、多账户以及[代表所有已授权账户的 `accid:*`](https://open.futunn.com/zh-cn/api/qa/common)均会被拒绝。

若接入时报 `422 FORBIDDEN`，请查看页面显示的具体原因。授权码只能使用一次。未创建连接时，从「富途」重新发起，选择一个账户和行情查询即可。排查时只提供错误原因及请求 ID，切勿转发回调地址、授权码、Token 或请求体。

**授权回调**　请使用 `http://127.0.0.1:8765` 访问本机管理页。浏览器须允许弹窗和同源 `BroadcastChannel`。远程部署需将管理页面及 `/oauth/callback` 放在同一受信 HTTPS 域名，配置完全匹配的回调地址。反向代理及日志平台应关闭回调查询串、请求体和令牌采集。管理令牌不会发往第三方，注册库中的访问令牌和刷新令牌不会返回页面。

### 远程网页搜索

在「自定义 MCP」使用下表中的地址与认证方式。启用公网 HTTPS 后可直接接入。仅允许指定目标的部署需要先为选定的主机放行 HTTPS 443。手动填写时，在访问凭据框粘贴原始密钥，网关负责添加请求头。不要把密钥写进公开工具说明。

| 服务 | 服务地址 | 网关认证方式 | 可优先核对的工具 |
| --- | --- | --- | --- |
| [Tavily](https://docs.tavily.com/documentation/mcp) | `https://mcp.tavily.com/mcp/` | [Bearer Token](https://github.com/tavily-ai/tavily-mcp#readme)，填写 Tavily API Key | `tavily_search` 搜索、`tavily_extract` 提取网页 |
| [Exa](https://exa.ai/mcp) | `https://mcp.exa.ai/mcp` | API Key，网关通过 `X-API-Key` 发送 | `web_search_exa` 搜索、`web_fetch_exa` 读取网页 |

**接入 Exa**　在「自定义 MCP → 服务地址」粘贴 `https://mcp.exa.ai/mcp`。页面会自动选择「API Key（X-API-Key）」并在名称为空时填入 `Exa`。在 [Exa 控制台](https://dashboard.exa.ai/api-keys) 创建密钥，将原始值粘贴到「访问凭据」，点击「连接并发现工具」。网关按照 [Exa 官方说明](https://exa.ai/docs/get-started/exa-mcp)使用 `X-API-Key` 请求头发送密钥。若手头已有仅带 `exaApiKey` 的官方地址链接，也可直接粘贴，页面会在本地拆出密钥并清除查询串。

发现完成后，选择 `web_search_exa` 或 `web_fetch_exa`，核对公开名、说明、分组和读写属性。需要立即开放调用时勾选「发布后启用新增工具」，再确认发布。

**粘贴 Tavily 链接**　在「自定义 MCP → 服务地址」直接粘贴 [Tavily 官方完整链接](https://docs.tavily.com/documentation/mcp)，格式为 `https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-YOUR_API_KEY`。请使用自己的密钥，示例占位符不会提交。也可以在访问凭据框粘贴该链接。页面仅识别官方主机与路径，要求 `tavilyApiKey` 是唯一参数。确认地址、名称和认证方式后点「连接并发现工具」。

页面会将链接拆成不含参数的服务地址和遮蔽显示的密钥，自动选择 Bearer Token。网关使用 [Tavily 支持的 Authorization 请求头](https://github.com/tavily-ai/tavily-mcp#readme)发送凭据。修改地址会清除自动提取的密钥。管理 API 和 CLI 仍需分别提供干净的服务地址和凭据。

Exa 的公共端点提供限流的免密访问，当前网关要求托管的上游提供凭据。两个服务的工具及权限以实际发现结果为准。只需要搜索时，仅发布搜索工具。公开名可按业务用途填写，例如 `search_articles`，与已有工具名保持唯一。替换旧工具后，检查客户端绑定及参数声明。

调用远程搜索或提取工具会将关键词或网址发给上游，可能消耗账户额度。独立的本地 `web_fetch` 仍按 `MCP_WEB_ALLOWED_HOSTS` 校验网址，该清单不控制第三方服务自行读取的网页。

## 3. 用命令行连接

在有浏览器的管理终端运行。以下 Mac 示例使用已有的网关管理令牌文件。其他环境通过安全配置注入 `MCP_ADMIN_TOKEN` 即可。CLI 不需要数据库密码或库外密钥。

```bash
export MCP_ADMIN_TOKEN_FILE="$HOME/.local/share/kora-mcp/private/admin.token"
.venv/bin/kora-mcp upstream list
```

### 富途

```bash
.venv/bin/kora-mcp connect futu
```

在[富途官方授权页](https://open.futunn.com/zh-cn/mcp-docs/authentication)核对登录账号，仅勾选 `quote:read`。预设只申请行情读取，不申请持仓、下单、撤单或修改自选权限。网关按[富途官方地址](https://open.futunn.com/zh-cn/mcp-docs/overview)发起发现，使用公开客户端动态注册、授权码和 PKCE S256，获得短期令牌后按需刷新。拒绝授权、授权超时、授权范围超出申请值都会停止接入。

### Tushare

登录后在个人中心复制 MCP Server 配置。可以直接运行第一条命令，隐藏输入 Token、完整官方 URL 或单行 JSON。若复制了多行 JSON，可在 Mac 运行第二条。两条任选其一，避免把凭据直接写到命令行、日志或聊天里。

```bash
.venv/bin/kora-mcp connect tushare
pbpaste | .venv/bin/kora-mcp connect tushare --stdin
```

[官方配置](https://tushare.pro/document/1?doc_id=553)中的 `https://api.tushare.pro/mcp/?token=...` 会在 CLI 侧拆分。只接受一个服务、指定 HTTPS 主机、准确的 `/mcp/` 路径和唯一的 `token` 参数。拒绝其他目标、附带命令、额外查询参数及重复字段。网关持久化不带查询串的地址和单独加密的凭据。发起最终请求时在传输层加入 URL 编码的 `token`。第三方及其 TLS 终止点能看到该参数，需关闭完整 URL 采集。请及时清除含凭据的剪贴板内容。

也可以尝试 `.venv/bin/kora-mcp connect tushare --auth oauth2`，按该服务公布的元数据申请 `mcp:tools`。第三方是否允许动态注册及授予权限，取决于其服务策略和实际账号。用同一地址只能登记一台服务器。

### 自定义服务

```bash
.venv/bin/kora-mcp connect custom --name 内部查询 --endpoint https://data.example.org/mcp --auth bearer
.venv/bin/kora-mcp connect custom --name 资料库 --endpoint https://docs.example.org/mcp --auth oauth2 --scope documents:read
```

支持 Streamable HTTP。静态凭据可以选择 `bearer`、固定请求头 `api_key`（`X-API-Key`）或固定查询参数 `query_token`（`token`）。OAuth 凭据始终使用 Bearer 请求头。自定义 OAuth 服务须采用同源授权服务、公开客户端动态注册、S256、授权码以及带过期时间的令牌响应。跨域授权目前按两家服务的预设映射核验，不能借助上游元数据任意指定其他主机。旧 SSE 入口、stdio 和需要密钥的私有客户端不在此接入流程内。

## 4. 用命令行挑选并发布工具

首次连接自动测试、启用服务器、完整分页发现。命令返回 `server_id`、发现数量和前 20 项示例。**发现的工具默认不发布。** 按需查询候选，只登记核对过的只读工具。将下面的大写变量替换为命令返回的 UUID。先在网关管理页创建并启用公开分组 `market`，也可以使用已有分组。

```bash
.venv/bin/kora-mcp upstream tools "$SERVER_ID" --search daily
.venv/bin/kora-mcp upstream show "$ITEM_ID"
.venv/bin/kora-mcp upstream publish "$ITEM_ID" --name market_daily --group market \
  --description "按证券代码和交易日期查询日线行情" --read-only --enable
```

发布前核实实际行为和输入输出。推荐将 `show` 返回的 `item_etag` 传给 `--item-etag`，防止复核后的声明被覆盖。省略 `--enable` 时工具保持停用。分组关闭也会阻止调用。发布结果返回 `tool_id`，由客户端绑定。分页列表可传 `--cursor` 继续。网关 CLI 和网关管理员看到的是私有内容，请勿将发现结果发给客户端。

公开工具名和分组名可以含上游标识。公开说明仍不得包含已识别的上游标识。Schema 说明里的来源信息会被移除，影响字段名或约束时拒绝登记。若结果含匹配的服务器名称、域名或预设品牌，则整次返回通用错误，避免改写业务值。该检查可能拦截同名业务文本，无法保证识别所有别称或消除由行情内容推断供应商的可能。发布前仍须核对所有公开字段及实际响应。

## 5. 命令行维护与排查

```bash
.venv/bin/kora-mcp upstream probe "$SERVER_ID"
.venv/bin/kora-mcp upstream discover "$SERVER_ID"
.venv/bin/kora-mcp upstream disable "$SERVER_ID"
.venv/bin/kora-mcp connect futu --replace "$SERVER_ID"
.venv/bin/kora-mcp upstream tools "$SERVER_ID"
.venv/bin/kora-mcp upstream enable "$SERVER_ID" --confirm-count "$REVIEWED_COUNT"
```

以上以富途重新授权为例。轮换 Tushare Token 使用 `connect tushare --replace "$SERVER_ID"`。首次测试失败且无需更换凭据，可以使用 `connect futu --resume "$SERVER_ID"` 重试。更换连接只接受已停用的同地址服务器。已有关联工具时不会自动恢复服务。逐项核对后以实际数量确认启用。上游声明变化后，先 `upstream show`，再 `upstream confirm "$ITEM_ID" --item-etag "$ETAG" --description "已核对的公开说明"`。保留原工具 UUID 和读写属性。

| 提示 | 排查方向 |
| --- | --- |
| `TARGET_DENIED` | 检查 HTTPS、重定向及 DNS 结果。公网模式下，内网地址仍需单独配置。仅允许指定目标时，还要检查主机、端口和网段 |
| `UNAUTHORIZED`、`ADMIN_DISABLED` | 核对网关管理令牌及管理路径 |
| `OAUTH_UNSUPPORTED`、`OAUTH_FLOW_INVALID` | 动态注册、权限、回调端点、授权是否过期或已使用 |
| `AUTH_FAILED`、`FORBIDDEN` | Token、授权范围、账号权限，必要时停用后重新授权 |
| 首次发现未完成 | 检查任务执行器、清单大小及工具定义。首次完整发现成功前不允许分派 |

## 6. 请求和存储边界

```mermaid
sequenceDiagram
    participant A as 网关管理页或本机 CLI
    participant G as kora-mcp
    participant D as PostgreSQL
    participant P as 第三方授权服务
    participant S as 远程 MCP
    participant K as 客户端
    alt OAuth 授权
        A->>G: POST /admin/v1/mcp-oauth/start
        G->>S: initialize 和受保护资源发现
        G->>P: 发现元数据并动态注册
        G->>D: 保存加密的临时授权上下文
        G-->>A: 一次性流程 ID 和授权网址
        A->>P: 浏览器登录和授权
        P-->>A: 回调收到授权码和 state
        A->>G: POST /admin/v1/mcp-servers 提交一次性授权证明
        G->>D: 原子消费流程并检查有效期
        G->>P: 用授权码和 PKCE 验证值交换令牌
    else 静态凭据
        A->>G: POST /admin/v1/mcp-servers 提交干净地址与凭据
    end
    G->>D: 保存停用服务器及加密凭据
    A->>G: 测试并启用服务器
    G->>S: 初始化并分页列工具
    A->>G: 核对并发布公开名称与说明
    K->>G: 按 UUID 批查已绑定工具
    K->>G: 按公开名调用工具
    opt 令牌即将过期
        G->>D: 取得单服务器刷新租约
        G->>P: 刷新令牌
        G->>D: 按租约条件保存新令牌
    end
    G->>S: 携带上游凭据调用一次
    G-->>K: 公开结果或通用错误
```

`mcp_oauth_flow` 的密文绑定流程 ID 与目标地址，有效期十分钟。授权码仅用于一次交换。网关在数据库事务外请求上游，使用 `mcp_server_secret.refresh_id` 与 `refresh_until` 协调多进程刷新。刷新与探活、发现、执行共用同一连接。更换凭据会清除旧租约，迟到的响应不能覆盖新凭据。刷新失败不会自动重放已发出的 `tools/call`。服务端 OAuth 流程参考 [MCP Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)。
