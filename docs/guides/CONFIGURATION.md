# 部署配置参考

[部署步骤](DEPLOY.md) · [接入远程 MCP](UPSTREAM.md) · [排查失败](TROUBLESHOOTING.md)

## 先确定改哪里

| 变更 | 修改位置 | 何时生效 |
| --- | --- | --- |
| 修改公开说明、启停工具或分组、覆盖工具超时 | 管理页或管理 API，写入注册库 | 保存后供新请求读取。已加载清单的客户端可能还要重新发现 |
| 更换远程服务凭据、调整服务器超时 | 「MCP 服务器」。更换连接前先停用，准备完整凭据 | 测试、启用并完成发现后复核关联工具 |
| 放行新的出站目标、加载本地插件、调整监听或密钥 | 网关进程环境。Compose 由 [compose.yaml](../../deploy/compose.yaml) 传入 | 更新所有相关进程。Compose 重新执行 `up -d`，单独 `restart` 不会重读环境 |
| 首次加载一批工具 | `MCP_CONFIG_FILE` 指向的 YAML | 启动时补齐缺失项。已有定义的变更见[维护已登记的工具](TOOLS.md#维护已登记的工具) |
| 只更换管理 CLI 的入口或凭据文件 | 发起命令的终端 | 下一次命令 |

**同名配置的读取位置取决于启动方式。** Compose 读取命令行指定的 `.env`，只有映射到容器的变量才会生效。直接运行 `kora-mcp serve` 时由进程环境提供配置。采用仓库的 [Mac 启动器](../../deploy/macos/serve.py) 时，以该脚本读取的部署目录为准，修改项目根目录的 `.env` 不会改变运行中的实例。

## 启用远程 MCP

管理页负责维护连接。部署时先设置库外密钥、出站策略和后台任务执行器。仅运行本地示例可以跳过本节。

### 新建 Compose 实例

以下命令只适用于按[快速开始](../../README.md#快速开始)生成了四项基础配置、从未配置过上游密钥的新实例。**已有服务器、准备恢复备份或已有密钥时请直接沿用原密钥。** 示例仅允许指定域名的公网 HTTPS 443 端口，将 `host` 换成实际域名。接入富途时可将 `targets` 赋值为 `json.loads(Path("examples/upstream-targets.json").read_text())`，同时覆盖服务与授权地址。

```bash
python3 - <<'PY'
import base64, json, secrets
from pathlib import Path

targets = [{"host": "search.example.org", "port": 443, "cidrs": ["0.0.0.0/0", "::/0"]}]
with Path(".env").open("r+", encoding="utf-8") as env:
    current = env.read()
    if "MCP_UPSTREAM_" in current:
        raise SystemExit("已存在上游配置，请检查原配置，未写入任何内容")
    keys = {"k1": base64.b64encode(secrets.token_bytes(32)).decode("ascii")}
    print("\nMCP_UPSTREAM_KEY_ID=k1", file=env)
    print("MCP_UPSTREAM_KEYS='" + json.dumps(keys) + "'", file=env)
    print("MCP_UPSTREAM_TARGETS='" + json.dumps(targets) + "'", file=env)
PY
docker compose --env-file .env -f deploy/compose.yaml config --quiet
docker compose --env-file .env -f deploy/compose.yaml up -d
```

确认服务就绪后，在[管理页](http://127.0.0.1:8765/admin/#servers)创建连接，等待测试和首次发现完成。若任务一直排队，检查 `MCP_UPSTREAM_WORKERS`。若返回 `TARGET_DENIED`，核对 DNS 解析、协议、端口和授权服务的地址。不要将包含密钥的完整 Compose 配置贴到工单。

### 已有实例

- `MCP_UPSTREAM_KEY_ID` 选定写入密钥。`MCP_UPSTREAM_KEYS` 是 ID 到 32 字节随机密钥的标准 Base64 编码映射。所有实例共用同一份映射，数据库与密钥分开备份。仅恢复数据库无法解密上游凭据。轮换时先分发新旧密钥，完成[重加密和核验](../1.5.0/OPERATIONS.md#5-故障和轮换)后再移除旧值。
- `MCP_UPSTREAM_TARGETS` 留空时禁止远程 MCP 出站。`{"public_https":true}` 允许任意公网 HTTPS 主机及端口。内网目标需要额外的主机、端口和网段规则。仅允许指定目标时，保留原有服务和 OAuth 相关域名。[策略示例](UPSTREAM.md#公网-https-和内网上游)
- 使用 Mac 启动器时，对应文件为部署目录下的 `private/upstream.keys.json` 和 `private/upstream.targets.json`。文件内容是 JSON，去掉 Compose 赋值语法和外层单引号。脚本当前使用 `k1` 作为写入密钥 ID。

### 入口、后台任务与管理 CLI

| 变量 | 默认值或要求 |
| --- | --- |
| `POSTGRES_PASSWORD`、`MCP_RUNTIME_PASSWORD` | Compose 中分别用于初始化数据库所有者和运行账户。已有卷修改密码时需同步处理数据库中的角色 |
| `MCP_PUBLISHED_PORT` | Compose 宿主机端口，默认 `8765`。容器内仍为 `8765` |
| `MCP_UPSTREAM_WORKERS` | 每个进程默认 4，范围 0–32。0 关闭该进程的执行器和调度器，至少保留一个可执行任务的实例 |
| `MCP_UPSTREAM_CA` | 可选的额外信任 CA，指定进程可读的 PEM 文件路径。容器需另行只读挂载 |
| `MCP_UPSTREAM_OAUTH_REDIRECT_URI` | 管理页的完整、同源 HTTPS 回调。支持部署前缀及仅转发管理页的代理，见[公网授权](UPSTREAM.md#公网授权)。本机回环授权无需填写 |
| `MCP_ADMIN_URL` | 管理 CLI 的 API 根地址，默认 `http://127.0.0.1:8765/admin/v1`。远程连接使用 HTTPS |
| `MCP_ADMIN_TOKEN_FILE` | CLI 读取管理令牌的文件路径，优先于终端的 `MCP_ADMIN_TOKEN`。服务端仍由 `MCP_ADMIN_TOKEN` 配置 |

## 参数速查

出站配置按执行方式分开。远程 MCP 使用 `MCP_UPSTREAM_TARGETS`，普通 HTTP API 使用 `MCP_SOURCE_BINDINGS`，本地网页读取使用 `MCP_WEB_ALLOWED_HOSTS`，只读业务库使用 `MCP_DATABASE_BINDINGS`。放行其中一种不会同时放行其余三种。

| 参数 | 用途 |
| --- | --- |
| `MCP_HOST`、`MCP_PORT` | 默认 `127.0.0.1`、`8765`。非回环监听必须配置 `MCP_TOKEN` |
| `MCP_ALLOWED_HOSTS` | 附加允许的 Host，逗号分隔，例如 `gateway:8765`。反向代理应保留原始 Host 和正确的协议 |
| `MCP_LAN_IP`、`MCP_LAN_PEER` | 可选内网直连。填写本机私有 IPv4 和唯一允许的对端私有 IPv4。启用时要求 `MCP_HOST=127.0.0.1` 并配置独立的客户端和管理员令牌 |
| `MCP_LAN_CERT_FILE`、`MCP_LAN_KEY_FILE` | 内网 HTTPS 服务证书链及私钥的 PEM 路径。两端共用 `MCP_PORT`，本机入口仍为 HTTP |
| `MCP_LAN_ADMIN_HOST` | 可选。受信对端兼做管理页代理时填写外部管理域名，含非默认端口，不带协议和路径。省略时内网禁用管理页和私有管理接口 |
| `MCP_DATABASE_URL` | PostgreSQL 注册库连接串，初始化脚本见 [001_gateway.sql](../../src/kora_mcp_store/migrations/001_gateway.sql) |
| `MCP_CONFIG_FILE` | 可选的启动 YAML 文件，按当前工作目录解析。Compose 默认加载本地示例，设为空字符串可关闭 |
| `MCP_TOKEN` | 客户端共享的入口令牌。健康探针无需令牌 |
| `MCP_ADMIN_TOKEN` | 网关管理员专用，须与普通令牌不同。未设置时关闭私有管理接口 |
| `MCP_UPSTREAM_KEYS`、`MCP_UPSTREAM_KEY_ID`、`MCP_UPSTREAM_TARGETS` | 上游凭据加密及出站策略。`MCP_UPSTREAM_TARGETS` 可设为 `{"public_https":true}` 允许所有公网 HTTPS 上游，内网单独配置，详见[配置步骤](UPSTREAM.md) |
| `MCP_RUNTIME_PASSWORD` | 一次性配置运行账户时使用，须与数据库所有者密码不同。Compose 会将它作为网关的 `PGPASSWORD` |
| `MCP_TOOL_MODULES` | 可信工具模块名，以逗号分隔。默认仅内置函数 |
| `MCP_SOURCE_BINDINGS` | 按来源键绑定协议、端点及可选凭据引用的 JSON 对象 |
| `MCP_DATABASE_BINDINGS` | 以数据库来源名为键的只读查询范围、连接引用、行数和超时，见[接入只读 PostgreSQL](TOOLS.md#接入只读-postgresql) |
| `INVENTORY_DSN` | 仅供示例的业务库连接字符串。实际值只注入运行环境，禁止放入工具配置 |
| `MCP_SOURCE_REFS` | 仅兼容无凭据的端点环境变量名，逗号分隔。默认不开放 |
| `MCP_WEB_ALLOWED_HOSTS` | 网页读取允许的精确域名，逗号分隔。不加协议、端口、通配符或路径。国际化域名使用 ASCII 编码 |
| `MCP_DOCUMENT_ROOT`、`MCP_DOCUMENT_DIR` | 前者为服务器进程可读的专用根目录，后者只用于 Compose 只读挂载的宿主机路径 |
| `MCP_CONTENT_CURSOR_KEY` | 网页和文档续读游标签名密钥。未设置时随机生成，仅在当前进程有效 |
| `MCP_MAX_OUTBOUND_BYTES` | HTTP 映射和网页读取每跳的 URL（含查询串）、映射的业务请求头与 JSON 正文累计上限，默认 1048576 字节 |
| `MCP_DEFAULT_TIMEOUT_MS` | 普通工具登记时的缺省值，默认 10000 毫秒，范围 1–300000。已有工具沿用数据库中的值。托管 MCP 工具的继承规则见下文 |
| `MCP_DRAIN_MS` | 内建服务收到停服信号后的摘流等待时间，默认 1000 毫秒，范围 0–60000。设为 0 时跳过等待 |
| `MCP_STOP_GRACE_PERIOD` | Compose 停服宽限上限，默认 380s，给摘流、在途调用和清理留出时间。请求处理结束后即可退出 |
| `MCP_MAX_RESPONSE_BYTES` | 管理列表、批量校验、完整 MCP 成功响应、发现预览和上游响应的大小上限，默认 1048576 字节。请求和 YAML 各限 1 MiB，单项工具声明限 64 KiB |

## 就绪、超时与停服

远程 MCP 工具默认继承服务器超时。单独为工具设置时，以工具值为准。例如服务器设置 30 秒、工具单独设置 60 秒，网关采用 60 秒。调整服务器超时只影响继承它的工具。客户端、反向代理也有各自的等待上限。

`/healthz` 检查进程，`/readyz` 检查注册库是否可读。上游单点故障不会让整个网关退出服务。网关以 `X-Request-ID` 关联请求日志，记录方法、工具名、状态、失败类别和耗时。默认不打印业务参数和响应正文。挂载到其他 ASGI 服务时，还需检查宿主访问日志和反向代理日志的脱敏策略。

批量预检和发现并发检查各本地处理器的部署条件，每项最多等待 1 秒。真实调用从查库结束起计时，部署检查占用该工具的 `timeout_ms`。登记日志按[管理接口第 2.5 节](ADMIN.md#25-登记结果日志)记录新增、更新、跳过和失败数量。CLI 将统计写入标准错误流，标准输出保留原有 JSON。

**停服顺序**　使用 `kora-mcp serve` 启动时，收到 SIGTERM 或首次 SIGINT 后立即让 `/readyz` 和新业务请求返回 503，`/healthz` 在摘流等待期间仍返回 200。等待结束后关闭监听，等在途调用结束再关闭数据库连接池。按实际探针间隔与负载均衡生效时间配置等待窗口。自定义 ASGI 宿主需在关闭监听前设置 `app.state.draining = True` 并自行安排等待。
