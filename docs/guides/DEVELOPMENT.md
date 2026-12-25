# 开发与回归测试

仓库采用 `src/` 布局。核心逻辑、服务入口、持久化和命令行随同一个 Python 发行包安装。运行网关只需启动一个服务进程，注册库独立部署。

| 目录 | 职责与入口 |
| --- | --- |
| [src/kora_mcp](../../src/kora_mcp) | `core/` 定义配置与协议数据，`local/` 加载插件，`tools/` 实现内置工具，`adapters/` 负责调用，`openapi/` 转换接口声明 |
| [src/kora_mcp_server](../../src/kora_mcp_server) | `app.py` 组装服务，`api/` 处理 MCP、Agent、管理请求和页面资源，`workers.py` 运行上游发现任务 |
| [src/kora_mcp_store](../../src/kora_mcp_store) | PostgreSQL 注册库、工具查询与发布、批量导入、上游任务持久化。运行时迁移随包放在 [migrations/](../../src/kora_mcp_store/migrations) |
| [src/kora_mcp_cli](../../src/kora_mcp_cli) | 统一命令行，包含启动、自检、数据库初始化、登记和凭据维护 |
| [deploy](../../deploy) | Dockerfile、Compose、可选文档挂载与独立运维 SQL |
| [tests](../../tests) | `unit/` 按模块拆分，`integration/` 包含 API、PostgreSQL 和浏览器测试，`support/` 放共享辅助代码 |
| [examples](../../examples) | 可导入配置、Kora 客户端和示例上游 |
| [docs](../README.md) | 总体需求和架构、版本文档、`guides/` 操作指南、`api/` 接口契约和 `assets/` 截图 |

开发环境使用 Python 3.11 或更高版本，从项目根目录安装。可编辑安装会直接加载 `src/` 中的 Python 代码。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/kora-mcp --help
.venv/bin/ruff check src tests
```

新增内置工具时，在 [tools/](../../src/kora_mcp/tools) 实现并用 `@tool` 声明，加入[内置加载清单](../../src/kora_mcp/tools/__init__.py)，在 [tests/unit/tools/](../../tests/unit/tools) 增加用例。需要随示例部署时同步更新 [local.yaml](../../examples/local.yaml)。外部插件从 `kora_mcp.local` 导入 `tool` 和 `json_result`。

## 分层运行测试

以下命令从项目根目录执行。单元测试和进程内 API 测试可以离线运行。

```bash
.venv/bin/python -m unittest discover -s tests/unit -t . -v
.venv/bin/python -m unittest discover -s tests/integration/api -t . -v
.venv/bin/python -m unittest -v
```

第三条命令发现所有 Python 测试，未指定测试库时跳过相应的 PostgreSQL 用例。离线 API 测试构造应用时清除宿主的 `MCP_*` 部署配置，退出后恢复。数据库测试只使用显式的测试连接。提供 `MCP_TEST_DATABASE_URL` 后，测试会在专用可写测试库中初始化表结构并清理自己创建的记录。

运行全部测试还需为 `MCP_TEST_PROVISION_DSN` 指定**专用、可丢弃的 PostgreSQL 实例**中的另一测试库。此套件会创建或重设集群角色 `kora_mcp_runtime` 的密码、检查权限，并在回滚事务中测试主外键、类型与触发器异常。不要使用开发或生产实例的连接串。

```bash
MCP_TEST_DATABASE_URL='postgresql:///kora_mcp_test' \
MCP_TEST_PROVISION_DSN='postgresql:///kora_mcp_provision_test' \
.venv/bin/python -m unittest -v
```

管理页另有[独立浏览器测试](../../tests/integration/ui/admin.test.cjs)。在可加载 `playwright-core` 的 Node.js 环境中运行 `CHROME_PATH='/path/to/chrome' node --test tests/integration/ui/*.test.cjs`。页面和模拟接口均由本机样本提供，覆盖[服务器接入、授权回调和发布](../../tests/integration/ui/servers.test.cjs)、并发启停、跨组确认、输入保真、重名候选、发现分页、OpenAPI 选择性导入和数据库目录，无需启动网关或数据库。

## 按变更选择测试

| 修改范围 | 首先验证 | 要确认的行为 |
| --- | --- | --- |
| 接入表单和凭据 | [服务端集成](../../tests/integration/postgres/test_upstream_auth.py) · [浏览器交互](../../tests/integration/ui/servers.test.cjs) | 新建、轮换、清空、地址切换与失败重试。测试、发现和执行使用同一凭据。检查响应、日志和失败记录不会泄露明文 |
| 路由和公开目录 | [工具身份](../../tests/integration/postgres/test_tool_identity.py) · [目录](../../tests/integration/postgres/test_catalog.py) | 名称和 UUID 各自唯一，按名调用与按 ID 批查分开。公开目录只返回允许的字段 |
| 管理页测试与诊断 | [调试接口](../../tests/integration/postgres/test_console_calls.py) · [参数表单](../../tests/integration/ui/tool-test.test.cjs) | 未确认时不调用，提交只执行一次。执行失败能够用请求 ID 关联记录 |
| 数据库迁移 | [部署与权限](../../tests/integration/postgres/test_deployment.py) | 初始化可重入，已有记录不被覆盖，运行账户能完成业务请求且权限受限 |

测试前核对使用的注册库和进程配置。输出中有 `skipped` 时，记录跳过的范围。浏览器测试模拟管理 API，PostgreSQL 集成测试模拟远程 MCP 服务。真实上游的权限、限流和返回质量需在获得授权后用最小只读请求单独验收。

## 旧部署升级

先在目标虚拟环境中安装新包，再切换启动命令。`python -m kora_mcp_cli` 与 `kora-mcp` 使用同一入口。

| 原命令 | 安装后的命令 |
| --- | --- |
| `python server.py` 或 `python -m gateway` | `kora-mcp serve` |
| `python check.py` 或 `python -m gateway.check` | `kora-mcp check`，批查使用 `--ids` |
| `python -m gateway.cli <子命令>` | `kora-mcp <子命令>` |
| `docker compose up -d --build` | `docker compose --env-file .env -f deploy/compose.yaml up -d --build` |

[src/gateway](../../src/gateway) 只保留现有启动器和本地插件使用的少量导入路径。新增代码直接引用四个正式包。容器升级沿用原 Compose 项目名和卷，若曾用 `-p` 指定名称，请继续带上相同的 `-p` 参数。
