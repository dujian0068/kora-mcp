# kora-mcp 文档

[快速启动并验证一次调用](../README.md#快速开始) · [故障排查](guides/TROUBLESHOOTING.md) · [配置项](guides/CONFIGURATION.md) · [开发与测试](guides/DEVELOPMENT.md)

## 按任务阅读

| 任务 | 指南 | 完成标志 |
| --- | --- | --- |
| 部署、迁移或恢复网关 | [部署与验收](guides/DEPLOY.md) → [注册库与迁移](guides/DATABASE.md) | 探针通过，客户端能从目标网络执行一个已发布的只读工具 |
| 接入富途、自建搜索或其他 MCP 服务 | [配置出站与密钥](guides/CONFIGURATION.md#启用远程-mcp) → [授权、发现和发布](guides/UPSTREAM.md) | 目标工具已发布且启用。以实际参数测试成功，业务客户端看不到连接凭据 |
| 把函数、接口或数据库查询封装为工具 | [工具开发与登记](guides/TOOLS.md) → [管理 API](guides/ADMIN.md) | 核对输入、输出、读写属性和超时。分别验证成功、参数错误和停用行为 |
| 在应用中选择并调用工具 | [客户端接入](guides/CLIENT.md) → [MCP 报文与失败处理](guides/MCP.md) | 能按 UUID 复核绑定、按公开名调用，并正确处理 HTTP 200 下的错误 |
| 处理线上故障 | [诊断流程](guides/TROUBLESHOOTING.md) → [失败记录字段](guides/ADMIN.md#27-查看工具失败记录) | 已定位入口、注册库、上游连接或工具执行中的失败环节 |
| 修改网关实现 | [当前需求与规划](PRD.md) → [架构与时序](DESIGN.md) → [开发与回归测试](guides/DEVELOPMENT.md) | 能说明本次改动影响的契约、迁移和验收场景 |

## 接口契约

同一路径可能按凭据返回不同字段。先确定调用身份，再选择对应的契约。下表中的 OpenAPI 文件已经声明基础路径，生成客户端时避免重复拼接。

| 调用者 | 接口范围 | 契约 |
| --- | --- | --- |
| 业务应用 | `/admin/v1/tools` 的公开列表、详情、全局启停 | [public.catalog.openapi.yaml](api/public.catalog.openapi.yaml) |
| Agent 装配服务 | `POST /agent/v1/tools/resolve`，批量读取当前绑定 | [resolve.openapi.yaml](api/resolve.openapi.yaml) |
| MCP 客户端 | `POST /mcp`，初始化、发现、调用与错误处理 | [JSON-RPC 报文与示例](guides/MCP.md) |
| 网关管理员 | 工具完整定义、跨组预览、在线测试、失败记录 | [admin.tools.openapi.yaml](api/admin.tools.openapi.yaml) |
| 网关管理员 | 服务器、OAuth、发现任务、候选工具及发布 | [mcp-servers.openapi.yaml](1.5.0/mcp-servers.openapi.yaml) |
| 网关管理员 | 分组、来源、处理器、预览和导入 | [admin.openapi.yaml](api/admin.openapi.yaml) 中的当前接口，规划部分见下文 |

**部署边界**　业务目录允许修改全局启停状态。仅需执行的应用建议只开放 `/mcp` 和 `/agent/v1/tools/resolve`。`X-MCP-Tool-Names` 用于选择工具，由请求方填写，不能提供多租户隔离。

## 当前实现与历史资料

- 当前网关已经提供管理页面、只读工具在线测试、进程内失败记录和独立的管理令牌。按客户端授权、长期调用审计与聚合统计仍在规划中。`admin.openapi.yaml` 中的 `/clients`、`/principals`、`/credentials`、`/debug/calls`、`/calls` 等规划路径不能作为当前联调依据。
- [1.4.3 工具身份需求](1.4.3/KORA_MCP_PRD.md) 和 [1.5.0 网关需求](1.5.0/PRD.md)、[客户端需求](1.5.0/CLIENT_MCP_PRD_1.5.0.md)、[设计](1.5.0/DESIGN.md) 用于追溯版本决策。现行调用只传公开名，服务器与凭据只由网关管理员维护。服务器 OpenAPI 契约仍在 `1.5.0/` 下维护。
- 数据库初始化以[随包发布的迁移](../src/kora_mcp_store/migrations)为准。`deploy/sql/` 下的权限规划和 `archive/` 下的历史提案不属于日常升级步骤。
