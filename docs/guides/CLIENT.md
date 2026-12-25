# 网关客户端接入指南

**最短接入路径**　已知公开名时，用 SDK 初始化后直接调用。要让 Agent 自动发现工具，再设置名称清单。应用需要长期保存用户选择时，才需要保存 UUID 并在装配时复核。可以从[可运行的 Python 示例](../../README.md#2-验证一次完整调用)开始。

## 一、访问凭据

所有客户端遵循同一套工具规则。工具用网关分配的 UUID 绑定，管理员只能维护当前定义。工具与分组都启用、路由可用且明确只读时，客户端才可通过 MCP 调用。

| 配置 | 使用范围 | 留空时 |
| --- | --- | --- |
| `MCP_TOKEN` | 客户端在每次请求中发送 `Authorization: Bearer <客户端令牌>`，适用于公开工具目录、全局启停、批查和 MCP | 回环监听允许匿名业务请求。非回环监听拒绝启动 |
| `MCP_ADMIN_TOKEN` | 运维人员向管理接口发送独立 Bearer 令牌，管理服务器、凭据、分组、来源和发布 | 关闭私有管理权限，业务接口保持可用 |

令牌不可相同，无效或重复的凭据返回 401。管理令牌不能用于批查和 MCP。不要向浏览器应用或模型分发网关令牌。上游连接凭据由网关单独管理。公开目录提供全局启停，须将访问范围限制在受信服务内。

[公开目录](../api/public.catalog.openapi.yaml) · [按 ID 批查](../api/resolve.openapi.yaml) · [MCP 协议](MCP.md) · [管理员指南](ADMIN.md)

## 二、允许访问的接口

客户端仅能读取已发布的公开字段。即使知道服务器 UUID，也无法查询其配置。

| 方法与路径 | 字段和行为 |
| --- | --- |
| `GET /admin/v1/tools` | 参数仅限 `q`、`group_name`、`limit`、`cursor`。分页返回 `items` 和 `next_cursor`，含停用和写入工具。每项为 `id, name, kind, group_name, description, enabled, side_effects, etag`，另有可选的 `source_etag` |
| `GET /admin/v1/tools/{id}` | 返回 `id, name, config` 和可选的 `source_etag`。响应头提供 `ETag`。默认 config 含 `kind, group_name, description, enabled, side_effects`。追加 `?include_schema=true` 可读取已发布的输入和输出声明 |
| `PATCH /admin/v1/tools/{id}` | 只接受 `{"enabled":true}` 或 `{"enabled":false}`。这是全局开关，会影响所有引用该工具的 Agent。成功返回 204 和新 ETag，无响应正文 |
| `POST /agent/v1/tools/resolve` | 传 `{"ids":["工具 UUID"]}`。按输入顺序返回状态和公开定义。选择器仅挂载 `valid=true` 且 `sideEffects=false` 的工具 |
| `POST /mcp` | 发现和调用只读工具。`tools/call` 用 `params.name` 指定公开名，业务参数放在可选的 `params.arguments` 对象中 |

`kind=mcp` 只说明协议类型。响应不含服务器 ID、服务器名称、地址、来源键、远程工具名、路由、凭据、原始发现项或授权信息。目录仅按公开名称和公开说明搜索，`q` 最长 120 字符，`limit` 默认 50，范围 1–200。继续翻页时保持筛选条件。未发布工具不会出现在目录中。

工具管理详情页按 UUID 请求 `GET /admin/v1/tools/{id}?include_schema=true`。客户端从公开配置中读取 `input_schema` 和可选的 `output_schema`，保留原有 ETag 校验。列表、启停操作和 Agent 批查沿用原接口。停用工具也能读取已发布声明。详情不触发上游调用，不包含未发布的发现结果。

输入声明为 `{"type":"object","properties":{}}` 时可以传 `{}`。若返回了输入声明且省略输出声明，显示“未声明返回字段”。上游有时在 `fields` 参数说明里列出可返回的字段，页面可将其作为参考，不能据此添加校验约束。若整个输入声明缺失，请检查请求参数和网关版本。

公开工具名 `name` 和分组名 `group_name` 均可包含上游标识。工具列表和详情原样返回这两个字段。持久绑定使用 UUID，MCP 调用使用公开名，分组名不能用于查询上游服务器。

启停前读取详情，将原样带双引号的 `ETag` 放入 `If-Match`。若有 `source_etag`，原样放入 `If-Source-Match`。此条件只对当前工具有效，同一上游的不同工具值也不同。它不标识服务器，不能用来关联或查询来源。缺少条件返回 428，条件已变化返回 412，刷新后重新核对。请求中途断开由用户刷新确认结果，禁止自动重发。

未经授权的服务器、来源、分组、导入、完整编辑等路径返回 404。传入无效管理令牌会被拒绝。查询 `source_key` 等未开放字段返回 400。

## 三、绑定与调用

`tools/list` 读取请求头 `X-MCP-Tool-Names`，多个公开名用英文逗号分隔，每次最多 50 个。省略清单时，发现结果为空，已知名称仍可直接调用。显式传入清单后，发现和调用都受清单限制。可选的 `?group=` 会进一步缩小范围。

以下为已初始化会话中的调用示例。`id` 是本次 JSON-RPC 请求编号，`params.name` 是公开工具名。把业务参数传入 `arguments`，不要把上游连接信息交给模型。

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "method": "tools/call",
  "params": {
    "name": "calculator",
    "arguments": {"expression": "(2+3)*4", "precision": 2}
  }
}
```

成功时解析 `result.content[0].text` 得到 `{"value":"20.00","precision":2}`。先检查 HTTP 状态、顶层 `error` 和 `result.isError`。[判断失败的示例](TROUBLESHOOTING.md#读懂一次调用的结果)

### 持久绑定

工具 UUID 和公开名称在网关中各自唯一。MCP 按名称调用当前定义，无需先批查，也无需发送工具 UUID。删除后同名重建的工具会获得新 UUID，后续按名调用会命中新工具。

持久绑定的公开名称在同一 Agent 内必须唯一。更新或回退 Agent 时继续用原 UUID 检查最新定义。旧 ID 失效时保留原绑定并提示用户，禁止按同名工具自动恢复。读写属性发布后固定，写入工具可以出现在目录和批查结果中，当前无法执行。

```mermaid
sequenceDiagram
    participant H as 应用入口
    participant P as Agent 装配服务
    participant K as MCP 客户端
    participant G as kora-mcp
    participant D as PostgreSQL 注册库
    participant T as 本地或远程工具
    H->>P: 按草稿或会话快照获取 Agent
    opt 快照中有工具绑定
        P->>G: POST /agent/v1/tools/resolve 传已选 UUID
        G->>D: 按指定 ID 查询工具、分组和来源
        G-->>P: 按请求顺序返回状态、读写属性和公开定义
    end
    alt 全部绑定可用、只读且名称无冲突
        P-->>H: 返回按角色装配的 Agent
        H->>K: 调用当前角色已选工具
        K->>G: tools/call 提交公开名和业务参数
        G->>D: 按公开名读取当前启用路由和读写属性
        alt 名称在请求范围内、路由有效且明确只读
            G->>T: 使用同一条路由，仅传业务参数
            T-->>G: 工具返回 JSON 字符串或错误
            G-->>K: 本次调用结果
        else 写入、属性不明、路由失效或名称超出范围
            G-->>K: TOOL_UNAVAILABLE
        end
    else 绑定未通过复核
        P-->>H: 拒绝装配，保留原绑定
    end
