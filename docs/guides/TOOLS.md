# 编写、登记与发布工具

从工具实际运行的位置选择接入方式。网关统一公开工具名、说明和参数。每种来源如何解释参数、如何执行请求、能看到哪些数据，由该来源的实现和部署配置决定。

| 已有资源 | 选择 | 运维前提 |
| --- | --- | --- |
| Python 函数 | [本地处理器](#编写本地工具) | 所有执行进程安装同一可信包，处理器声明和登记的输入结构一致 |
| 已经提供 MCP 的服务 | [托管 MCP 服务器](UPSTREAM.md#2-在管理页接入) | HTTPS、Streamable HTTP、主认证和出站策略。代理凭据可作为附加请求头 |
| HTTP JSON 接口 | [HTTP 映射](#接入-http-api) | 部署方固定地址和凭据引用，工具只配置路径、方法和字段映射 |
| OpenAPI 文档 | [选择操作](#从-openapi-选择操作) | 先登记 HTTP 来源，导入生成可审核的 HTTP 工具 |
| PostgreSQL 表 | [只读查询](#接入只读-postgresql) | 独立只读角色与部署方批准的表、列、筛选项和查询限制 |

命令从项目根目录运行。CLI 直接登记本地、HTTP 和数据库工具时，需设置运行账户的 `MCP_DATABASE_URL`，使用与网关一致的模块和来源配置。托管 MCP 接入通过管理 API，可使用管理页或 `kora-mcp connect`，无需向接入人员提供数据库密码。

## 文件加载与托管发布

[本地示例配置](../../examples/local.yaml) 显式启用 `calculator`、`get_current_time`、`convert_timezone` 和 `date_calculate`。新增工具应先核对参数说明、超时及副作用。组和工具都启用后才对外生效。

### 通过远程 MCP 接入网页搜索

需要搜索时，可在「MCP 服务器 → 自定义 MCP」接入[远程搜索服务](UPSTREAM.md#远程网页搜索)，发现后选择工具发布。升级旧实例时，移除启动 YAML 中绑定 `web.search` 的本地声明，再核对并删除旧登记。网关不会按名称批量删除已有工具。

### 启用网页读取和文档解析

示例同时登记 `web_fetch` 和 `parse_document`，这两项默认停用。已有实例升级时先更新依赖或重建镜像，再使用上述示例作为 `MCP_CONFIG_FILE` 重启，只补缺项。使用自有配置文件的实例也可以运行 `.venv/bin/kora-mcp discover`，该命令新增的组和工具都需手动启用。无需修改数据库结构。

1. 仅配置需要的工具。Python 进程通过环境变量读取配置，Compose 通过项目目录下的 `.env` 传入。不要把密钥写入 YAML 工具声明或提供给 Agent。
2. 启动网关，在 `/admin/` 中确认分组已启用，再打开对应的工具开关。未配置的工具在批量校验中返回 `TOOL_UNAVAILABLE`，不影响其他工具。预检不会连接网页或读取具体文档。
3. 从工具列表复制需要启用的工具 UUID，用 `.venv/bin/kora-mcp check --ids "$TOOL_ID"` 校验。多个 UUID 用空格分隔。

| 工具与分组 | 部署配置 | 调用示例中的 arguments |
| --- | --- | --- |
| `web_fetch` · `web` | 设置 `MCP_WEB_ALLOWED_HOSTS=example.com,docs.python.org`。按实际需求列出精确域名，仅 HTTPS 443。远程搜索返回的网址仍须符合本地访问规则 | `{"url":"https://example.com/","format":"markdown","max_chars":100}` |
| `parse_document` · `documents` | Linux 或 macOS 上设置 `MCP_DOCUMENT_ROOT` 为专用可读目录的绝对路径。按下文配置容器挂载 | `{"document_ref":"reports/annual.pdf","page":2}` |

**容器文档目录**　先在宿主机创建专用目录，保证容器用户 UID 10001 可以读取。在 `.env` 设置 `MCP_DOCUMENT_DIR` 为该目录的绝对路径。启用[只读挂载配置](../../deploy/compose.documents.yaml)，容器内部使用 `/data/documents`。默认的 Compose 配置不会挂载宿主机文档。

```bash
docker compose --env-file .env -f deploy/compose.yaml -f deploy/compose.documents.yaml up -d --build
```

当前实例内所有能调用该工具的客户端共享同一文档范围。只放入允许共享的材料，勿挂载项目根目录、用户主目录或密钥目录。工具不接收绝对路径、外部链接或任意文件上传，不执行公式和宏。仅有图像的 PDF 页需先做 OCR。

**长内容续读**　`web_fetch` 与 `parse_document` 每次默认返回 8000 个字符。若 `truncated=true`，保留原始参数，把 `next_cursor` 作为下次的 `cursor`。续读需保持公开工具名和选区一致。切换别名、资料发生变化或使用升级前签发的游标时，请从头读取。多副本或跨重启续读需配置一致的随机 `MCP_CONTENT_CURSOR_KEY`，建议用 `python3 -c 'import secrets; print(secrets.token_hex(32))'` 生成并单独保存。未设置时仅当前进程的游标有效。完整字段与错误码见 [MCP 工具契约第 3.1 节](MCP.md)。

### 维护已登记的工具

管理页默认使用[可视化表单](ADMIN.md)。本地工具通过代码发现或部署配置登记。登记后执行函数固定，表单只读展示输入参数，可调整分组、描述、超时与启停状态。「新增工具」用于登记 HTTP API、PostgreSQL 只读查询和存量 MCP 来源的工具。新远程 MCP 请在「MCP 服务器」完成授权、发现和发布。切换到「高级 JSON」可编辑嵌套约束，切回表单不会提交。最后点「保存配置」才写入注册库。

| 操作 | 生效规则 |
| --- | --- |
| 设置 `MCP_CONFIG_FILE` 后启动 | 检查文件结构，跳过已登记的名称，仅校验和插入缺失项。已关闭的工具重启后仍然关闭。未指定文件时不自动写库 |
| 在 `/admin/` 保存单条记录 | 新增不覆盖同名记录。更新使用 ETag 防止覆盖其他人的修改。提交后下一次校验、发现和调用读取新值 |
| 在后台导入 YAML | 先预览新增、更新和跳过数量，再确认写入。默认遇到冲突整批回滚，勾选更新才会替换已有配置 |
| 通过命令行导入 | 同一事务写入组、来源和工具。文件中没有列出的记录保持原样 |
| 发现预装的本地函数 | 仅新增已声明的组和工具，均默认停用。保留已有配置和开关，列出声明差异 |

工具声明由 Python 代码维护时，先查看自动发现的清单，确认后再补录。

```bash
.venv/bin/kora-mcp discover --dry-run
.venv/bin/kora-mcp discover
```

工具声明由 YAML 维护时，使用下面这组命令。两组命令按场景选用，先发现再导入同名样例可能因开关或描述不同发生冲突。

```bash
.venv/bin/kora-mcp import examples/local.yaml --dry-run
.venv/bin/kora-mcp import examples/local.yaml
```

需要覆盖时先检查预览中的 `will_enable` 和 `affected_tools`，再将返回的 `preview_token` 原样用于第二条命令。文件正文、操作或相关记录发生变化后，旧确认失效，需重新预览。工具跨组时，网关同时核对原分组和目标分组。若原分组在预览后被紧急停用，旧预览提交返回 412，重新预览时会提示哪些工具将恢复。后台也会提示影响范围，管理 API 条件头见[导入及来源写入](ADMIN.md)。这些条件只保护本次写入，工具始终只有一条当前定义。

```bash
.venv/bin/kora-mcp import examples/local.yaml --update --dry-run
.venv/bin/kora-mcp import examples/local.yaml --update --preview-token '<preview_token>'
```

YAML 文件中表示编码、时间片段或枚举文本时，建议给 `"0010"`、`"1:20"`、`"on"` 等值加引号。部署配置的 YAML 加载器可能把未加引号的值解析成整数或布尔值，OpenAPI 的 YAML 加载器则将这些写法保留为文本。

## 编写本地工具

假设工具代码放在网关与 CLI 均可导入的 Python 模块 `company_tools.orders`。`handler` 是进程内定位函数的标识，`name` 是客户端使用的公开名。远程工具在「MCP 服务器」中选择上游工具，无需填写本地处理器。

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

在 CLI 和所有网关进程设置相同的模块清单。以下命令先预览，再补录缺失项。已有工具保留当前配置。安装或更换插件后重启执行进程，新工具启用前请在管理页核对处理器、参数、分组和超时。

```bash
export MCP_TOOL_MODULES=company_tools.orders
.venv/bin/kora-mcp discover --dry-run
.venv/bin/kora-mcp discover
```

传入 `{"amount":"123456789.12345678900","quantity":2}`，工具返回的 JSON 文本为 `{"amount":"123456789.12345678900","quantity":2}`。客户端用默认 JSON 解析器也能读到完整金额。计算时可用 `Decimal(data["amount"])` 或 Java 的 `new BigDecimal(amount)`。

输入参数用 `Field(description=...)` 写明含义、单位或示例。返回字段可以通过 `@tool(output_schema=...)` 声明。发现命令生成的草稿会包含这些描述，登记后管理页、批量预检和 MCP 发现都能看到。已有记录需按上面的更新流程同步，保留现场开关和自定义配置。

没有业务数据的操作可以省略 `output_schema`，成功时返回 `json_result({})`，失败时抛出 `ToolError`。调用方先处理 HTTP 和 JSON-RPC 错误，再检查 `result.isError`。若声明了必返字段，成功结果必须含有这些键。

已有 JSON 文本可直接返回。手写 JSON 时，任何层级的小数及科学计数法数值都要加引号。远程 HTTP 或 MCP 服务也应直接返回金额字符串，在 `output_schema` 中将该字段声明为 `type: string`。网关按声明校验，无需根据字段名猜测类型。

网关将原文放进 `content[0].text`，客户端解析一次即可。显式声明其他返回类型会导致注册失败。实际返回字典、列表、数字、字节串或无效 JSON 文本会得到 `OUTPUT_INVALID`。工具执行失败时用 `ToolError` 报错，详见[结果与错误](MCP.md)。

扩展本地工具时，在 CLI 和所有网关实例安装相同的可信 Python 包，并配置 `MCP_TOOL_MODULES`，例如 `company_tools.orders,company_tools.shipping`。加载只识别已声明的函数。登记时输入 Schema 必须与处理器一致。处理器声明 `side_effects=True` 时，任何别名都必须保留这个标记。实际业务参数由工具校验。声明输出 Schema 后，返回文本解析出的对象也必须符合声明。处理器已移除或输入声明失效时，仍可在管理页单独停用原工具，停用时不能同时修改其他内容。每进程有 8 个本地执行线程和 8 个独立的结果处理线程。相关线程繁忙时返回 `TOOL_UNAVAILABLE`，超时不返回迟到的成功结果。同步函数可能继续运行直至自行退出，期间仍占用名额。网关只执行声明为只读的工具。

管理页启停工具会调用 `PATCH /admin/v1/tools/{id}`，正文只提交 `enabled`。自建管理客户端应使用列表中已核对的 `etag`，HTTP、MCP 和数据库工具必须把同一行的 `source_etag` 放入 `If-Source-Match`。完整 PUT 和跨组预览也要提交该头。遇到 412 请刷新并核对，不能自动换用新条件重试。单项 PUT 和 PATCH 都不接受 `dry_run` 等查询参数。跨组修改现有工具前需调用 `POST /admin/v1/tools/{id}/move-preview`，确认后随 PUT 提交 `X-Move-Token`。漏发确认返回 428，预览失效返回 412。详细流程见[管理接口](ADMIN.md)。

## 接入 HTTP API

使用 HTTP 适配器时，按来源固定服务地址，在工具上配置请求方法、相对路径和参数映射。下例需要网关和示例上游共享宿主机网络空间。在容器里，`127.0.0.1` 指向当前容器。

下面通过 [示例上游](../../examples/upstream.py) 验证普通 HTTP 订单查询。该进程的匿名 MCP 演示端点不满足 1.5.0 的上游接入要求。

```bash
.venv/bin/python examples/upstream.py
```

在已配置 `MCP_DATABASE_URL` 的网关终端设置允许的来源，导入 [远程声明](../../examples/remote.yaml)，然后启动或重启网关。

```bash
export MCP_SOURCE_REFS=ORDERS_URL
export ORDERS_URL=http://127.0.0.1:18766
.venv/bin/kora-mcp import examples/remote.yaml
.venv/bin/kora-mcp serve
```

在管理页核对并启用 `query_order`，用 `{"order_id":"A100"}` 验证。远程 MCP 请按[上游 MCP 操作指南](UPSTREAM.md)配置受信 HTTPS 目标，测试连接并确认登记后，再单独启用工具。

**带凭据的 HTTP API**　部署者需为具体的来源键固定协议、端点引用和令牌引用。以下配置要求 `ORDERS_URL` 指向有效的 HTTPS 地址，令牌由部署环境注入 `ORDERS_TOKEN`。在 CLI 和网关中使用同一份绑定，来源配置中填 `secret_ref: env:ORDERS_TOKEN`。请勿将实际令牌写入 YAML。

```bash
export MCP_SOURCE_BINDINGS='{"orders_api":{"kind":"http","endpoint_ref":"env:ORDERS_URL","secret_ref":"env:ORDERS_TOKEN"}}'
```

旧的 `MCP_SOURCE_REFS` 只允许无凭据地址。绑定不匹配、凭据缺失或凭据经明文 HTTP 发送的配置都会被拒绝。修改已登记来源前，请核对受影响的已启用工具。来源列表的 `etag` 贯穿管理页的首次预览、翻页、改名和保存。来源改变需刷新核对。撤销带凭据的来源后，工具登记、启用和会重新开放该工具的分组变更均被拒绝。停用仍可进行。上游 MCP 支持结构化和文本结果，不透传图片等内容。投影后的业务结果或发现元数据中若包含本次上游令牌原文，网关会拒绝返回。仍应在上游关闭密钥回显，并为 HTTP 工具设置 `response_fields`，只向客户端返回所需字段。

## 从 OpenAPI 选择操作

在「来源」打开 `orders_api` 的「导入 OpenAPI」，选取 [订单示例](../../examples/orders.openapi.json) 并指定已创建的分组 `orders`。选择 `GET /orders/{order_id}`，核对路径、查询参数、`X-Locale` 和响应字段。若已通过 `remote.yaml` 创建同名工具，可输入另一个名称，再预览并确认。示例上游只实现查询，请保留 POST 操作为未选中。

每次只保存确认的操作，默认停用。更新已有工具也会将其置为停用，确认前请核对影响。文档中的服务地址和认证配置不会用于调用，实际请求始终使用已登记的 HTTP 来源。支持的文档范围和管理 API 见[管理接口](ADMIN.md)。

## 接入只读 PostgreSQL

为业务库准备单独的只读账户，按[数据库设计](DATABASE.md)授予需要的列权限。通过部署环境向网关和 CLI 注入 `INVENTORY_DSN`，指定 `host`、`dbname`、`user` 及业务库自身的连接凭据。注册库继续使用 `MCP_DATABASE_URL`。下例假定业务表为 `public.inventory(sku, warehouse, quantity)`。

```bash
export MCP_DATABASE_BINDINGS='{"inventory_db":{"endpoint_ref":"env:INVENTORY_DSN","max_rows":100,"timeout_ms":3000,"queries":{"inventory_by_sku":{"schema":"public","table":"inventory","columns":["sku","warehouse","quantity"],"filters":["sku"]}}}}'
.venv/bin/kora-mcp import examples/database.yaml --dry-run
.venv/bin/kora-mcp import examples/database.yaml
```

使用相同环境启动或重启网关。Compose 已传入上述两个变量，使用其他连接变量名时同步补充服务环境。打开「来源 → inventory_db → 查询目录」检查字段是否可用。可以从目录生成工具草稿，也可以直接核对并启用[示例工具](../../examples/database.yaml)。示例将实际行数限制为 2。Agent 仅提交 `{"sku":"A"}`，不提交 SQL、表名或连接信息。

**精确小数。** PostgreSQL 的 `numeric` / `decimal` 列使用十进制字符串传入和返回。例如把筛选参数 `amount` 声明为 `{"type":"string"}`，调用时传 `{"amount":"1234567890.123456789"}`。客户端从原始文本生成参数。先转为浮点数再转字符串会丢失精度。整数和布尔列仍用 `integer` 和 `boolean`。查询目录不接受 `real` 或 `double precision` 列。

**升级已有数据库工具。** 完成注册库的[分组索引升级](DATABASE.md)后，查询确认摘要保存在现有字段中。缺少摘要的旧工具会暂停对 Agent 提供，开关原值保留。在管理页打开工具，核对表、列、筛选条件和限制，将旧的小数筛选 `number` 改为 `string`，完整保存。也可修改 YAML 后用 `--update --dry-run` 预览，再用 `--update --preview-token` 确认。启动补缺不会覆盖已有工具。部署者调整查询范围时，同样需要重新核对受影响的工具。详见[数据库接入与确认](ADMIN.md)。
