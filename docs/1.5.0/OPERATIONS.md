# kora-mcp 1.5.0 上游 MCP 接入与升级

[管理 API 的 OpenAPI 3.1 契约](mcp-servers.openapi.yaml) · [接口示例与时序](DESIGN.md#6-接口设计) · [网关验收场景](PRD.md#5-网关验收场景) · [部署基础设置](../guides/DEPLOY.md)

## 1. 部署边界

kora-mcp 维护服务器、加密凭据、任务、发现项与工具 UUID。网关使用 `MCP_ADMIN_TOKEN` 保护服务器管理接口。限制管理路径的网络访问，使用受保护的传输链路，关闭请求体、密钥和认证头采集。

新版本请执行 006、007、008 迁移并更新运行账户授权，见[网关接入指南](../guides/UPSTREAM.md)。服务器仅由网关管理员操作。[客户端接口](../guides/CLIENT.md)仅提供公开工具目录、全局开关、批查及调用。

## 2. 首次配置

| 环境变量 | 用途 |
| --- | --- |
| `MCP_UPSTREAM_KEYS` | JSON 对象。键为密钥 ID，值为 **32 字节随机密钥的标准 Base64**。所有实例通过相同的库外密钥源注入 |
| `MCP_UPSTREAM_KEY_ID` | 当前写入密钥 ID，例如 `k1`。旧密钥须保留到重加密完成。配置生效时同时派生跨实例的管理游标签名密钥 |
| `MCP_UPSTREAM_TARGETS` | 填 `{"public_https":true}` 允许任意公网 HTTPS 主机及端口。可在同一对象的 `rules` 数组中单独配置内网目标。只填规则数组时仅允许匹配的目标，缺省拒绝 MCP 出站。存量环境来源沿用同一策略 |
| `MCP_UPSTREAM_CA` | 可选。额外信任的 PEM CA 文件路径。容器中需把文件只读挂载到这个路径 |
| `MCP_UPSTREAM_WORKERS` | 每进程默认 4 个任务执行器，可选 0–32。0 同时关闭该进程的调度器。至少保留一个启用执行器的实例，否则只入队 |

例如，部署方仅批准订单服务所在子网。实际部署应按真实域名、端口和网段配置。

```bash
export MCP_UPSTREAM_TARGETS='[{"host":"orders.example.internal","port":443,"cidrs":["10.20.16.0/24"]}]'
export MCP_UPSTREAM_KEY_ID=k1
export MCP_UPSTREAM_WORKERS=4
```

首次可用以下命令生成密钥对象，并把结果直接保存在**库外密钥管理系统**。各实例从同一份安全存储注入 `MCP_UPSTREAM_KEYS`。避免把实际密钥写入仓库或容器镜像。不要在每次启动时重新生成。备份密钥与数据库时分开保管。

```bash
python -c 'import base64,json,secrets; print(json.dumps({"k1":base64.b64encode(secrets.token_bytes(32)).decode()}))'
```

[公网 HTTPS 模式](../guides/UPSTREAM.md#公网-https-和内网上游)按公网地址判断，受限模式按主机、端口和地址段匹配。所有 DNS 返回地址都须在允许的网络内。连接时重新解析、校验并固定目标 IP，TLS 保留原域名校验。拒绝明文 HTTP、回环地址、网关自身地址、链路本地地址、云元数据、重定向及 URL 携带凭据或查询参数。在批准范围内逐台添加服务器无需重启。更改部署策略或库外密钥配置需更新所有进程的环境。

**内网地址需要单独列出网段。** 对于 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`100.64.0.0/10` 和 `fc00::/7`，规则中的 CIDR 必须等于或小于对应地址段，且包含实际目标地址。即使已有 `0.0.0.0/0` 或 `::/0`，也要显式列出所需子网。域名使用合法 DNS 标签，国际化域名在规则中使用 ASCII 编码。网关按规范化后的 IPv6 地址判重。

## 3. 从 1.4.3 升级

命令示例在项目根目录执行。预检可以使用单独的虚拟环境安装新版网关，不影响原进程。以下示例假定已激活目标虚拟环境，未激活时可执行该环境下的 `bin/kora-mcp`。入口与 Compose 路径对照见[旧部署升级](../guides/DEVELOPMENT.md#旧部署升级)。

1. 备份注册库、原部署配置和凭据。使用新程序和原注册库连接，注入旧环境引用与新出站策略。用 `kora-mcp audit-mcp --limit 50` 只读盘点。若 `next_after` 非空，带 `--after 上一页的来源键` 继续。命令兼容 004 和 005，只做绑定及目的地址检查，不发送认证头或调用工具。
2. 处理 `AUTH_REQUIRED`、`INVALID_BINDING`、`TARGET_DENIED` 和 `BINDING_CONFLICT`。如遇 `UNREACHABLE` 或 `TIMEOUT`，先排查 DNS，再重新盘点。匿名来源升级后禁止调用和发现，旧工具及开关留存。按客户端绑定的来源不能直接转成共享凭据。安装 005 前，盘点就会跨页检查旧来源的规范化地址。安装后还会核对已登记服务器。如出现 `ENDPOINT_CONFLICT`，按来源键核对部署配置和原工具映射，处理冲突后再接管。合规的旧 HTTPS Bearer 绑定在接管前仍可使用。移除启动 YAML 中用于新建旧式 MCP 来源的配置，保留普通 HTTP、数据库和本地配置。
3. 进入维护窗口，停旧进程。在项目根目录执行 `.venv/bin/python -m pip install .`，依赖见 [pyproject.toml](../../pyproject.toml)。以迁移账户设置 `MCP_DATABASE_URL`，准备独立的 `MCP_RUNTIME_PASSWORD`，执行 `kora-mcp init-db --provision-runtime`。新库跳过前两步，直接初始化。Compose 的 `migrate` 已走同一流程。自管账户参考[列级权限](DESIGN.md#73-运行账户)。
4. 以 `kora_mcp_runtime` 启动网关，移除运行进程中的迁移凭据。确认 `/readyz` 为 200。初始化可重跑，原工具 UUID、读写属性及开关保留。网关不会自动复制旧环境中的秘密。
5. 逐台接管旧来源。先取来源 ETag，调用 `POST /sources/{source_key}/adoption-impact`，仅传新目标与认证方式。核对冲突和全部工具。无冲突时用 `If-Source-Match`、`X-Impact-Token` 和带 `adopt_source_key` 的新建请求提交完整凭据。接管立即切断原环境连接。随后进行测试、启用、发现和逐项复核，按原工具 UUID 验收。

若需回退，停止新写入和任务执行。恢复升级前备份到隔离库，核对切换后的增量和凭据有效性，再切换应用及数据库。旧程序不能安全读取已接管来源的空 `endpoint_ref`。

## 4. 新接入一台服务器

下表路径均相对 `/admin/v1`。正文使用 UTF-8 JSON，所有 ETag 保留响应中的双引号。下例的凭据仅为占位，实际由网关管理员在私有请求内提交。

```json
{
  "name": "订单查询",
  "prefix": "orders_",
  "connection": {
    "endpoint": "https://orders.example.internal/mcp",
    "auth_type": "bearer",
    "secret": "EXAMPLE_ONLY"
  }
}
```

| 步骤 | 请求和检查 |
| --- | --- |
| 创建 | `POST /mcp-servers` 提交上例，保存返回的 `id` 和 `etag`。初始停用。若使用 API Key，设置 `auth_type=api_key`，网关发送 `X-API-Key` |
| 测试 | `POST /mcp-servers/{sid}/jobs` 带 `If-Match`，正文 `{"kind":"probe"}`。按返回的 `Location` 轮询任务，确认 `status=succeeded`。仅初始化和读取首个工具页 |
| 启用 | 测试成功后 5 分钟内，带 `If-Match` 调用 `POST /mcp-servers/{sid}/impact`，正文 `{"action":"enable"}`。核对预览后，用相同条件和 `X-Impact-Token` 调用 `PATCH /mcp-servers/{sid}/enabled`，正文 `{"enabled":true}` |
| 首次发现 | 保存启用响应中的新 `etag`。轮询 `GET /mcp-jobs/{job_id}`，完整发现成功且服务器 `catalog_ready=true` 后才可登记。周期发现默认关闭，手动发现提交 `{"kind":"discover"}` |
| 选择 | `GET /mcp-items?server_id={sid}&status=new` 分页查询，按 `GET /mcp-items/{iid}` 核对声明。准备已存在的分组、唯一公开名和读写属性。建议名不合法或已被占用时 `suggested_name` 为空，需另填。停用工具仍占用公开名 |
| 发布 | `POST /mcp-servers/{sid}/publications` 携带 `If-Source-Match`，值取候选的 `source_etag`。按[批量示例](DESIGN.md#64-批量登记和更新)一次提交同一台服务器的 1–50 项。任一项失败整批回滚 |
| 使用 | 新工具默认停用。使用工具 `tool_etag` 和来源 `source_etag` 分别作为 `If-Match`、`If-Source-Match`，通过原工具接口启用。网关路径为 `PATCH /tools/{id}`。确保分组也启用 |

## 5. 故障和轮换

- **就绪检查**　若 `/healthz` 正常而 `/readyz` 返回 503，检查注册库连接、迁移、工具身份保护触发器和[运行账户权限](DESIGN.md#73-运行账户)。启用执行器时还要核查任务进度、暂存写入和清理函数权限。关闭执行器的实例仍须能取消任务并清空租约。
- **普通编辑**　缩短服务器 `timeout_ms` 后 `verified` 变为假，启用前须重新测试，否则返回 `409 TEST_REQUIRED`。在线服务器保留开关和清单。保存相同的周期设置不会重排发现时间。探活任务与其恢复任务的租约都过期时，已到期的完整发现仍可在下一轮调度入队。
- **紧急停用**　带当前 `If-Match` 提交 `{"enabled":false}`。不依赖凭据可解密，不改工具自身开关。已经发出的请求无法撤回。超时表示结果未知，网关不重发业务请求。
- **凭据写入**　只用 `secret` 传递上游凭据。服务器地址、名称、前缀、工具公开名和分组名均不得包含凭据。登记或移组发现冲突时返回 `422 INVALID_CONFIG`。移组预览和保存均检查目标组名。库外密钥缺失时无法移组，仍可紧急停用。
- **认证异常**　`initialize`、`notifications/initialized` 或 `tools/list` 收到 401/403 会阻断整台服务器。业务调用在初始化时遇到认证拒绝，网关会取消该服务器正在运行的探活或发现，清空暂存。已经排队的任务保留。仅此后启动并成功完成的完整发现能解除阻断。单项 `tools/call` 收到 401/403 时只影响该次调用，返回 `UPSTREAM_ERROR` 并提示核查该工具的权限。
- **连接异常**　初始化通知返回 404 等失败状态或传输失败时，网关停止本次会话，不再发起工具调用或读取清单。DNS 解析失败或连接失败记为 `UNREACHABLE`，解析或读取超时记为 `TIMEOUT`，两者的健康状态均为 `unreachable`。遇到 `TARGET_DENIED` 时核查目标策略和解析结果。网络故障或分页失败保留上次完整清单。
- **调用结果**　如果上游已收到请求而网关结果处理繁忙，返回 `result.isError=true` 和 `TOOL_UNAVAILABLE`。业务结果可能已经生效，请向接口提供方核实，避免直接重试。
- **声明变化**　`changed`、`missing`、`review` 暂停分派。`changed_paths` 中的 `/read_only_hint` 表示上游读写提示有变化或与已发布属性冲突。上游随后撤回变动时，差异可能为空，待确认状态仍保留。上游消失后重现须复核，审批时核对工具 UUID、工具 ETag 和发现项 ETag。服务器变更会使旧来源条件失效。遇到 412 请重新读取并核对。
- **上游令牌轮换**　先停用，通过 `action=connection` 预览新目标和认证类型，再携带条件及影响令牌 `PUT /mcp-servers/{sid}/connection`。更换地址时必须提交不同的凭据，沿用原值返回 422。无法解密原凭据进行核对时返回 503，原连接保持不变。保存后重新测试、启用和发现。更换地址或认证方式需逐项复核。
- **加密密钥轮换**　先让所有实例读到新旧密钥，再切换 `MCP_UPSTREAM_KEY_ID`，旧游标和未提交预览需重新取得。用运行账户重复执行 `kora-mcp rekey-mcp --limit 50`，直到 `remaining=0`。它以新 nonce 重新加密一批当前凭据，保留上游令牌、服务器 ETag 和工具 UUID。核验备份恢复方案后再退役旧密钥。
- **调度**　查看 `GET /mcp-jobs` 的排队时长和 `error_code`。任务租约 30 秒，每 10 秒续约。失效后从第一页重新尝试一次。已开始的任务即使取消或租约过期也记录耗时。健康检查约每 300 秒一次，启用定时发现的默认间隔为 600 秒。调度器每小时检查超过 30 天的终态任务和终态任务遗留的暂存行，每批分别最多清理 500 条。满批时会在下一轮调度继续清理。单台上游离线不影响网关实例探针。

## 6. 开发验证

在项目根目录执行 `python -m pip install -e '.[dev]'` 安装可编辑包。管理页测试还需 Node.js、`playwright-core` 和 Chrome，浏览器路径用 `CHROME_PATH` 指定。

`MCP_TEST_DATABASE_URL` 指向**一次性** PostgreSQL 16 测试库，`MCP_TEST_PROVISION_DSN` 指向独立测试集群的权限验证库。测试会写入注册表、验证迁移和调整测试角色，禁止使用部署库。

```bash
python -m unittest discover -s tests -t .
node --test tests/integration/ui/*.test.cjs
```

浏览器测试需要 `playwright-core` 和由 `CHROME_PATH` 指定的 Chromium。网关集成测试通过 MCP SDK 与受控模拟上游交互，另外使用临时 TLS 监听器验证证书和主机名。按环境验收时，还要在受信网络中用实际服务验证 DNS、私有 CA 与凭据权限。