```

`POST /agent/v1/tools/resolve` 每批 1–50 个互不重复的小写 UUID。空批、重复、格式错误返回 400，数量或容量超限返回 413，无法确认时返回 503。未找到、已停用及明确不可用的工具只返回 `id`、`valid=false` 和 `code=TOOL_UNAVAILABLE`。批查不访问上游，结果仅代表当时的状态。

## 四、部署与验收

启动和升级见[部署指南](DEPLOY.md)。同一注册库的各进程共用工具定义、密钥和出站策略。业务监听可以省略管理令牌，并在代理层只放行 `/mcp` 和 `/agent/v1/tools/resolve`。

以下命令适用于有公开目录访问权限的受信终端。若已启用客户端认证，先由部署环境注入 `MCP_TOKEN`。只在初次对接时人工核对工具名并取得 UUID。后续初始化使用已保存的 ID。

```bash
base=http://127.0.0.1:8765
curl -fsS "$base/readyz"
gateway_client_get() {
  if [ -n "${MCP_TOKEN:-}" ]; then
    printf 'Authorization: Bearer %s\n' "$MCP_TOKEN" | curl -fsS -H @- "$1"
  else
    curl -fsS "$1"
  fi
}
gateway_client_get "$base/admin/v1/tools?q=calculator"
TOOL_ID='替换为已核对的计算器 UUID'
.venv/bin/kora-mcp check "$base/mcp" --ids "$TOOL_ID"
```

检查命令只批查、初始化和发送 ping。执行示例见 [MCP 调用](MCP.md#call)。用业务身份访问 `/admin/v1/mcp-servers` 应返回 404。发布远程工具后检查公开字段中没有服务器地址、来源配置或凭据。分组名原样公开。
