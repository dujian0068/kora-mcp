# 在网关接入富途和自定义 MCP 服务

**服务器和凭据仅由网关管理员维护。** 连接、授权、工具发现和选择发布全部在 kora-mcp 完成。客户端只接触已发布的工具。部署方将网关的管理令牌、注册库、日志、配置、出站代理及 CLI 限制在管理环境内。客户端不持有管理令牌、数据库账号或第三方凭据。

[客户端接入说明](CLIENT.md) · [网关管理契约](../1.5.0/mcp-servers.openapi.yaml) · [迁移 006](../../src/kora_mcp_store/migrations/006_upstream_auth.sql) · [迁移 007](../../src/kora_mcp_store/migrations/007_withdraw_tool.sql)

已有网关部署了密钥和出站策略时，直接从[管理页接入](#2-在管理页接入)。首次启用远程 MCP 参见[库外密钥与出站配置](CONFIGURATION.md#启用远程-mcp)。连接和发现异常先查服务器任务，发布后的调用异常见[排障指南](TROUBLESHOOTING.md)。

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
| `MCP_UPSTREAM_OAUTH_REDIRECT_URI` | [公网授权](#公网授权)使用精确匹配的 HTTPS 地址。本机 127.0.0.1 管理页及 CLI 使用回环地址，无需设置 |

### 公网 HTTPS 和内网上游

启用 `public_https` 后，网关可以连接任意公网 HTTPS 上游。添加公网服务器时，直接在管理页填写地址和凭据，无需逐个登记域名或端口，也无需重启。只有网关管理员能配置上游。此策略不改变客户端访问网关的认证、独立网页读取工具的域名清单或系统防火墙。

要启用该策略，设置 `MCP_UPSTREAM_TARGETS='{"public_https":true}'`。Mac 启动器从下文的 JSON 文件读取同一配置。管理端、任务进程和工具调用端必须使用一致的策略。服务地址、OAuth 发现和授权请求仍需通过 HTTPS 与证书校验，禁止重定向。请核对填入的服务地址，凭据会发给该上游。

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

[富途出站配置示例](../../examples/upstream-targets.json)只允许 `mcp.futunn.com` 与 `webapi.futunn.com` 的 HTTPS 443 端口。要接入其他服务，请按需合并已有规则。网关还会检查服务地址、发现元数据及授权端点，固定已核对的解析地址，校验证书并拒绝重定向。

新部署可以在启动前导入示例。密钥、数据库、管理令牌等环境按上表配置。

```bash
export MCP_UPSTREAM_TARGETS="$(cat examples/upstream-targets.json)"
MCP_DATABASE_URL="$RUNTIME_DSN" .venv/bin/kora-mcp serve
```

使用仓库的 Mac 启动器时，出站策略来自 `~/.local/share/kora-mcp/private/upstream.targets.json`。同一个网关进程监听本机 HTTP 和内网 HTTPS。本机管理使用独立管理令牌，内网只提供带客户端令牌的工具接口。更新项目目录后还需要同步部署副本并重启一次网关。详见[Mac 单进程部署](DEPLOY.md#mac-单进程部署)和[接入说明](CLIENT.md)。

## 2. 在管理页接入

1. 打开[本机管理页 → MCP 服务器](http://127.0.0.1:8765/admin/#servers)，用网关管理令牌登录。通过 Mac 启动器部署时，管理令牌存放在部署目录的 `private/admin.token`。请勿用客户端令牌或上游凭据登录。
2. 在服务卡片里选择一个入口。预设已固定地址和认证方式。高级设置可指定超时、工具建议名前缀和定时发现间隔。
   - **富途**　点「授权并接入」，允许本站弹窗。保持管理页打开，在同一浏览器中登录富途，只授权 `quote:read`。回调完成后自动返回。网关在测试、发现或调用前按需续期，收到两小时有效期和刷新令牌时会在最后一分钟开始尝试刷新。若刷新凭据已失效，按下文重新授权。
   - **自定义 MCP**　填写名称和不含查询串、片段及凭据的 HTTPS 服务地址。选择「普通」或「附加请求头」并按服务商要求选择主认证方式。使用静态凭据时单独输入原始密钥。不要粘贴完整链接或 JSON 配置。修改地址或认证方式会清空凭据。使用 OAuth 时需填写申请范围。
3. 网关先保存停用的服务器，再测试连接。新的空服务器通过测试后自动启用并完整发现工具。可在「任务记录」查看结果。停止等待不会撤销已提交的后台任务。测试失败时直接打开这条记录，检查设置或更新凭据，不要重复创建。
4. 在「发现的工具」按名称或状态筛选。点单项「发布」，或勾选当前页的多项并点「核对并发布」。首次发布时，网关按每个工具的发现描述自动填写「公开说明」，过滤已识别的来源署名和链接。可以直接修改，没有可用草稿时请手动填写。核对更新时保留已发布的说明，可点「使用最新发现的说明」替换草稿。请核验公开内容、参数和读写属性，选择或新建分组，只对已确认只读的工具提交发布。自动发现不会自动发布或接受后续变更。
5. 若要立即调用，勾选「发布后启用新增工具」并确保分组已启用。工具发布与启用分开执行，若部分启用失败，按提示到「工具」页核对开关，无需重复发布。需要持久绑定时，客户端保存已发布工具的 UUID，调用时只传公开名。
6. 到「工具」页点击「测试」，填写最小的一组有效参数并运行。核对业务结果后，再从目标客户端按公开名调用。实际执行可能消耗配额。

### 主认证选哪一种

| 服务端要求 | 管理页配置 | 网关发出的认证信息 |
| --- | --- | --- |
| Bearer 令牌 | Bearer Token，输入令牌原文 | `Authorization: Bearer <令牌>` |
| 固定的 API Key 头 | API Key | `X-API-Key: <密钥>` |
| 固定的查询参数 `token` | URL Token，地址栏只填不带查询串的 URL | 发送请求时拼接 `token` 参数 |
| 浏览器授权 | OAuth 浏览器授权，填写所需权限范围 | 由网关换取访问令牌，按 Bearer 发送 |

按上游要求选择主认证。若上游要求其他名称的查询参数，当前的 `query_token` 无法替代。附加请求头适合在主认证之外再向同一地址提供代理或服务需要的字段。

### 附加请求头

「普通」模式只发送选定的主认证。「附加请求头」模式在此基础上增加手动填写的 Key 和 Value。例如，自建 WebSearch 通过 Cloudflare Access 提供服务，同时要求 MCP 令牌，可以这样填写。

| 位置 | 填写内容 |
| --- | --- |
| 服务类型、服务器名称 | 自定义 MCP、WebSearch |
| 服务地址 | 自建服务的 HTTPS 入口，例如 `https://search.example.org/mcp` |
| 连接模式 | 附加请求头 |
| 认证方式、MCP 令牌 | 选择 Bearer Token，填写 MCP 令牌原文。网关自动发送 `Authorization: Bearer <令牌>` |
| 第一行 | Key 填 `CF-Access-Client-Id`，Value 填 Cloudflare 服务令牌的 Client ID |
| 点「＋ 添加请求头」后的第二行 | Key 填 `CF-Access-Client-Secret`，Value 填同一服务令牌的 Client Secret |

点「连接并发现工具」。每台服务器单独保存一组请求头，测试、发现和调用都只发往配置的 MCP 地址。网关不会把它们发送到 OAuth 授权、元数据或令牌端点。使用 OAuth 时，附加请求头也会用于 MCP 入口的初次认证探测。

- 允许 1 至 16 行。Key 以字母或数字开头，可含英文字母、数字、点、下划线或短横线，最多 64 个字符。检查重复和保留名时忽略大小写，并将点、下划线视为短横线。
- Value 限 1 至 4096 个可见 ASCII 字符，可含内部空格。附加请求头合计上限 8192 字节，计入每行的分隔符和换行。禁止重复配置主认证头或覆盖 Host、Cookie、MCP 会话头和转发控制头等保留字段。
- Key 在私有管理详情中可见。Value 与主凭据一并加密，读取时不返回。改动服务地址、认证方式或 Key 后请重新填写对应的值。轮换时，先停用服务器，点「更新凭据」或「重新授权」，核对 Key 并填写全部新值。切回「普通」并保存会移除原有附加请求头。仅修改普通设置会保留已有凭据。

### 选择和发布工具

**批量选择。** 「全选本页」会选中当前页中可发布或可核对更新的工具，最多 50 项。已同步、已下架、被阻断或标记为写入的工具自动跳过。取消勾选可移除单项，点击「清空选择」可全部取消。翻页、重新筛选或切换服务器后需重新选择。全选不会自动发布，上游未标记读写的工具仍需核实。

**富途行情。** 在「管理 → 发现的工具」中选择「常用行情」，可从四个上游标明只读的工具中选择。`quote_stock_quote` 查询实时报价，`quote_market_snapshot` 查询行情快照，`quote_cur_kline` 和 `quote_history_kline` 分别查询当前和历史 K 线。「全部只读行情」按 `quote_` 前缀及只读声明筛选。筛选可叠加搜索和发现状态，页脚显示第几页、总页数与匹配数。勾选并核对后才会发布。发现列表可以含账户工具，能否调用取决于[富途授权范围](https://open.futunn.com/zh-cn/mcp-docs/authentication)及相关市场权限。

**核对输入和输出**　在「MCP 服务器」的工具详情展开「最新发现」。有声明变更时，可与「当前已发布」对照。工具管理页展示已发布的字段、类型、必填性和说明。托管工具的参数随发现和发布更新，编辑表单只允许调整分组、超时和开关。

**调整超时**　新发布工具默认勾选「跟随服务器超时」。在「MCP 服务器」的高级设置中修改超时（秒）后，所有跟随该服务器的工具同步调整。若某个工具需要更长时间，在「工具管理 → 编辑」取消勾选，填写毫秒数并保存。比如服务器为 30 秒，单个工具可填 `60000` 等待 60 秒。重新勾选即可恢复跟随。重新发布会保留这一选择。客户端本身的等待时间也应足够长。

输入声明为 `{"type":"object","properties":{}}` 时可以传空对象 `{}`。缺少 `outputSchema` 代表上游未声明返回结构，执行后仍可返回业务数据。部分工具在 `fields` 入参里描述可返回的列，页面会单独展示这段说明，不据此推断必返字段或添加校验规则。

**核对公开工具名**　可以直接沿用上游工具名。客户端和模型可以看到公开工具名，可能据此推断服务商。需要隐去品牌时，可以在首次发布前另取全局唯一的名称。工具名与分组名均不得包含凭据。

**选择目标分组**　分组名可以含上游标识，例如 `FUTU_quotes`。客户端的工具列表和详情会原样展示分组名。请勿在分组名中填写凭据。同一批次的新增工具共用一个目标分组。可以选择已有分组，也可以点「新建分组」直接创建并选用，已填写的说明会保留。若发布校验失败，整批工具均不会发布，已单独创建的分组会保留。

**更换凭据**　打开原服务器的「管理」。若服务器仍在运行，先点「停用」。已停用时，静态认证直接点「更新凭据」，OAuth 点「重新授权」。连接测试通过后点「启用」，核对受影响的工具，等待完整发现成功后再验证调用。已发布工具保留 UUID 和开关。声明变化的工具须单独复核。

**富途授权范围**　富途预设仅申请行情查询 `quote:read`。[富途的令牌响应示例](https://open.futunn.com/zh-cn/api/overview/getting-started)在权限字段中还包含账户限定项。网关仅对富途的只读行情预设接受一个 `accid:数字` 限定项，随凭据加密保存。续期时若富途省略整个 `scope` 字段，沿用上次的范围。若明确返回了范围，已绑定的账户和权限必须保持一致。额外交易权限、写入权限、多账户以及[代表所有已授权账户的 `accid:*`](https://open.futunn.com/zh-cn/api/qa/common)均会被拒绝。

若接入时报 `422 FORBIDDEN`，请查看页面显示的具体原因。授权码只能使用一次。未创建连接时，从「富途」重新发起，选择一个账户和行情查询即可。排查时只提供错误原因及请求 ID，切勿转发回调地址、授权码、Token 或请求体。

**本机授权**　请使用 `http://127.0.0.1:8765/admin/`。经 SSH 转发时使用浏览器所在机器的实际转发端口。管理页依照该端口生成回调，公网配置不影响本机或 CLI。授权时请允许弹窗和同源 `BroadcastChannel` 通信。

### 公网授权

按浏览器地址栏中的域名、端口和部署前缀设置 `MCP_UPSTREAM_OAUTH_REDIRECT_URI`，重启网关后刷新管理页。以下每个部署只选择一个回调地址。

| 管理页 | 代理可转发的路径 | 回调地址 |
|---|---|---|
| `https://admin.example.org/admin/` | 根路径部署 | `https://admin.example.org/oauth/callback` |
| `https://example.org/gateway/admin/` | 管理目录及独立回调 | `https://example.org/gateway/oauth/callback` |
| `https://example.org/gateway/admin/` | 仅管理目录 | `https://example.org/gateway/admin/index.html` |

代理把外部前缀剥离后转发到网关。保留浏览器发给 `GET /admin/v1/mcp-profiles` 的 `X-MCP-Admin-Base` 请求头。它携带以 `/admin/` 结尾的外部目录，仅供匹配预设。若代理改写 Host 和协议，网关侧使用 `http://127.0.0.1` 回环入口。保留外部 Host 的 HTTPS 入口应正确配置允许的 Host 和可信代理的协议转发。

回调地址必须能直接接收 GET，保留查询串，避免登录跳转和规范化路径重定向。带 `state`、`code` 或 `error` 的 `admin/index.html` 请求只加载专用回调页，普通访问仍显示管理登录页。回调脚本和样式从同一部署前缀下的 `admin/` 加载。关闭代理及日志平台对回调查询串、请求体和认证头的采集。只在受信的管理域上部署。管理接口仍需独立令牌。

若弹窗未出现，检查预设接口的 `redirect_uri` 是否与上表对应，并确认浏览器允许弹窗。若已在上游完成确认但页面超时，检查回调页面是否能加载 `oauth-callback.js`，以及原管理窗口是否仍然打开。排障时请勿分享带授权码的 URL。

### 远程网页搜索

如果某个搜索服务支持 Streamable HTTP，可在「自定义 MCP」填写服务商提供的 HTTPS 地址。选择匹配的认证方式并完成发现。只发布实际需要的工具，核对公开名称及参数声明。网关不会根据域名自动选择认证方式。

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

### 自定义服务

```bash
.venv/bin/kora-mcp connect custom --name 内部查询 --endpoint https://data.example.org/mcp --auth bearer
.venv/bin/kora-mcp connect custom --name WebSearch --endpoint https://search.example.org/mcp --auth bearer --with-headers
.venv/bin/kora-mcp connect custom --name 资料库 --endpoint https://docs.example.org/mcp --auth oauth2 --scope documents:read
```

命令行会提示输入原始凭据，输入时不回显。使用 `--with-headers` 时按提示逐行填写 Key 和隐藏的 Value，留空 Key 结束。静态认证可用 `--stdin` 读取原始凭据。当两个选项同时使用时，从标准输入读取形如 `{"secret":"<主凭据>","extra_headers":{"X-Client-Id":"<值>"}}` 的 JSON 对象。不要将密钥写入命令行参数。

支持 Streamable HTTP。静态凭据可以选择 `bearer`、固定请求头 `api_key`（`X-API-Key`）或固定查询参数 `query_token`（`token`）。OAuth 凭据始终使用 Bearer 请求头。自定义 OAuth 服务须采用同源授权服务、公开客户端动态注册、S256、授权码以及带过期时间的令牌响应。仅富途预设可以使用指定的跨域授权主机。旧 SSE 入口、stdio 和需要密钥的私有客户端不在此接入流程内。

## 4. 用命令行挑选并发布工具

首次连接自动测试、启用服务器、完整分页发现。命令返回 `server_id`、发现数量和前 20 项示例。**发现的工具默认不发布。** 按需查询候选，只登记核对过的只读工具。以下以富途公开的 `quote_stock_quote` 为例。先在网关创建并启用分组 `market`。将服务器 UUID 保存为 `SERVER_ID`，用第一条命令查找目标，将其发现项 UUID 保存为 `ITEM_ID`。用第二条命令核对已发现的声明，将返回的 `item_etag` 原样保存为 `ETAG`（含双引号）。

```bash
.venv/bin/kora-mcp upstream tools "$SERVER_ID" --search quote_stock_quote
.venv/bin/kora-mcp upstream show "$ITEM_ID"
.venv/bin/kora-mcp upstream publish "$ITEM_ID" --name market_quote --group market --item-etag "$ETAG" \
  --description "按证券代码查询实时报价" --read-only --enable
```

发布前核实实际行为和输入输出。若 `item_etag` 已失效，重新读取差异后再决定是否发布。省略 `--enable` 时工具保持停用。分组关闭也会阻止调用。发布结果返回 `tool_id`，由客户端绑定。分页列表可传 `--cursor` 继续。网关 CLI 和网关管理员看到的是私有内容，请勿将发现结果发给客户端。

公开工具名和分组名可以含上游标识。公开说明仍不得包含已识别的上游标识。Schema 说明里的来源信息会被移除，影响字段名或约束时拒绝登记。若结果含匹配的服务器名称、域名或预设品牌，则整次返回通用错误，避免改写业务值。该检查可能拦截同名业务文本，无法保证识别所有别称或消除由行情内容推断供应商的可能。发布前仍须核对所有公开字段及实际响应。

## 5. 命令行维护与排查

日常检查按需选择连接测试或完整发现。

```bash
.venv/bin/kora-mcp upstream probe "$SERVER_ID"
.venv/bin/kora-mcp upstream discover "$SERVER_ID"
```

只有需要更换凭据或重新授权时才执行下面的操作。停用会阻断该服务器的所有关联工具。确认影响后执行，启用前请把核对过的工具数量填入 `REVIEWED_COUNT`。

```bash
.venv/bin/kora-mcp upstream disable "$SERVER_ID"
.venv/bin/kora-mcp connect futu --replace "$SERVER_ID"
.venv/bin/kora-mcp upstream tools "$SERVER_ID"
.venv/bin/kora-mcp upstream enable "$SERVER_ID" --confirm-count "$REVIEWED_COUNT"
```

以上以富途重新授权为例。自定义服务更换凭据时，在原来的 `connect custom` 命令后加上 `--replace "$SERVER_ID"`。首次测试失败且无需更换凭据，可以使用 `connect futu --resume "$SERVER_ID"` 重试。更换连接只接受已停用的同地址服务器。已有关联工具时不会自动恢复服务。逐项核对后以实际数量确认启用。上游声明变化后，先 `upstream show`，再 `upstream confirm "$ITEM_ID" --item-etag "$ETAG" --description "已核对的公开说明"`。保留原工具 UUID 和读写属性。

| 提示 | 排查方向 |
| --- | --- |
| `TARGET_DENIED` | 检查 HTTPS、重定向及 DNS 结果。公网模式下，内网地址仍需单独配置。仅允许指定目标时，还要检查主机、端口和网段 |
| 管理入口 401 或 404 | 检查使用的是管理入口且管理令牌有效。业务身份不能读取服务器配置，内网入口可能只开放调用与批查 |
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
        G->>S: initialize 仅在 MCP 地址使用附加请求头
        G->>S: 获取受保护资源元数据，不带附加请求头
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
    G->>D: 保存停用服务器，主凭据与附加请求头一起加密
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
    G->>S: 携带主认证与可选的附加请求头调用一次
    G-->>K: 公开结果或通用错误
```

`mcp_oauth_flow` 的密文绑定流程 ID 与目标地址，有效期十分钟。授权码仅用于一次交换。网关在数据库事务外请求上游，使用 `mcp_server_secret.refresh_id` 与 `refresh_until` 协调多进程刷新。刷新与探活、发现、执行共用同一连接。更换凭据会清除旧租约，迟到的响应不能覆盖新凭据。刷新失败不会自动重放已发出的 `tools/call`。服务端 OAuth 流程参考 [MCP Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)。
