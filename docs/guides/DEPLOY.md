# kora-mcp 网关部署与验收

[首次运行](../../README.md#快速开始) · [配置参考](CONFIGURATION.md) · [排障指南](TROUBLESHOOTING.md)

**客户端和管理员分别认证。** 客户端访问协议、批查与公开工具目录时使用 `MCP_TOKEN`，网关私有管理使用 `MCP_ADMIN_TOKEN`。非回环监听必须设置客户端令牌。详见[接入边界](CLIENT.md)。

**升级已有网关**　请先备份注册库、部署环境与密钥，按 [1.5.0 升级步骤](../1.5.0/OPERATIONS.md)盘点旧 MCP 来源。停旧实例后，用迁移账户执行 `init-db --provision-runtime`，应用 [004](../../src/kora_mcp_store/migrations/004_tool_identity.sql)、[005](../../src/kora_mcp_store/migrations/005_mcp_servers.sql)、[006](../../src/kora_mcp_store/migrations/006_upstream_auth.sql)、[007](../../src/kora_mcp_store/migrations/007_withdraw_tool.sql) 和 [008](../../src/kora_mcp_store/migrations/008_inherit_timeout.sql) 并刷新运行账户授权。Compose 的 `migrate` 会执行该步骤。首次回填 UUID 会持有表锁，建议安排维护窗口。旧程序不能直接复用已接管来源的新库。

**适用范围**　当前版本可以在本机或受控内网进行 Kora 联调和只读业务试用。首次建议只启用时间、计算和经核对的查询工具。网关独立运行，无需安装 Kora 或 Redis。

| 你的环境 | 操作顺序 |
| --- | --- |
| 新机器，使用 Docker Compose | 第 1 节启动，直接到第 3 节验收 |
| 已有 PostgreSQL，直接运行 Python | 第 2 节启动，再按第 3 节验收 |
| Kora 和网关部署在不同机器 | 先在网关本机验收，再按第 4 节配置内网入口，从 Kora 所在网络复测 |
| 需要注册上游或更新已有实例 | 第 5 节接入工具，第 6 节备份与回退，第 7 节排障 |

**上线限制**

- 有权访问公开工具目录的客户端可以控制工具的全局开关。仅向受信客户端开放该目录。只需执行工具的内网监听可以只放行 `/mcp` 和 `/agent/v1/tools/resolve`。
- **仅分派明确声明为只读的工具。** 写入工具可以登记和启停，无法通过 MCP 执行或在线测试。管理员仍须核实上游的实际行为。若 `$ref` 在同一对象上自引用或互相循环，上游可能已经执行，网关才返回 `OUTPUT_INVALID`。试用时优先使用简单、明确的输出字段，只允许只读上游。遇到超时或结果校验失败，先核对上游记录，避免自动重放。

以下命令在 `kora-mcp` 项目根目录下执行。两种部署方式任选一种。文中的 `127.0.0.1:8765` 指网关宿主机的默认访问地址。

## 1. 用 Docker Compose 从空库启动

准备 Docker、Compose v2、curl 和 Python 3。宿主机的 Python 只用来生成随机值。网关镜像使用 Python 3.13，注册库使用 PostgreSQL 16。首次构建需要能拉取基础镜像和安装 [Python 依赖](../../pyproject.toml)。

### 1.1 生成并保管配置

首次执行以下命令生成仅当前用户可读写的 `.env`。文件已存在时命令会停止，请检查并复用原配置。请勿把文件提交到仓库、发给 Agent 或贴进工单。

```bash
python3 - <<'PY'
import os, secrets
keys = ("POSTGRES_PASSWORD", "MCP_RUNTIME_PASSWORD", "MCP_TOKEN", "MCP_ADMIN_TOKEN")
with open(".env", "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
    for key in keys:
        print(f"{key}={secrets.token_hex(32)}", file=out)
PY
```

| 变量 | 用途 | 交给谁 |
| --- | --- | --- |
| `POSTGRES_PASSWORD` | 首次创建注册库所有者 `gateway`，之后供迁移使用 | 数据库和迁移任务 |
| `MCP_RUNTIME_PASSWORD` | 配置受限账户 `kora_mcp_runtime`，网关通过 `PGPASSWORD` 使用 | 迁移任务与网关 |
| `MCP_TOKEN` | 访问 `/mcp`、批查及公开工具目录，含全局启停 | 网关和受信任的 Agent |
| `MCP_ADMIN_TOKEN` | 维护来源、分组和工具 | 网关和部署管理员 |

四个值分开保存。无需私有管理功能时可留空 `MCP_ADMIN_TOKEN`。此时私有管理接口关闭，业务身份仍能访问公开目录及其全局开关。避免在同一终端保留其他环境的同名变量。调整宿主机端口时，在 `.env` 写入 `MCP_PUBLISHED_PORT=8766`，同步修改宿主机和 Kora 的访问地址，容器内仍用 8765。

### 1.2 启动并确认三个服务的状态

```bash
docker compose --env-file .env -f deploy/compose.yaml config --quiet
docker compose --env-file .env -f deploy/compose.yaml up -d --build
docker compose --env-file .env -f deploy/compose.yaml ps -a
```

[compose.yaml](../../deploy/compose.yaml) 按以下顺序启动。等 `gateway` 显示 `healthy` 再执行第 3 节。

| 服务 | 正常状态 | 作用 |
| --- | --- | --- |
| `registry` | `healthy` | 使用命名卷 `registry` 保存工具、分组与来源。数据库端口未发布到宿主机 |
| `migrate` | `Exited (0)` | 检查或创建核心表、补分组索引并配置运行账户。成功后退出 |
| `gateway` | `healthy` | 以运行账户连接注册库，按启动文件补齐缺项，以 `/readyz` 判断就绪 |

默认只发布 `127.0.0.1:8765`。[本地配置](../../examples/local.yaml) 在新库中登记六个业务工具，启用 `calculator`、`get_current_time`、`convert_timezone`、`date_calculate`。网页读取和文档解析默认停用。保留 `.env`、Compose 项目名和数据库卷，后续重启复用原数据。若要自行登记全部业务工具，可在首次启动前设置 `MCP_CONFIG_FILE=`，验收时换用自己的工具名。

## 2. 用 Python 连接已有 PostgreSQL

准备 Python 3.11+、PostgreSQL 16+ 和一个已创建的专用数据库。本例使用本机库 `kora_mcp` 与迁移账户 `gateway_owner`。如果数据库在其他主机，替换两处连接地址，按部署环境配置数据库证书和连接参数。Python 进程不自动读取 Compose 的 `.env`。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m pip check
```

### 2.1 仅用迁移账户初始化

在迁移终端通过部署环境注入 `PGPASSWORD`（迁移账户密码）和 `MCP_RUNTIME_PASSWORD`（独立的运行账户密码）。迁移账户要能创建 schema、角色并授权。

```bash
MCP_DATABASE_URL='postgresql://gateway_owner@127.0.0.1:5432/kora_mcp' \
  .venv/bin/kora-mcp init-db --provision-runtime
```

首次成功返回 `{"created": true, "runtime_role": "kora_mcp_runtime"}`。已有库返回 `created: false` 也正常。重复执行 `--provision-runtime` 会重设该角色的密码。角色名在整个 PostgreSQL 集群中唯一，共用集群时由 DBA 分配独立角色，去掉 `--provision-runtime` 并按[数据库权限说明](DATABASE.md)授权。前三期无需执行第四期的 `002_access.sql`。

### 2.2 用运行账户启动

另开运行终端或配置进程管理器。将 `PGPASSWORD` 设为上一步保存的**运行账户密码**，注入 `MCP_TOKEN` 和可选的 `MCP_ADMIN_TOKEN`。不要向进程传入迁移账户凭据。

```bash
export MCP_DATABASE_URL='postgresql://kora_mcp_runtime@127.0.0.1:5432/kora_mcp'
export MCP_CONFIG_FILE=examples/local.yaml
export MCP_HOST=127.0.0.1
export MCP_PORT=8765
.venv/bin/kora-mcp serve
```

常驻服务应以普通用户运行，工作目录设为项目根目录，启动命令使用虚拟环境中 Python 的绝对路径。停机发送 `SIGTERM`，给进程留出在途调用和资源清理时间。只启动进程而未配置注册库时，初始化与 ping 仍可用，`/readyz` 会返回 503。

## 3. 从进程到工具调用逐步验收

### 3.1 在网关宿主机检查进程与注册库

```bash
export GATEWAY_URL=http://127.0.0.1:8765
curl -fsS "$GATEWAY_URL/healthz"
curl -fsS "$GATEWAY_URL/readyz"
```

| 检查 | 成功结果 | 失败时的处理 |
| --- | --- | --- |
| `GET /healthz` | HTTP 200，`{"status":"ok"}` | 检查进程、监听地址和端口。持续失败时再考虑重启 |
| `GET /readyz` | HTTP 200，`{"status":"ready"}` | 503 时先停止向该实例分配流量，检查迁移、运行账户权限和停服状态 |

两个探针均无需令牌。就绪检查验证注册库可读，建表后即使没有工具记录也可以就绪。它不会调用远程服务或业务数据库。

### 3.2 检查 MCP 握手和工具批查

在网关容器中执行握手与 ping。进程自动读取容器配置的客户端令牌。

```bash
docker compose --env-file .env -f deploy/compose.yaml exec gateway kora-mcp check
```

如需验证按 ID 批查，在工具列表核对计算器 UUID 并保存为 `TOOL_ID`。从客户端环境运行以下命令，配置认证时请由环境注入 `MCP_TOKEN`。批查不执行工具。

```bash
export GATEWAY_URL=http://127.0.0.1:8765
TOOL_ID='替换为计算器 UUID'
.venv/bin/kora-mcp check "$GATEWAY_URL/mcp" --ids "$TOOL_ID"
```

应看到 `Resolved: ['calculator']` 和 `Connected to kora-mcp`。批查返回可用并不保证工具允许执行，同时要求 `sideEffects=false`。

### 3.3 从客户端网络实际调用计算器

先按[完整调用示例](../../README.md#2-验证一次完整调用)用 SDK 验证网关，再从实际客户端网络验证同一工具。没有导入示例的实例选择一个已发布的只读工具，先用管理页核对参数。

若需额外验证 Kora 集成，使用装有 Kora 和 MCP SDK 的 Python 环境运行 `python examples/kora_client.py`。示例使用默认 MCP 会话发现并按名称调用 `calculator`，无需配置工具 UUID，预期结果为 `20.00`。也可按 [MCP 调用示例](MCP.md#call)发送请求。依次核对 HTTP 状态、JSON-RPC 顶层错误与 `result.isError`。

#### Mac 单进程部署

此节用于维护已有的双入口部署。首次在 Mac 本机试用可直接按第 1 或第 2 节启动。双入口启动器额外依赖以下部署文件，仓库不附带实际凭据或证书。

| 相对部署目录的路径 | 用途 |
| --- | --- |
| `instance.json`、`app/serve.py` | 监听配置和服务启动器。插件目录 `plugins/` 仅在配置本机模块时使用 |
| `run/`、`private/runtime.password` | PostgreSQL 本地套接字目录和运行账户密码。脚本使用端口 5432、库名 `registry` 和角色 `kora_mcp_runtime` |
| `private/admin.token`、`private/cursor.key` | 私有管理令牌与内容续读签名密钥 |
| `client/gateway.pem`、`client/mcp.token` | 供受信客户端验证 TLS 和访问内网业务入口 |
| `private/server.key` | 服务端 TLS 私钥，始终留在网关 |
| `private/upstream.keys.json`、`private/upstream.targets.json` | 托管 MCP 的库外密钥和出站策略，见[配置步骤](CONFIGURATION.md#启用远程-mcp) |

在 `~/.local/share/kora-mcp` 下，将[启动脚本](../../deploy/macos/serve.py)安装为 `app/serve.py`，与 `src/` 下的 Python 包一同更新。一个 LaunchAgent `local.kora-mcp.gateway` 执行 `.venv/bin/python -B -E -s app/serve.py`，使用部署目录下的绝对路径。迁移时先卸载旧的 `local.kora-mcp.local` 和 `local.kora-mcp.lan`，移除旧启动项，启动命令不再带 `local` 或 `lan` 参数。PostgreSQL 独立运行。

启动器读取 `instance.json` 中的内网 IPv4 地址 `ip`、客户端网段 `network` 和共用端口 `port`。两个监听共用一个应用、一个数据库连接池和一套工具发现任务。可选的 `local_modules` 是 `plugins/` 下的 Python 模块名列表。此处加载的处理器及其别名只在本机可发现、批查和调用。

| 入口 | 访问范围 |
| --- | --- |
| `http://127.0.0.1:8765` | 本机业务调用省略 `Authorization`，私有管理操作使用 `private/admin.token` |
| `https://<内网 IP>:8765` | 限配置网段和 `client/mcp.token`，只开放 `/mcp` 和 `/agent/v1/tools/resolve` |

启动时若内网地址尚未就绪，本机仍可访问，网关每 10 秒重试绑定指定地址。更新后重启一次即可，期间两个入口会同时短暂中断。启用 `KeepAlive` 的 LaunchAgent 可用下面的命令重启。等本机就绪后，检查两个监听的 PID 是否相同。日志位于 `~/.local/share/kora-mcp/logs/gateway.log`。

```bash
launchctl kill SIGTERM "gui/$(id -u)/local.kora-mcp.gateway"
curl --retry 15 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:8765/readyz
lsof -nP -iTCP:8765 -sTCP:LISTEN
```

网关根据实际监听地址、协议和对端地址识别入口。改变 Host 或转发头不能把内网请求变成本机请求。向本机业务入口发送内网令牌会得到 401。内网入口不会提供探针或管理页面。

在受信客户端使用已分发的证书和客户端令牌验证内网入口。按实际值修改证书目录和与证书匹配的内网 IP。命令通过标准输入传递认证头，预期返回带有 `id=1` 和空对象 `result` 的 JSON-RPC 响应。

```bash
dir="$HOME/.local/share/kora-mcp/client"
base=https://192.168.1.20:8765
printf 'Authorization: Bearer %s\n' "$(cat "$dir/mcp.token")" |
  curl -fsS --cacert "$dir/gateway.pem" -H @- \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    --data '{"jsonrpc":"2.0","method":"ping","id":1}' "$base/mcp"
```

此检查无需事先登记计算器。部署脚本、配置或插件更新时核对实际部署副本的路径，仓库中的修改不会自动同步给 LaunchAgent。

### 3.4 核对管理功能与持久化

在网关宿主机打开 [管理页](http://127.0.0.1:8765/admin/)，使用 `MCP_ADMIN_TOKEN`。只在专用测试实例做一次开关验证。停用 `calculator`，重新批量检查，应仅该项返回 `TOOL_UNAVAILABLE`。执行 `docker compose --env-file .env -f deploy/compose.yaml restart gateway` 或重启 Python 服务，就绪后确认该项依然停用。重新启用它并复跑真实调用。

## 4. Kora 在另一台机器或容器中

| Kora 所在位置 | `GATEWAY_URL` 示例 | 部署要求 |
| --- | --- | --- |
| 网关宿主机 | `http://127.0.0.1:8765` | 使用映射到宿主机的端口 |
| 同一受控 Compose 网络 | `http://gateway:8765` | 容器加入同一网络并可解析 `gateway`。使用容器端口，默认已允许该 Host |
| 其他内网机器 | `https://mcp.internal.example` | 使用实际内网域名，由网关宿主机上的反向代理提供 HTTPS，转发到本机端口 |

跨机器部署时，让内网代理只对允许的客户端转发 `/mcp` 和 `/agent/v1/tools/resolve`，管理入口保留给运维网络。代理保留原始 `Host`、`Authorization`、`Accept`、`Content-Type`、`MCP-Protocol-Version` 和 `X-MCP-Tool-Names`，不要为 `/mcp` 添加 `Origin`。探针可直接在网关侧访问。

在 `.env` 给 `MCP_ALLOWED_HOSTS` 追加实际 Host，例如 `MCP_ALLOWED_HOSTS=gateway:8765,mcp.internal.example`。非默认端口需包含端口号。更新后执行 `docker compose --env-file .env -f deploy/compose.yaml up -d gateway` 并从 Kora 侧重跑第 3.3 节。允许 Host 只影响请求头校验，宿主机的端口绑定保持不变。Python 直接监听非回环地址时必须设置 `MCP_TOKEN`。

### 4.1 使用网关自带的内网 HTTPS 监听

当网关和调用服务位于两台主机时，Python 服务可在同一个进程下监听两个地址，复用数据库连接池和发现任务。示例中网关位于 `10.0.0.10`，只接收来自 `10.0.0.20` 的内网业务请求。本机探针和控制台仍使用 `http://127.0.0.1:8765`。两个入口均保留原有令牌校验。

```sh
export MCP_HOST=127.0.0.1 MCP_PORT=8765
export MCP_LAN_IP=10.0.0.10 MCP_LAN_PEER=10.0.0.20
export MCP_LAN_CERT_FILE=/etc/kora-mcp/lan.pem MCP_LAN_KEY_FILE=/etc/kora-mcp/lan.key
# 同时通过部署环境提供独立的 MCP_TOKEN 和 MCP_ADMIN_TOKEN。
kora-mcp serve
```

证书的 IP SAN 须包含内网地址。客户端信任相应的 CA 或指定证书，连接基址为 `https://10.0.0.10:8765`。仅向客户端分发公共证书。私钥留在网关，限制服务账号读取。到期前同步更新客户端信任，重启并验证。网络层也应限制允许的入站来源，尤其要检查云主机的公网地址映射。应用按实际对端 IP 校验，不接受转发头更改来源。

通过内网 IP 作为 Host 访问时，客户端可调用 `/mcp`、批查和已发布目录，包括基于条件的启停。内网探针和私有管理接口不可用。如同一对端还需代理管理页，额外配置 `MCP_LAN_ADMIN_HOST=console.example.com`。代理应验证上游 TLS 证书，固定外部管理 Host，保留匹配的 HTTPS Origin，只发布管理路由。私有接口继续校验管理员令牌，OAuth 回调仍须与 `MCP_UPSTREAM_OAUTH_REDIRECT_URI` 完全一致。

## 5. 发布业务工具

### 5.1 登记、启停和配置变更

本地工具通过发现命令或部署配置登记，执行函数随代码固定。在「工具」中点开名称可查看输入与返回字段的描述，维护分组、描述、超时和启停状态。

升级已有内置工具时，发现命令会列出声明差异。只更新需要的字段描述和返回声明，保留现场的分组、开关、超时及自定义校验。先预览再确认，避免直接覆盖整个示例配置。

接入远程 MCP 时，直接使用「MCP 服务器」完成连接和发布。接入普通 HTTP 或业务数据库时，先到「来源 → 新增来源」填写已部署的变量名，再到「工具 → 新增工具」选择接入类型、来源和执行目标。输入参数、返回字段和 HTTP 映射支持逐行配置。复杂声明可切换到「高级 JSON」。保存前核对启停状态及影响范围。

| 变更 | 生效方式 |
| --- | --- |
| 修改 `MCP_CONFIG_FILE` 指向的 YAML | 启动时只补缺项。不会覆盖同名工具，不会删除未列出的工具。容器须能读取该路径 |
| 修改工具、来源或分组 | 在管理页保存后，下次预检、发现和调用读取当前定义。工具和所属分组必须同时启用 |
| 批量修改已有声明 | 在管理页导入 YAML，先预览再确认更新。CLI 的 `--update` 需要预览令牌，见 [导入与更新](TOOLS.md#维护已登记的工具) |
| 修改 `.env` 中的上游地址、令牌或允许范围 | 用 `docker compose --env-file .env -f deploy/compose.yaml up -d gateway` 更新容器，或重新注入环境并重启 Python。单纯 `restart` 不会重新注入环境 |
| 增加本地 Python 插件 | 在所有实例和 CLI 中安装同一可信包，配置 `MCP_TOOL_MODULES`，重建镜像或重启，运行 `kora-mcp discover --dry-run`，核对后去掉 `--dry-run` 登记。新增项默认停用 |

工具按公开名维护唯一的当前定义，不能指定版本调用。每次启用前先核对参数、超时、返回类型和副作用。本地工具返回包含完整 JSON 的 `str`，金额在 JSON 内也使用十进制字符串。远程服务应在输出 Schema 中将金额声明为 `string` 并按声明返回。

### 5.2 接入 HTTP API 与远程 MCP

远程 MCP 服务须使用 HTTPS 和独立凭据。按[网关接入指南](UPSTREAM.md)配置出站目标及库外密钥，再从管理页「MCP 服务器」、CLI 或私有 API 登记。浏览器 OAuth 使用[管理端同源 HTTPS 回调](UPSTREAM.md#公网授权)。反向代理只在管理域提供该路径，关闭查询串、请求体和认证头采集。以下普通 HTTP API 示例匹配 [remote.yaml](../../examples/remote.yaml)，仅适用于**无需凭据**的受控测试服务。在 `.env` 中填写从网关容器可访问的实际地址。`127.0.0.1` 在容器中指向该容器自身。

```dotenv
ORDERS_URL=http://orders.internal:8080
MCP_SOURCE_BINDINGS='{"orders_api":{"kind":"http","endpoint_ref":"env:ORDERS_URL"}}'
```

执行 `docker compose --env-file .env -f deploy/compose.yaml up -d gateway`，等待网关就绪后预览导入。

```bash
docker compose --env-file .env -f deploy/compose.yaml exec -T gateway kora-mcp import examples/remote.yaml --dry-run
```

首次预览应新增 1 个分组、1 个来源和 1 个工具。核对无误后执行写入。

```bash
docker compose --env-file .env -f deploy/compose.yaml exec -T gateway kora-mcp import examples/remote.yaml
```

在管理页选择「来源」，可从 HTTP 来源导入 OpenAPI 操作。示例工具 `query_order` 默认停用，核对配置后再启用。用测试订单 `{"order_id":"A100"}` 验证返回值。

带凭据的来源必须使用 HTTPS，将 `secret_ref` 同时写入部署绑定和来源声明，令牌值仅注入环境。自定义变量也要加入 Compose 的 `gateway.environment`。本机示例上游和带令牌的配置见 [接入 HTTP API](TOOLS.md#接入-http-api)。

### 5.3 按需启用其他工具

| 工具 | 部署前准备 | 验收重点 |
| --- | --- | --- |
| PostgreSQL 只读查询 | 独立业务库只读账户，配置 `INVENTORY_DSN`、`MCP_DATABASE_BINDINGS` 和[查询范围](DATABASE.md)。不要复用注册库凭据 | 核对获准的表、列和过滤字段。以已知记录核验结果，`numeric` 传入和返回字符串 |
| [远程网页搜索](UPSTREAM.md#远程网页搜索) | 只放行选定的 MCP 主机，配置上游凭据 | 测试连接、发现并核对只读工具。实际搜索会向上游发送关键词，可能消耗额度 |
| `web_fetch` | 设置精确域名列表 `MCP_WEB_ALLOWED_HOSTS`，仅 HTTPS 443 | 用允许域名的已知网页核对正文和续读 |
| `parse_document` | Linux 或 macOS 上准备专用只读目录。Python 设置绝对路径 `MCP_DOCUMENT_ROOT`。Compose 设置宿主机 `MCP_DOCUMENT_DIR`，容器 UID 10001 需要读取权限 | 只放允许所有调用者共享的文件，按相对路径测试 |

Compose 读取文档时使用[只读挂载配置](../../deploy/compose.documents.yaml)。后续启动、重建和更新均保留同一组 `-f` 参数。

```bash
docker compose --env-file .env -f deploy/compose.yaml -f deploy/compose.documents.yaml up -d --build
```

网页和文档需要跨重启或跨副本续读时，统一配置独立、稳定的 `MCP_CONTENT_CURSOR_KEY`。**每个上游都要单独执行一次无副作用的真实调用**。即使上游已经停机，批量校验仍可能返回有效。

## 6. 备份、升级与回退

### 6.1 升级前备份

先暂停管理写入，保留当前应用构建产物、插件、配置和密钥。注册库保存工具当前定义，YAML 无法还原管理页上的所有变更。以下命令对默认 Compose 注册库做逻辑备份，备份文件保存在宿主机项目目录之外。

```bash
umask 077
mkdir -p "$HOME/kora-mcp-backups"
dump="$HOME/kora-mcp-backups/registry-$(date +%Y%m%d-%H%M%S).dump"
docker compose --env-file .env -f deploy/compose.yaml exec -T registry pg_dump -U gateway -d registry -Fc > "$dump" &&
  docker compose --env-file .env -f deploy/compose.yaml exec -T registry pg_restore --list < "$dump" > /dev/null &&
  printf '已生成并读到备份目录 %s\n' "$dump"
```

只有命令成功后才使用该文件。归档目录可读并不能证明可恢复。备份另存到受控位置，定期做恢复演练。业务数据库、上游服务、文档目录和密钥由各自的维护方另行备份。

### 6.2 升级和停服

1. 记录当前可用工具和测试结果。单实例安排维护窗口。涉及迁移时先摘流并停止旧网关。使用同一 Compose 项目名和原 `.env`，替换应用文件后执行 `docker compose --env-file .env -f deploy/compose.yaml up -d --build`，检查 `migrate` 成功退出。Python 部署重新安装依赖，由迁移账户执行 `init-db --provision-runtime` 更新表结构和运行权限后再启动。手工授权的环境使用 `init-db` 并同步更新授权。
2. 重跑第 3 节和所有关键上游的只读样例，确认结果正确再接入流量。默认 Compose 未设置自动重启策略，宿主机重启后检查服务状态，必要时执行 `docker compose --env-file .env -f deploy/compose.yaml up -d`。
3. 日常停服用 `docker compose --env-file .env -f deploy/compose.yaml stop gateway`。默认 `MCP_DRAIN_MS=1000`，摘流期间 `/readyz` 和新业务请求返回 503，`/healthz` 仍为 200。按负载均衡生效时间调整，默认 Compose 停服宽限为 380 秒。**不要用 `docker compose --env-file .env -f deploy/compose.yaml down -v` 做重启或回退，该选项会删除注册库卷。**

### 6.3 恢复演练和回退

应用升级失败时先隔离流量。若注册库结构和记录仍与旧程序兼容，恢复上一份应用、配置和插件并复验。若需要恢复数据，使用备份时的程序和配置，在**新的空实例**恢复。先保留故障现场，确认备份时间点之后的管理变更如何处理。

以下示例用独立 Compose 项目和备用宿主机端口演练。`dump` 为第 6.1 节的文件路径，`restore_project` 必须是未使用过的项目名。先确认新 `registry` 为 `healthy`，再继续。

```bash
restore_project="kora-restore-$(date +%Y%m%d%H%M%S)"
docker compose --env-file .env -f deploy/compose.yaml -p "$restore_project" up -d registry
docker compose --env-file .env -f deploy/compose.yaml -p "$restore_project" ps
```

```bash
docker compose --env-file .env -f deploy/compose.yaml -p "$restore_project" exec -T registry \
  pg_restore --exit-on-error --single-transaction --no-owner --no-privileges \
    -U gateway -d registry < "$dump" &&
  MCP_PUBLISHED_PORT=18765 MCP_CONFIG_FILE='' MCP_UPSTREAM_WORKERS=0 MCP_UPSTREAM_TARGETS='[]' \
    docker compose --env-file .env -f deploy/compose.yaml -p "$restore_project" up -d --build
```

本例关闭启动补缺、后台发现任务和远程 MCP 出站，避免演练副本使用恢复的凭据访问真实上游。`migrate` 会重新配置运行权限。先核对来源、分组、工具 UUID 和开关，再验证本地只读调用。仅在隔离环境中使用测试凭据另外验证上游调用。宿主机使用 `http://127.0.0.1:18765`，容器命令带上相同的 `-p` 参数。正式切换前替换演练配置，确认密钥、目标策略、任务执行器和服务状态符合部署要求。仅做演练时，执行 `docker compose --env-file .env -f deploy/compose.yaml -p "$restore_project" stop` 停止演练环境。

## 7. 常见故障与交付检查

先记录响应头 `X-Request-ID`、时间和工具名。Compose 查看下列日志，Python 部署查看运行进程的标准错误流。不要把令牌、连接密码、完整环境变量或业务正文粘贴到工单。

```bash
docker compose --env-file .env -f deploy/compose.yaml ps -a
docker compose --env-file .env -f deploy/compose.yaml logs --tail=100 migrate gateway
docker compose --env-file .env -f deploy/compose.yaml logs --tail=50 registry
```

查看[工具失败记录](ADMIN.md#27-查看工具失败记录)可以直接区分握手失败、上游拒绝、工具执行错误和网关超时。macOS 单进程部署可按以下方式查看近期失败，或将第二条命令中的占位符替换为实际请求 ID。

```bash
grep -E 'method=tools/(call|test) ' ~/.local/share/kora-mcp/logs/gateway.log | grep -v 'outcome=success ' | tail -30
grep -F 'request_id=替换为实际请求ID ' ~/.local/share/kora-mcp/logs/gateway.log
```

例如日志中同时出现 `failure=UPSTREAM_ERROR status=200` 和 `stage=call cause=RATE_LIMITED upstream_http=429`，表示网关成功返回了 MCP 响应，上游在调用阶段返回限流。日志按 UTC 记录完成时间，保留阶段、诊断码及可用的状态码，不写入错误原文、请求参数或凭据。升级前缺失的诊断字段无法追溯。

| 现象 | 排查顺序 |
| --- | --- |
| `migrate` 非零退出 | 检查数据库是否就绪、原所有者密码和建表授权。单改 `.env` 中的 `POSTGRES_PASSWORD` 不会重置已有卷里的账户密码 |
| `ROLE_CONFLICT` 或 `SCHEMA_CONFLICT` | 检查集群中同名运行角色、表结构、约束和触发器。对照 [DDL](DATABASE.md) 修正，保留原库 |
| `401` 或私有路径 `404` | 核对当前入口和认证方式。无效或重复的凭据返回 401，业务身份访问私有接口返回 404 |
| `421 INVALID_HOST`、`403 INVALID_ORIGIN` | 核对实际域名和端口、代理保留的 Host、来源和协议。优先用服务端 MCP 客户端验证 |
| `tools/list` 为空 | 指定 `X-MCP-Tool-Names`，核对名称、分组、启停状态与只读属性 |
| `TOOL_UNAVAILABLE` | 调用时核对当前公开名、只读属性、工具与分组开关、路由配置和请求范围 |
| 预检成功但调用失败 | 在网关运行环境核对上游连通性、凭据、超时、返回大小和输出 Schema。按请求标识查看失败类别 |
| 更新时出现 412 或 428 | 重新读取当前配置和影响范围，重新预览并确认，避免覆盖他人修改 |

**交付前逐项确认**

- [ ] 仅目标网络能访问网关，业务客户端拿不到管理令牌、数据库密码和上游凭据。
- [ ] 两个探针通过，MCP 握手、批量校验、按名发现和客户端真实调用均符合预期。
- [ ] 每个启用的上游均有只读样例，结果字段和精确小数字符串已核对。
- [ ] 工具启停能持久化，日志可按请求标识定位失败，备份能在独立空库恢复。

更多配置见[部署配置参考](CONFIGURATION.md)，接口字段见 [Agent 批量校验](../api/resolve.openapi.yaml)、[MCP 协议](MCP.md) 和[管理接口](ADMIN.md)。
