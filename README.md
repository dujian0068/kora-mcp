# kora-mcp

kora-mcp 是一个独立部署的 MCP 工具网关。应用只连接一个 `/mcp` 地址，就能调用本地 Python 函数、HTTP API、只读 PostgreSQL 查询和多台远程 MCP 服务器上的工具。网关负责保存上游凭据、发现工具、发布公开定义，并在每次调用时检查当前路由。

例如，团队可以把一台需要双层认证的搜索服务接入网关，只发布其中的网页搜索工具。Agent 使用公开工具名和搜索词，Cloudflare 凭据和搜索服务令牌都留在网关。更换凭据时，管理员只需更新该服务器的连接。

**适用范围**　当前版本面向本机和受控内网，只执行明确声明为只读的工具。客户端共享实例级访问权限，尚无按团队或用户隔离的工具授权。网关可独立于 Kora 运行，注册库使用 PostgreSQL。

| 要做的事 | 从这里开始 |
| --- | --- |
| 估值、行情分析、组合压力测试和绩效计算 | [四个本地计算工具](docs/guides/FINANCE.md) · [六份请求样例](examples/finance/) |
| 在已有网关接入远程服务 | [管理页接入](docs/guides/UPSTREAM.md#2-在管理页接入) · [带 Cloudflare Access 的 WebSearch](docs/guides/UPSTREAM.md#附加请求头) |
| 第一次部署 | [下方快速开始](#快速开始) · [使用现有 PostgreSQL](docs/guides/DEPLOY.md#2-用-python-连接已有-postgresql) · [Mac 单进程部署](docs/guides/DEPLOY.md#mac-单进程部署) |
| 给应用或 Agent 接入工具 | [客户端指南](docs/guides/CLIENT.md) · [MCP 报文与错误码](docs/guides/MCP.md) |
| 新增自己的工具 | [本地插件、HTTP、OpenAPI 与数据库查询](docs/guides/TOOLS.md) |
| 排查工具不可见、调用失败或超时 | [排障步骤](docs/guides/TROUBLESHOOTING.md) · [配置参考](docs/guides/CONFIGURATION.md) |
| 修改代码、运行测试或了解设计 | [开发指南](docs/guides/DEVELOPMENT.md) · [文档索引](docs/README.md) |

## 工具从哪里来

```mermaid
flowchart LR
    Operator["网关管理员"] --> Console["管理页或 CLI"]
    Console -->|登记、发现、发布| Registry[("PostgreSQL 注册库")]
    Client["应用或 Agent"] -->|按公开名调用| Gateway["kora-mcp /mcp"]
    Gateway -->|读取当前定义和开关| Registry
    Gateway --> Local["本地处理器"]
    Gateway --> HTTP["HTTP API"]
    Gateway --> Business[("只读业务库")]
    Gateway -->|使用该服务器的凭据| Upstream["远程 MCP 服务"]
```

注册库保存当前定义和开关。网关按需查库，调用时无需遍历上游。**发现、发布、启用是三个独立动作。** 管理员可以先检查上游清单，再决定哪些工具对客户端可见。工具与分组都开启、路由有效且工具为只读时，客户端才能调用。

## 快速开始

以下步骤用于新建本地实例，默认导入一组示例工具。已有实例请直接看[升级与回退](docs/guides/DEPLOY.md#6-备份升级与回退)，保留原有数据库卷、密码和上游加密密钥。在项目根目录执行命令，需要 Docker Compose v2 和 Python 3。

### 1. 启动本机网关

先生成四个独立的随机值。脚本遇到已有 `.env` 会停止，不覆盖原文件。配置文件只供部署方使用。

```bash
python3 - <<'PY'
import os, secrets
with open(".env", "x", opener=lambda p, f: os.open(p, f, 0o600)) as out:
    for name in ("POSTGRES_PASSWORD", "MCP_RUNTIME_PASSWORD", "MCP_TOKEN", "MCP_ADMIN_TOKEN"):
        print(f"{name}={secrets.token_hex(32)}", file=out)
PY
```

```bash
docker compose --env-file .env -f deploy/compose.yaml config --quiet
docker compose --env-file .env -f deploy/compose.yaml up -d --build
docker compose --env-file .env -f deploy/compose.yaml ps -a
```

等待 `registry` 和 `gateway` 显示 `healthy`。`migrate` 负责建表和授权，执行完成后显示 `Exited (0)`。默认只映射宿主机的 `127.0.0.1:8765`，数据库不发布端口。

### 2. 验证一次完整调用

默认的 [local.yaml](examples/local.yaml) 在空库登记九个工具，启用计算器、三个时间工具和四个金融计算工具。文档解析默认停用。以下示例使用网关镜像内已安装的 MCP SDK 和客户端令牌，依次验证初始化、按名发现、执行和结果解析，无需安装 Kora 或配置模型。

```bash
docker compose --env-file .env -f deploy/compose.yaml exec -T gateway python - <<'PY'
import asyncio, json, os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def main():
    headers = {"X-MCP-Tool-Names": "calculator"}
    if token := os.getenv("MCP_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    url = "http://127.0.0.1:8765/mcp"
    async with asyncio.timeout(15), httpx.AsyncClient(headers=headers, trust_env=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = [tool.name for tool in (await session.list_tools()).tools]
                if names != ["calculator"]:
                    raise RuntimeError(f"请核对计算器和 math 分组的开关，当前清单为 {names}")
                reply = await session.call_tool("calculator", {"expression": "(2+3)*4", "precision": 2})
                if reply.isError:
                    raise RuntimeError(reply.content[0].text)
                result = json.loads(reply.content[0].text)
                assert result == {"value": "20.00", "precision": 2}, result
                print("calculator =", result["value"])

asyncio.run(main())
PY
```

预期输出为 `calculator = 20.00`。金额等需要精确保留小数位的值用十进制字符串传输。若使用 Python 部署，可将上述第一行换成 `.venv/bin/python - <<'PY'`，在客户端终端按部署需要提供 `MCP_TOKEN`。

### 3. 接入自己的 MCP 服务器

1. 新建的 Compose 环境先按[上游配置步骤](docs/guides/CONFIGURATION.md#启用远程-mcp)设置加密密钥和出站目标。在宿主机打开 [MCP 服务器管理页](http://127.0.0.1:8765/admin/#servers)，使用 `MCP_ADMIN_TOKEN` 登录。
2. 选择「富途」进行浏览器授权，或选「自定义 MCP」填写 HTTPS 地址和主认证。需要第二层认证时选择「附加请求头」，逐行添加 Key 和 Value。
3. 点击「连接并发现工具」。测试通过后，在「发现的工具」里选中需要的工具，核对公开名、说明、参数与读写属性，选择分组并发布。
4. 启用工具和分组。到「工具」页点击「测试」，填写参数后点击「运行测试」。这一步会发送真实请求，可能消耗上游额度。

## 客户端必须知道的四条规则

| 行为 | 约定 |
| --- | --- |
| 发现 | `tools/list` 只返回 `X-MCP-Tool-Names` 指定的可用只读工具。**省略该请求头会得到空列表** |
| 调用 | `tools/call` 使用 `params.name` 和可选的 `params.arguments`。无需提供工具 UUID。若发送名称清单，调用也受清单限制 |
| 绑定 | 需要持久绑定时保存 UUID，初始化时用 `POST /agent/v1/tools/resolve` 每批检查 1–50 项。只挂载 `valid=true` 且 `sideEffects=false` 的项。删除后同名重建会得到新 UUID |
| 判断成功 | 依次检查 HTTP 状态、JSON-RPC 顶层 `error`、`result.isError`，最后解析 `result.content[0].text` 中的 JSON。HTTP 200 也可能表示工具执行失败 |

**访问边界**　客户端令牌、管理令牌、上游凭据分别使用。名称清单由请求方提供，只用于选择工具。公开目录的启停接口会改变全局状态，若应用只需要执行和批查，建议只向它开放 `/mcp` 和 `/agent/v1/tools/resolve`。详见[入口与权限](docs/guides/CLIENT.md#一访问凭据)。

## 项目资料

[架构与时序](docs/DESIGN.md) · [数据库与迁移](docs/guides/DATABASE.md) · [管理接口](docs/guides/ADMIN.md) · [项目需求及交付边界](docs/PRD.md) · [开发与回归测试](docs/guides/DEVELOPMENT.md)
