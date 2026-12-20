# kora-mcp

独立的 MCP 工具网关。客户端通过一个 `/mcp` 入口使用本地函数、HTTP API、远程 MCP 服务和 PostgreSQL 只读查询。业务工具按需从 PostgreSQL 读取，每个公开名只有一条当前定义。网关不在内存中复制注册库，也不依赖 Redis。

[部署与验收](docs/guides/DEPLOY.md) · [项目需求](docs/PRD.md) · [工具身份与调用需求](docs/1.4.3/KORA_MCP_PRD.md) · [架构与流程图](docs/DESIGN.md) · [MCP 接口](docs/guides/MCP.md) · [批量校验契约](docs/api/resolve.openapi.yaml) · [管理接口](docs/guides/ADMIN.md) · [数据库与 DDL](docs/guides/DATABASE.md)

**远程 MCP 接入**　[富途、Tushare 和自定义服务操作指南](docs/guides/UPSTREAM.md) · [客户端接入说明](docs/guides/CLIENT.md) · [公开目录契约](docs/api/public.catalog.openapi.yaml) · [网关私有管理契约](docs/1.5.0/mcp-servers.openapi.yaml)

服务器只在网关管理。配置出站目标、库外密钥和管理令牌后，打开[本机管理页 → MCP 服务器](http://127.0.0.1:8765/admin/#servers)。选择「富途」在弹窗中授权只读行情，或选择「Tushare」粘贴 Token、完整 URL 或官方配置。连接成功后自动发现工具。勾选需要的工具，核对公开名、业务说明、分组和读写属性后再发布。勾选「发布后启用新增工具」可在发布后立即尝试启用。

也可在配置好管理令牌的终端使用命令行。

```bash
.venv/bin/kora-mcp connect futu
.venv/bin/kora-mcp connect tushare
.venv/bin/kora-mcp upstream list
```

已有实例请先运行 `kora-mcp audit-mcp` 盘点旧来源，再用迁移账户执行 `kora-mcp init-db --provision-runtime`，完成 [006 上游认证](src/kora_mcp_store/migrations/006_upstream_auth.sql)、[007 工具删除](src/kora_mcp_store/migrations/007_withdraw_tool.sql)、[008 工具超时继承](src/kora_mcp_store/migrations/008_inherit_timeout.sql)及运行账户授权。网关只访问已获出站许可的 HTTPS 服务，支持 Bearer、API Key、查询参数 Token 和 OAuth。

在工具列表点「测试」，或打开工具详情后点「测试」，右侧会按已保存的输入声明显示参数表。可切换到 JSON 填写复杂参数。点击「运行测试」才会发起一次真实调用，详情见[管理接口的在线测试说明](docs/guides/ADMIN.md#26-在线测试已发布的只读工具)。

在「工具」页可按启用状态、分组、来源与关键字筛选，列表显示当前页、总页数和匹配数。删除工具需要管理员确认，旧 UUID 随即失效。富途行情可从「MCP 服务器 → 富途 → 管理 → 发现的工具 → 常用行情」选择并发布，操作见[接入指南](docs/guides/UPSTREAM.md)。

## 客户端接入

[启动与联调步骤](docs/guides/CLIENT.md) · [公开目录与启停](docs/api/public.catalog.openapi.yaml) · [按 ID 批查](docs/api/resolve.openapi.yaml)

新库和旧库都先用迁移账户运行 `kora-mcp init-db`。升级会为每条工具回填固定 UUID，并锁定已登记工具的读写属性。备份并安排维护窗口后再升级已有注册库。

| 配置 | 作用 |
| --- | --- |
| `MCP_TOKEN` | 客户端 Bearer 令牌。回环监听可留空。非回环监听必须配置 |
| `MCP_ADMIN_TOKEN` | 网关管理 Bearer 令牌。留空关闭私有管理，设置时必须与客户端令牌不同 |

工具 UUID 和公开名称各自唯一。`tools/call` 按 `params.name` 调用，业务参数放在 `params.arguments`。管理端按 UUID 操作，保存了工具绑定的 Agent 可用 `POST /agent/v1/tools/resolve` 按 UUID 批查。未配置客户端令牌时，受信本机进程也能使用公开目录的全局启停接口。

**网关只允许调用明确标记为只读的工具。** 管理列表的 `side_effects` 与开关 `enabled` 分开返回。写入工具仍可管理、启停和批查。`tools/list` 只展示可用的只读工具，直接调用写入工具也会收到 `TOOL_UNAVAILABLE`。

网关按登记的读写属性判断。请核对上游操作的实际行为，业务接口仅向受信服务开放。客户端不应持有网关管理令牌。

## 1. 启动

首次部署请看[网关部署与验收](docs/guides/DEPLOY.md)，按环境选择 Compose 或现有 PostgreSQL，完成 Kora 真实调用、上游验证和恢复演练。当前建议在本机或受控内网试用只读工具。

安装后统一使用 `kora-mcp` 命令。用 `kora-mcp serve` 启动服务，`kora-mcp check` 检查连接，`kora-mcp --help` 查看所有子命令。未激活虚拟环境时，在命令前加 `.venv/bin/`。

### 用 Docker Compose 启动网关与 PostgreSQL

在项目根目录首次执行以下命令。第一条命令在本地生成四个独立的随机值，已有 `.env` 时会拒绝覆盖。保留该文件，后续启动复用数据库密码。

```bash
python3 - <<'PY'
import os, secrets
with open(".env", "x", opener=lambda p, f: os.open(p, f, 0o600)) as f:
    for key in ("POSTGRES_PASSWORD", "MCP_RUNTIME_PASSWORD", "MCP_TOKEN", "MCP_ADMIN_TOKEN"):
        print(f"{key}={secrets.token_hex(32)}", file=f)
PY
docker compose --env-file .env -f deploy/compose.yaml up -d --build
docker compose --env-file .env -f deploy/compose.yaml exec gateway kora-mcp check
```

**从旧版升级**　保留原数据库卷与 `POSTGRES_PASSWORD`，在已有 `.env` 中新增独立随机值 `MCP_RUNTIME_PASSWORD`，可用 `python3 -c 'import secrets; print(secrets.token_hex(32))'` 生成。已使用上游令牌的部署还需按第 4 节配置 HTTPS 和来源绑定。随后执行 `docker compose --env-file .env -f deploy/compose.yaml up -d --build`。无需重建注册表或清空工具。自动化覆盖导入也需要改为第 2 节的两步确认。

**第三期修订。** 用 Python 部署时按 [pyproject.toml](pyproject.toml) 重新执行 `.venv/bin/python -m pip install .` 并重启，容器部署需重新构建。核心表沿用现有结构，分组索引由下文的迁移命令补建。更新后请重新读取来源和发布预览。恢复含启用工具的分组须先用 `GET /admin/v1/groups/{group_name}?impact=true` 核对成员，再提交 `If-Match` 与 `X-Impact-Token`。启动补录若发现新工具依赖的分组或来源与文件内声明冲突，整批回滚并中止本次启动。

配置和业务 JSON 小数直接读取为 `Decimal`。管理端、OpenAPI、MCP 发现和工具执行保留十进制数值。数据库 `numeric` 的参数和结果使用十进制字符串。工具成功时返回 JSON 字符串，金额等精确小数字段在 JSON 内也使用字符串。本地插件的小数参数、默认值、约束和序列化前的小数使用 `Decimal`。用十进制文本构造常量，例如 `Decimal("0.01")`。含 `float` 声明的插件无法加载，即使 `0.25` 这样的值也不接受。请安装 [pyproject.toml](pyproject.toml) 中的 Pydantic 2.14 或更新的 2.x 版本。详见[管理端数值范围](docs/guides/ADMIN.md)和[客户端注意事项](docs/guides/MCP.md)。请从原始上游重新核对旧版可能已经舍入的限制值。已登记的 OpenAPI 工具如需接受 201 或 202 空正文，须重新预览并确认导入。已有工具不会自动改写。

已有注册库升级时，由迁移账户执行一次 `.venv/bin/kora-mcp init-db`，补建覆盖全部启停状态的分组索引。Compose 已包含迁移步骤。大表可按[数据库说明](docs/guides/DATABASE.md)提前并发建索引。异常旧声明不影响同批其他工具，管理员可从列表单独停用后完整保存修正的配置。

迁移会核对主键列、工具到分组和来源的外键、必要字段类型、空值约束及写令牌触发器。若返回 `SCHEMA_CONFLICT`，请对照[核心表 DDL](src/kora_mcp_store/migrations/001_gateway.sql)检查差异。命令不会自动重建已有表。升级前请核对存量工具的 Schema 内部引用和来源变量名，未解析的引用会使工具不可用，变量名最多 128 个字符。

[Compose 配置](deploy/compose.yaml) 中的 `migrate` 一次性任务使用原数据库所有者检查或创建核心表，配置运行角色，成功退出后启动网关。网关只收到 `kora_mcp_runtime` 的数据库密码。迁移失败时先查看 `docker compose --env-file .env -f deploy/compose.yaml logs migrate`。

Compose 仅将网关端口映射到宿主机的 `127.0.0.1:8765`。数据库使用独立卷。打开 [管理页](http://127.0.0.1:8765/admin/)，使用本地 `.env` 的 `MCP_ADMIN_TOKEN`。客户端使用 `MCP_TOKEN`。若端口被占用，可在 `.env` 设置 `MCP_PUBLISHED_PORT=8766`，并同步调整宿主机访问地址。

### 用 Python 连接现有 PostgreSQL

使用 Python 3.11+ 和已创建的 PostgreSQL 16+ 数据库。以下以专用实例中的 `kora_mcp` 库为例。首次运行使用能建 schema、创建角色并授权的迁移账户。命令行从环境读取配置，不自动加载 Compose 的 `.env`。运行密码和管理令牌应由部署方保管，重复执行迁移会将运行密码设为本次提供的值。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
export MCP_RUNTIME_PASSWORD="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
MCP_DATABASE_URL='postgresql:///kora_mcp' .venv/bin/kora-mcp init-db --provision-runtime
export MCP_DATABASE_URL='postgresql://kora_mcp_runtime@127.0.0.1/kora_mcp'
export PGPASSWORD="$MCP_RUNTIME_PASSWORD"
unset MCP_RUNTIME_PASSWORD
export MCP_ADMIN_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))')"
export MCP_CONFIG_FILE=examples/local.yaml
.venv/bin/kora-mcp serve
```

已有受控账户时可由 DBA 仅执行 `kora-mcp init-db` 创建表，再按[数据库权限说明](docs/guides/DATABASE.md)单独授权。运行网关和导入工具都用受限账户。自动配置的运行角色名在一个数据库集群中唯一，多库共用集群时请由 DBA 分配不同运行账户。

用 `MCP_ADMIN_TOKEN` 的值登录 [管理页](http://127.0.0.1:8765/admin/)。示例默认绑定本机，普通调用无需令牌。若设置了 `MCP_TOKEN`，在运行检查脚本和客户端的终端使用同一值。

在另一个终端验证存活、就绪、MCP 握手和 ping。

```bash
curl -fsS http://127.0.0.1:8765/healthz
curl -fsS http://127.0.0.1:8765/readyz
.venv/bin/kora-mcp check
```

未设置数据库和启动文件时，可以用 `kora-mcp serve` 验证初始化与 ping。此时 `/healthz` 返回 200，`/readyz` 与需要注册库的批查返回 503。

## 2. 文件加载与托管发布

[本地示例配置](examples/local.yaml) 显式启用 `calculator`、`get_current_time`、`convert_timezone` 和 `date_calculate`。新增工具应先核对参数说明、超时及副作用。组和工具都启用后才对外生效。

### 通过远程 MCP 接入网页搜索

需要搜索时，可在「MCP 服务器 → 自定义 MCP」接入 [Tavily 或 Exa](docs/guides/UPSTREAM.md#远程网页搜索)，发现后选择工具发布。升级旧实例时，移除启动 YAML 中绑定 `web.search` 的本地声明，再核对并删除旧登记。网关不会按名称批量删除已有工具。

### 启用网页读取和文档解析

示例同时登记 `web_fetch` 和 `parse_document`，这两项默认停用。已有实例升级时先更新依赖或重建镜像，再使用上述示例作为 `MCP_CONFIG_FILE` 重启，只补缺项。使用自有配置文件的实例也可以运行 `.venv/bin/kora-mcp discover`，该命令新增的组和工具都需手动启用。无需修改数据库结构。

1. 仅配置需要的工具。Python 进程通过环境变量读取配置，Compose 通过项目目录下的 `.env` 传入。不要把密钥写入 YAML 工具声明或提供给 Agent。
2. 启动网关，在 `/admin/` 中确认分组已启用，再打开对应的工具开关。未配置的工具在批量校验中返回 `TOOL_UNAVAILABLE`，不影响其他工具。预检不会连接网页或读取具体文档。
3. 从工具列表复制需要启用的工具 UUID，用 `.venv/bin/kora-mcp check --ids "$TOOL_ID"` 校验。多个 UUID 用空格分隔。

| 工具与分组 | 部署配置 | 调用示例中的 arguments |
| --- | --- | --- |
| `web_fetch` · `web` | 设置 `MCP_WEB_ALLOWED_HOSTS=example.com,docs.python.org`。按实际需求列出精确域名，仅 HTTPS 443。远程搜索返回的网址仍须符合本地访问规则 | `{"url":"https://example.com/","format":"markdown","max_chars":100}` |
| `parse_document` · `documents` | Linux 或 macOS 上设置 `MCP_DOCUMENT_ROOT` 为专用可读目录的绝对路径。按下文配置容器挂载 | `{"document_ref":"reports/annual.pdf","page":2}` |

**容器文档目录**　先在宿主机创建专用目录，保证容器用户 UID 10001 可以读取。在 `.env` 设置 `MCP_DOCUMENT_DIR` 为该目录的绝对路径。启用[只读挂载配置](deploy/compose.documents.yaml)，容器内部使用 `/data/documents`。默认的 Compose 配置不会挂载宿主机文档。

```bash
docker compose --env-file .env -f deploy/compose.yaml -f deploy/compose.documents.yaml up -d --build
```

在第四期多客户端隔离上线前，实例内所有能调用该工具的客户端共享同一文档范围。只放入允许共享的材料，勿挂载项目根目录、用户主目录或密钥目录。工具不接收绝对路径、外部链接或任意文件上传，不执行公式和宏。仅有图像的 PDF 页需先做 OCR。

**长内容续读**　`web_fetch` 与 `parse_document` 每次默认返回 8000 个字符。若 `truncated=true`，保留原始参数，把 `next_cursor` 作为下次的 `cursor`。续读需保持公开工具名和选区一致。切换别名、资料发生变化或使用升级前签发的游标时，请从头读取。多副本或跨重启续读需配置一致的随机 `MCP_CONTENT_CURSOR_KEY`，建议用 `python3 -c 'import secrets; print(secrets.token_hex(32))'` 生成并单独保存。未设置时仅当前进程的游标有效。完整字段与错误码见 [MCP 工具契约第 3.1 节](docs/guides/MCP.md)。

### 维护已登记的工具

管理页默认使用[可视化表单](docs/guides/ADMIN.md)。本地工具通过代码发现或部署配置登记。登记后执行函数固定，表单只读展示输入参数，可调整分组、描述、超时与启停状态。「新增工具」提供 HTTP API 和 PostgreSQL 只读查询。新远程 MCP 请在「MCP 服务器」完成授权、发现和发布。切换到「高级 JSON」可编辑嵌套约束，切回表单不会提交。最后点「保存配置」才写入注册库。

| 操作 | 生效规则 |
| --- | --- |
| 设置 `MCP_CONFIG_FILE` 后启动 | 检查文件结构，跳过已登记的名称，仅校验和插入缺失项。已关闭的工具重启后仍然关闭。未指定文件时不自动写库 |
| 在 `/admin/` 保存单条记录 | 新增不覆盖同名记录。更新使用 ETag 防止覆盖其他人的修改。提交后下一次校验、发现和调用读取新值 |
| 在后台导入 YAML | 先预览新增、更新和跳过数量，再确认写入。默认遇到冲突整批回滚，勾选更新才会替换已有配置 |
| 通过命令行导入 | 同一事务写入组、来源和工具。文件中没有列出的记录保持原样 |
| 发现预装的本地函数 | 仅新增已声明的组和工具，均默认停用。保留已有配置和开关，列出声明差异 |

```bash
.venv/bin/kora-mcp discover --dry-run
.venv/bin/kora-mcp discover
.venv/bin/kora-mcp import examples/local.yaml --dry-run
.venv/bin/kora-mcp import examples/local.yaml
```

需要覆盖时先检查预览中的 `will_enable` 和 `affected_tools`，再将返回的 `preview_token` 原样用于第二条命令。文件正文、操作或相关记录发生变化后，旧确认失效，需重新预览。工具跨组时，网关同时核对原分组和目标分组。若原分组在预览后被紧急停用，旧预览提交返回 412，重新预览时会提示哪些工具将恢复。后台也会提示影响范围，管理 API 条件头见[导入及来源写入](docs/guides/ADMIN.md)。这些条件只保护本次写入，工具始终只有一条当前定义。

```bash
.venv/bin/kora-mcp import examples/local.yaml --update --dry-run
.venv/bin/kora-mcp import examples/local.yaml --update --preview-token '<preview_token>'
```

YAML 文件中表示编码、时间片段或枚举文本时，建议给 `"0010"`、`"1:20"`、`"on"` 等值加引号。部署配置的 YAML 加载器可能把未加引号的值解析成整数或布尔值，OpenAPI 的 YAML 加载器则将这些写法保留为文本。

### 编写本地工具

同步和异步工具都返回包含完整 JSON 的 `str`。在工具内调用一次 `json_result` 即可。它会把各层的 `Decimal` 编码为字符串，保留整数、布尔值和空值的类型。金额即使没有小数位，也应使用 `Decimal` 或十进制字符串。

```python
from decimal import Decimal
from typing import Annotated

from pydantic import Field

from kora_mcp.local import json_result, tool


@tool(handler="orders.quote", name="order_quote", group="orders",
      description="返回示例订单金额和数量", side_effects=False,
      output_schema={
          "type": "object", "required": ["amount", "quantity"],
          "properties": {
              "amount": {"type": "string", "description": "订单金额，按十进制字符串返回。"},
              "quantity": {"type": "integer", "description": "订单中的商品件数。"},
          },
      })
def order_quote(
    amount: Annotated[Decimal, Field(description="订单金额，单位为元。")],
    quantity: Annotated[int, Field(description="商品件数。")],
) -> str:
    return json_result({"amount": amount, "quantity": quantity})
```

传入 `{"amount":"123456789.12345678900","quantity":2}`，工具返回的 JSON 文本为 `{"amount":"123456789.12345678900","quantity":2}`。客户端用默认 JSON 解析器也能读到完整金额。计算时可用 `Decimal(data["amount"])` 或 Java 的 `new BigDecimal(amount)`。

输入参数用 `Field(description=...)` 写明含义、单位或示例。返回字段可以通过 `@tool(output_schema=...)` 声明。发现命令生成的草稿会包含这些描述，登记后管理页、批量预检和 MCP 发现都能看到。已有记录需按上面的更新流程同步，保留现场开关和自定义配置。

没有业务数据的操作可以省略 `output_schema`，成功时返回 `json_result({})`，失败时抛出 `ToolError`。调用方先处理 HTTP 和 JSON-RPC 错误，再检查 `result.isError`。若声明了必返字段，成功结果必须含有这些键。

已有 JSON 文本可直接返回。手写 JSON 时，任何层级的小数及科学计数法数值都要加引号。远程 HTTP 或 MCP 服务也应直接返回金额字符串，在 `output_schema` 中将该字段声明为 `type: string`。网关按声明校验，无需根据字段名猜测类型。

网关将原文放进 `content[0].text`，客户端解析一次即可。显式声明其他返回类型会导致注册失败。实际返回字典、列表、数字、字节串或无效 JSON 文本会得到 `OUTPUT_INVALID`。工具执行失败时用 `ToolError` 报错，详见[结果与错误](docs/guides/MCP.md)。

扩展本地工具时，在 CLI 和所有网关实例安装相同的可信 Python 包，并配置 `MCP_TOOL_MODULES`，例如 `company_tools.orders,company_tools.shipping`。加载只识别已声明的函数。登记时输入 Schema 必须与处理器一致。处理器声明 `side_effects=True` 时，任何别名都必须保留这个标记。实际业务参数由工具校验。声明输出 Schema 后，返回文本解析出的对象也必须符合声明。处理器已移除或输入声明失效时，仍可在管理页单独停用原工具，停用时不能同时修改其他内容。每进程有 8 个本地执行线程和 8 个独立的结果处理线程。相关线程繁忙时返回 `TOOL_UNAVAILABLE`，超时不返回迟到的成功结果。同步函数可能继续运行直至自行退出，期间仍占用名额。有副作用的调用超时后应先核对执行结果。

管理页启停工具会调用 `PATCH /admin/v1/tools/{id}`，正文只提交 `enabled`。自建管理客户端应使用列表中已核对的 `etag`，HTTP、MCP 和数据库工具必须把同一行的 `source_etag` 放入 `If-Source-Match`。完整 PUT 和跨组预览也要提交该头。遇到 412 请刷新并核对，不能自动换用新条件重试。单项 PUT 和 PATCH 都不接受 `dry_run` 等查询参数。跨组修改现有工具前需调用 `POST /admin/v1/tools/{id}/move-preview`，确认后随 PUT 提交 `X-Move-Token`。漏发确认返回 428，预览失效返回 412。详细流程见[管理接口](docs/guides/ADMIN.md)。

![来源管理页，按来源导入 OpenAPI、浏览查询目录和发现 MCP 工具](docs/assets/admin-console.png)

## 3. Agent 只挂载选定工具

直接调用只需知道公开名，例如 `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"calculator","arguments":{"expression":"2+3"}}}`。顶层 `id` 用来匹配 JSON-RPC 请求和响应。

需要持久绑定的 Agent 可以在[工具目录](docs/guides/CLIENT.md)选择工具，保存 UUID。启动时按 ID 批查 1 至 50 项，核对返回顺序、ID、名称和只读属性。将通过检查的名称组成 `X-MCP-Tool-Names`，未传清单时 `tools/list` 返回空列表。调用始终使用该名称当前对应的工具。

在已安装 Kora 和 MCP SDK 的 Python 环境中运行[计算器示例](examples/kora_client.py)。它使用模拟模型和真实网关。需要认证时由运行环境提供 `MCP_TOKEN`。

```bash
GATEWAY_URL=http://127.0.0.1:8765 python examples/kora_client.py
```

## 4. 接入远程服务

远程服务可以使用 Java、Go、Python 等语言。普通 HTTP API 通过指定方法、固定相对路径和字段映射接入。原生 MCP 服务通过 Streamable HTTP 接入，支持先发现、再选择工具登记。

下面通过 [示例上游](examples/upstream.py) 验证普通 HTTP 订单查询。该进程的匿名 MCP 演示端点不满足 1.5.0 的上游接入要求。

```bash
.venv/bin/python examples/upstream.py
```

在已配置 `MCP_DATABASE_URL` 的网关终端设置允许的来源，导入 [远程声明](examples/remote.yaml)，然后启动或重启网关。

```bash
export MCP_SOURCE_REFS=ORDERS_URL
export ORDERS_URL=http://127.0.0.1:18766
.venv/bin/kora-mcp import examples/remote.yaml
.venv/bin/kora-mcp serve
```

在管理页核对并启用 `query_order`，用 `{"order_id":"A100"}` 验证。远程 MCP 请按[上游 MCP 操作指南](docs/guides/UPSTREAM.md)配置受信 HTTPS 目标，测试连接并确认登记后，再单独启用工具。

**带凭据的 HTTP API**　部署者需为具体的来源键固定协议、端点引用和令牌引用。以下配置要求 `ORDERS_URL` 指向有效的 HTTPS 地址，令牌由部署环境注入 `ORDERS_TOKEN`。在 CLI 和网关中使用同一份绑定，来源配置中填 `secret_ref: env:ORDERS_TOKEN`。请勿将实际令牌写入 YAML。

```bash
export MCP_SOURCE_BINDINGS='{"orders_api":{"kind":"http","endpoint_ref":"env:ORDERS_URL","secret_ref":"env:ORDERS_TOKEN"}}'
```

旧的 `MCP_SOURCE_REFS` 只允许无凭据地址。绑定不匹配、凭据缺失或凭据经明文 HTTP 发送的配置都会被拒绝。修改已登记来源前，请核对受影响的已启用工具。来源列表的 `etag` 贯穿管理页的首次预览、翻页、改名和保存。来源改变需刷新核对。撤销带凭据的来源后，工具登记、启用和会重新开放该工具的分组变更均被拒绝。停用仍可进行。上游 MCP 支持结构化和文本结果，不透传图片等内容。投影后的业务结果或发现元数据中若包含本次上游令牌原文，网关会拒绝返回。仍应在上游关闭密钥回显，并为 HTTP 工具设置 `response_fields`，只向客户端返回所需字段。

### 4.1 从 OpenAPI 选择操作

在「来源」打开 `orders_api` 的「导入 OpenAPI」，选取 [订单示例](examples/orders.openapi.json) 并指定已创建的分组 `orders`。选择 `GET /orders/{order_id}`，核对路径、查询参数、`X-Locale` 和响应字段。若已通过 `remote.yaml` 创建同名工具，可输入另一个名称，再预览并确认。示例上游只实现查询，请保留 POST 操作为未选中。

每次只保存确认的操作，默认停用。更新已有工具也会将其置为停用，确认前请核对影响。文档中的服务地址和认证配置不会用于调用，实际请求始终使用已登记的 HTTP 来源。支持的文档范围和管理 API 见[管理接口](docs/guides/ADMIN.md)。

### 4.2 接入只读 PostgreSQL

为业务库准备单独的只读账户，按[数据库设计](docs/guides/DATABASE.md)授予需要的列权限。通过部署环境向网关和 CLI 注入 `INVENTORY_DSN`，指定 `host`、`dbname`、`user` 及业务库自身的连接凭据。注册库继续使用 `MCP_DATABASE_URL`。下例假定业务表为 `public.inventory(sku, warehouse, quantity)`。

```bash
export MCP_DATABASE_BINDINGS='{"inventory_db":{"endpoint_ref":"env:INVENTORY_DSN","max_rows":100,"timeout_ms":3000,"queries":{"inventory_by_sku":{"schema":"public","table":"inventory","columns":["sku","warehouse","quantity"],"filters":["sku"]}}}}'
.venv/bin/kora-mcp import examples/database.yaml --dry-run
.venv/bin/kora-mcp import examples/database.yaml
```

使用相同环境启动或重启网关。Compose 已传入上述两个变量，使用其他连接变量名时同步补充服务环境。打开「来源 → inventory_db → 查询目录」检查字段是否可用。可以从目录生成工具草稿，也可以直接核对并启用[示例工具](examples/database.yaml)。示例将实际行数限制为 2。Agent 仅提交 `{"sku":"A"}`，不提交 SQL、表名或连接信息。

**精确小数。** PostgreSQL 的 `numeric` / `decimal` 列使用十进制字符串传入和返回。例如把筛选参数 `amount` 声明为 `{"type":"string"}`，调用时传 `{"amount":"1234567890.123456789"}`。客户端从原始文本生成参数。先转为浮点数再转字符串会丢失精度。整数和布尔列仍用 `integer` 和 `boolean`。查询目录不接受 `real` 或 `double precision` 列。

**升级已有数据库工具。** 完成注册库的[分组索引升级](docs/guides/DATABASE.md)后，查询确认摘要保存在现有字段中。缺少摘要的旧工具会暂停对 Agent 提供，开关原值保留。在管理页打开工具，核对表、列、筛选条件和限制，将旧的小数筛选 `number` 改为 `string`，完整保存。也可修改 YAML 后用 `--update --dry-run` 预览，再用 `--update --preview-token` 确认。启动补缺不会覆盖已有工具。部署者调整查询范围时，同样需要重新核对受影响的工具。详见[数据库接入与确认](docs/guides/ADMIN.md)。

## 5. 部署参数与验证

| 参数 | 用途 |
| --- | --- |
| `MCP_HOST`、`MCP_PORT` | 默认 `127.0.0.1`、`8765`。非回环监听必须配置 `MCP_TOKEN` |
| `MCP_ALLOWED_HOSTS` | 附加允许的 Host，逗号分隔，例如 `gateway:8765`。反向代理应保留原始 Host 和正确的协议 |
| `MCP_DATABASE_URL` | PostgreSQL 注册库连接串，初始化脚本见 [001_gateway.sql](src/kora_mcp_store/migrations/001_gateway.sql) |
| `MCP_CONFIG_FILE` | 可选的启动 YAML 文件，按当前工作目录解析。Compose 默认加载本地示例，设为空字符串可关闭 |
| `MCP_TOKEN` | 客户端共享的入口令牌。健康探针无需令牌 |
| `MCP_ADMIN_TOKEN` | 网关管理员专用，须与普通令牌不同。未设置时关闭私有管理接口 |
| `MCP_UPSTREAM_KEYS`、`MCP_UPSTREAM_KEY_ID`、`MCP_UPSTREAM_TARGETS` | 上游凭据加密及出站策略。`MCP_UPSTREAM_TARGETS` 可设为 `{"public_https":true}` 允许所有公网 HTTPS 上游，内网单独配置，详见[配置步骤](docs/guides/UPSTREAM.md) |
| `MCP_RUNTIME_PASSWORD` | 一次性配置运行账户时使用，须与数据库所有者密码不同。Compose 会将它作为网关的 `PGPASSWORD` |
| `MCP_TOOL_MODULES` | 可信工具模块名，以逗号分隔。默认仅内置函数 |
| `MCP_SOURCE_BINDINGS` | 按来源键绑定协议、端点及可选凭据引用的 JSON 对象 |
| `MCP_DATABASE_BINDINGS` | 以数据库来源名为键的只读查询范围、连接引用、行数和超时，见第 4.2 节 |
| `INVENTORY_DSN` | 仅供示例的业务库连接字符串。实际值只注入运行环境，禁止放入工具配置 |
| `MCP_SOURCE_REFS` | 仅兼容无凭据的端点环境变量名，逗号分隔。默认不开放 |
| `MCP_WEB_ALLOWED_HOSTS` | 网页读取允许的精确域名，逗号分隔。不加协议、端口、通配符或路径。国际化域名使用 ASCII 编码 |
| `MCP_DOCUMENT_ROOT`、`MCP_DOCUMENT_DIR` | 前者为服务器进程可读的专用根目录，后者只用于 Compose 只读挂载的宿主机路径 |
| `MCP_CONTENT_CURSOR_KEY` | 网页和文档续读游标签名密钥。未设置时随机生成，仅在当前进程有效 |
| `MCP_MAX_OUTBOUND_BYTES` | HTTP 映射和网页读取每跳的 URL（含查询串）、映射的业务请求头与 JSON 正文累计上限，默认 1048576 字节 |
| `MCP_DEFAULT_TIMEOUT_MS` | 登记时未填写超时时使用，默认 10000，范围 1–300000。已有工具沿用数据库中的值 |
| `MCP_DRAIN_MS` | 内建服务收到停服信号后的摘流等待时间，默认 1000 毫秒，范围 0–60000。设为 0 时跳过等待 |
| `MCP_STOP_GRACE_PERIOD` | Compose 停服宽限上限，默认 380s，给摘流、在途调用和清理留出时间。请求处理结束后即可退出 |
| `MCP_MAX_RESPONSE_BYTES` | 管理列表、批量校验、完整 MCP 成功响应、发现预览和上游响应的大小上限，默认 1048576 字节。请求和 YAML 各限 1 MiB，单项工具声明限 64 KiB |

`/healthz` 检查进程，`/readyz` 检查注册库是否可读。上游单点故障不会让整个网关退出服务。网关以 `X-Request-ID` 关联请求日志，记录方法、工具名、状态、失败类别和耗时。默认不打印业务参数和响应正文。挂载到其他 ASGI 服务时，还需检查宿主访问日志和反向代理日志的脱敏策略。

批量预检和发现并发检查各本地处理器的部署条件，每项最多等待 1 秒。真实调用从查库结束起计时，部署检查占用该工具的 `timeout_ms`。登记日志按[管理接口第 2.5 节](docs/guides/ADMIN.md#25-登记结果日志)记录新增、更新、跳过和失败数量。CLI 将统计写入标准错误流，标准输出保留原有 JSON。

**停服顺序**　使用 `kora-mcp serve` 启动时，收到 SIGTERM 或首次 SIGINT 后立即让 `/readyz` 和新业务请求返回 503，`/healthz` 在摘流等待期间仍返回 200。等待结束后关闭监听，等在途调用结束再关闭数据库连接池。按实际探针间隔与负载均衡生效时间配置等待窗口。自定义 ASGI 宿主需在关闭监听前设置 `app.state.draining = True` 并自行安排等待。

### 分层运行测试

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

管理页另有[独立浏览器测试](tests/integration/ui/admin.test.cjs)。在可加载 `playwright-core` 的 Node.js 环境中运行 `CHROME_PATH='/path/to/chrome' node --test tests/integration/ui/*.test.cjs`。页面和模拟接口均由本机样本提供，覆盖[服务器接入、授权回调和发布](tests/integration/ui/servers.test.cjs)、并发启停、跨组确认、输入保真、重名候选、发现分页、OpenAPI 选择性导入和数据库目录，无需启动网关或数据库。

**范围**　当前仅面向本机和受控内网。第三期支持 OpenAPI 3.0/3.1 子集与 PostgreSQL 参数化只读查询。独立认证鉴权、多客户端隔离、在线调试和统计安排在第四期。

## 6. 开发目录

项目沿用 Kora 的 `src/` 布局。四个 Python 包一起安装、一起发布，网关只需启动一个进程。

| 目录 | 代码放在哪里 |
| --- | --- |
| [src/kora_mcp](src/kora_mcp) | `core/` 管配置和协议数据，`local/` 管插件，`tools/` 放内置工具，`adapters/` 负责调用，`openapi/` 转换接口声明 |
| [src/kora_mcp_server](src/kora_mcp_server) | `app.py` 组装服务，`api/` 处理 MCP、Agent、管理请求和页面资源，`workers.py` 运行上游发现任务 |
| [src/kora_mcp_store](src/kora_mcp_store) | PostgreSQL 注册库、工具查询与发布、批量导入、上游任务持久化。运行时迁移随包放在 [migrations/](src/kora_mcp_store/migrations) |
| [src/kora_mcp_cli](src/kora_mcp_cli) | 统一命令行，包含启动、自检、数据库初始化、登记和凭据维护 |
| [deploy](deploy) | Dockerfile、Compose、可选文档挂载与独立运维 SQL |
| [tests](tests) | `unit/` 按模块拆分，`integration/` 包含 API、PostgreSQL 和浏览器测试，`support/` 放共享辅助代码 |
| [examples](examples) | 可导入配置、Kora 客户端和示例上游 |
| [docs](docs) | 总体需求和架构、版本文档、`guides/` 操作指南、`api/` 接口契约和 `assets/` 截图 |

开发环境从项目根目录安装。可编辑安装会直接加载 `src/` 中的 Python 代码。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/kora-mcp --help
.venv/bin/ruff check src tests
```

新增内置工具时，在 [tools/](src/kora_mcp/tools) 实现并用 `@tool` 声明，加入[内置加载清单](src/kora_mcp/tools/__init__.py)，在 [tests/unit/tools/](tests/unit/tools) 增加用例。需要随示例部署时同步更新 [local.yaml](examples/local.yaml)。外部插件从 `kora_mcp.local` 导入 `tool` 和 `json_result`。

### 旧部署升级

先在目标虚拟环境中安装新包，再切换启动命令。`python -m kora_mcp_cli` 与 `kora-mcp` 使用同一入口。

| 原命令 | 安装后的命令 |
| --- | --- |
| `python server.py` 或 `python -m gateway` | `kora-mcp serve` |
| `python check.py` 或 `python -m gateway.check` | `kora-mcp check`，批查使用 `--ids` |
| `python -m gateway.cli <子命令>` | `kora-mcp <子命令>` |
| `docker compose up -d --build` | `docker compose --env-file .env -f deploy/compose.yaml up -d --build` |

[src/gateway](src/gateway) 只保留现有启动器和本地插件使用的少量导入路径。新增代码直接引用四个正式包。容器升级沿用原 Compose 项目名和卷，若曾用 `-p` 指定名称，请继续带上相同的 `-p` 参数。
