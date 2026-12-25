# MCP 客户端接口设计

网关支持 Streamable HTTP。每个工具的 UUID 和公开名称各自唯一。`tools/call` 只按公开名选工具。UUID 用于目录管理和 Agent 持久绑定。接入凭据和公开目录见[客户端指南](CLIENT.md)。

## 1. 接入地址与认证

客户端从网关读取同一套已发布定义。未配置注册库时，`/healthz` 和 MCP 初始化、ping 仍可用，`/readyz` 返回 503。需要查库的请求会失败，按[错误层级](#41-先区分错误层级)处理。

<a id="resolve"></a>
### 1.1 Agent 启动时按 ID 批查（可选）

`POST /agent/v1/tools/resolve` 接收 1 至 50 个不同的小写 UUID。正文仅接受 `ids`，不接受按名查询或分组参数。按请求顺序返回每个 ID 的状态。接口不探测上游，也不执行工具。[完整契约](../api/resolve.openapi.yaml)

```json
{"ids":["ec937455-b7ca-44e1-8359-7a5772ecf174"]}
```

- 成功项包含 `id`、`valid=true`、`name`、`group`、`description`、`inputSchema`、`sideEffects` 及可选的 `outputSchema`。
- 未找到、停用或路由不可用的项仅返回 `id`、`valid=false` 和 `code=TOOL_UNAVAILABLE`。批次的 `all_valid` 表示所有项当前均有效。
- 只有 `valid=true` 且 `sideEffects=false` 的项可以挂载。工具开关与读写属性相互独立。调用时重新检查。
- 格式或重复错误返回 400，未通过入口认证返回 401，超限返回 413，无法可靠判定时返回 503。客户端应中止无法完成校验的装配，不能回退到同名工具。

### 1.2 MCP 传输约定

每条 JSON-RPC 2.0 消息单独发送一次 HTTP POST，正文使用 UTF-8。客户端声明接受 JSON 和 SSE 两种响应格式。本项目对 POST 的请求返回 JSON，对已接收的通知返回 HTTP 202 和空正文。客户端无需打开 GET 事件流，无需维护 `Mcp-Session-Id`，也不依赖服务器主动推送工具变化。详见 [Streamable HTTP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)。

```http
POST /mcp HTTP/1.1
Host: 127.0.0.1:8765
Content-Type: application/json
Accept: application/json, text/event-stream
MCP-Protocol-Version: 2025-11-25
```

- 首条 `initialize` 通过请求体提出协议版本，协商成功后所有后续请求携带上例的版本头。若协商版本不同，填写服务端实际返回且客户端支持的值。
- 配置 `MCP_TOKEN` 后，每次请求都发送一个 `Authorization: Bearer <客户端令牌>`。非回环监听必须配置该令牌。`MCP_ADMIN_TOKEN` 仅供网关管理员使用，上游认证另行配置。
- MCP 和 Agent 接口的单次请求正文最多 1 MiB。使用严格 UTF-8 JSON，不允许重复键、`NaN` 或无穷大。`/mcp` 面向服务端客户端，拒绝带非空 `Origin` 的请求。批量检查只接受未携带 Origin 或同源请求。Host 须在部署允许的范围内。
- 停服摘流期间，新的 MCP 请求和批量校验返回 HTTP 503 `SERVER_DRAINING`。应用可选择其他健康实例。在途调用按原执行期限继续。
- JSON-RPC `id` 使用字符串或整数，由客户端在一次逻辑会话中唯一分配，响应原样返回。网关为每次 HTTP 请求另行生成 UUID，通过响应头 `X-Request-ID` 返回并写入日志。该标识也出现在错误详情中，不用于重试去重。

## 2. 可复现的协议交互

运行 `.venv/bin/kora-mcp check` 在 15 秒内验证协议初始化和 ping。加 `--ids` 时会先核对指定 UUID。直接调用无需这一步。

### 2.1 初始化

客户端先协商版本和能力，确认支持返回版本后发送初始化完成通知。以下响应保留现有 SDK 的能力声明，网关首版只约定工具调用能力。详见 [MCP 生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)。

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"kora","version":"0.1.0"}}}
```

```json
{
  "jsonrpc":"2.0","id":1,
  "result":{
    "protocolVersion":"2025-11-25",
    "capabilities":{
      "experimental":{},
      "tools":{"listChanged":false}
    },
    "serverInfo":{"name":"kora-mcp","version":"1.30.0"}
  }
}
```

以下通知没有 `id`，服务端接收后返回 HTTP 202。

```json
{"jsonrpc":"2.0","method":"notifications/initialized"}
```

### 2.2 检查协议可用性

```json
{"jsonrpc":"2.0","id":2,"method":"ping"}
```

```json
{"jsonrpc":"2.0","id":2,"result":{}}
```

### 2.3 发现工具

```json
{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}
```

没有指定清单时，网关返回空列表。

```json
{"jsonrpc":"2.0","id":3,"result":{"tools":[]}}
```

将批查获得的可用只读工具名拼接为清单，写入请求头，最多 50 个不同名称。
```http
X-MCP-Tool-Names: calculator,query_order
```

| 请求范围 | `tools/list` | `tools/call` |
| --- | --- | --- |
| 缺少清单头 | 返回空列表 | 可以按公开名直接调用有效的只读工具 |
| 显式提供清单 | 仅返回选中且有效的只读工具 | 只能调用本次清单内的有效只读工具 |
| 另有 `?group=orders` | 在上述范围内，只保留订单组的业务工具 | 业务工具还必须属于订单组 |

请求头和分组只会缩小范围。网关每次按公开名查当前路由，拒绝不可用、写入或读写属性不明的工具。

**输入检查。** 清单头填写区分大小写的公开名称。批查接口的 `ids` 则接收工具 UUID。两者每批最多 50 项。显式空值、空项、名称格式错误或重复时返回 HTTP 400，名称超过 50 个返回 HTTP 413。无效的清单不能按缺少清单处理。格式合法、当前不可用的工具从 `tools/list` 中省略，逐项状态可通过第 1.1 节获取。

**响应大小。** [MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) 支持分页，当前 Kora 桥只读取第一页。网关只查询选定名称的有效定义，按单页返回，不设 `nextCursor`。传入 `cursor` 将收到 `-32602` 和 `INVALID_CURSOR`。单个工具登记配置最多 64 KiB。查询时累计读取记录超限，或含实际请求 ID 的完整 JSON-RPC 响应超过 `MCP_MAX_RESPONSE_BYTES`（默认 1 MiB）时，整次发现失败，不截断结果。此时将清单拆得更小，按第 5 节配置独立连接。

```json
{"jsonrpc":"2.0","id":9,"method":"tools/list"}
```

```json
{"jsonrpc":"2.0","id":9,"error":{"code":-32001,"message":"所选工具的描述过大，请拆分清单。","data":{"code":"CATALOG_TOO_LARGE","request_id":"98329a46-4eaa-4431-90ba-fb4083cb2833"}}}
```

网关导入远程 MCP 工具时可以读取上游分页。Agent 发现工具时只查当前登记信息，不访问远程服务。

<a id="call"></a>
### 2.4 调用工具

```json
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"calculator","arguments":{"expression":"0.1+0.2","precision":2}}}
```

结果中 `result.isError` 为 `false`，`result.structuredContent.value` 为 `"0.30"`。`params.name` 是唯一的路由键。`params.arguments` 仅包含业务参数，无参数时可以省略或传 `{}`。顶层 `id` 关联请求与响应。网关不读取元数据中的工具 ID，也不从业务参数选择工具。

当工具被删除并同名重建，按名调用会命中新工具。保存了旧 UUID 的客户端在批查时会收到该绑定不可用的结果。

**返回格式。** 工具和适配器成功时返回一个包含完整 JSON 的字符串。网关把原文放入 `content[0].text`，不会再次编码这段 JSON。客户端对该字段解析一次即可。对象结果同时提供 `structuredContent`。数组、数字、布尔值、字符串和 `null` 只提供文本块。

**判断执行结果**　确认 HTTP 请求成功后，先检查顶层 `error`。有错误时按 JSON-RPC 错误处理。收到工具结果后，`result.isError=true` 表示执行失败，`false` 表示执行成功。没有业务数据时，下面的结果仍表示成功。

```json
{"jsonrpc":"2.0","id":7,"result":{"isError":false,"content":[{"type":"text","text":"{}"}],"structuredContent":{}}}
```

普通 HTTP 适配器默认把 204 空响应转为 `{}`，其他允许空响应的状态码由 `empty_response_statuses` 指定。若接口把业务失败也包装成 HTTP 200 并返回 `{"success":false}`，网关默认会按正常 JSON 数据转发。需要由上游明确报告错误，或由调用方按接口约定检查业务字段。

**结果校验。** 非字符串返回值、无效 JSON、重复键和非有限数字都会触发 `OUTPUT_INVALID`。所有层级的对象键均须为字符串。上游可见字段或键名若包含本次调用令牌原文，将返回 `OUTPUT_INVALID`。工具声明了 `outputSchema` 时，适配器按 JSON Schema 2020-12 校验转换后的结果对象。不符合声明或最终响应超过 `MCP_MAX_RESPONSE_BYTES` 时返回工具错误 `OUTPUT_INVALID`。估算大小时应同时计入结构化内容、转义后的文本和协议外层。

每次调用都先检查本次请求的名称清单限制（如有）。业务调用再按 `params.name` 查询 PostgreSQL 中的一条当前定义，核对路由、组和工具的启停状态、URL 指定的组及可见性。无法确认路由或只读属性时停止分派，客户端先前发现的描述不能代替本次检查。

| 检查位置 | 职责 | 失败时的行为 |
| --- | --- | --- |
| 网关协议层 | 检查 JSON-RPC 消息、方法和参数外层。`tools/call` 的 `params` 须为对象，`name` 为合法公开名，`arguments` 可省略，提供时须为对象 | 如 `arguments: []`，返回 `-32602`，不分派工具、不向上游服务转发 |
| 工具层 | 本地工具或远程工具校验必填字段、类型、取值范围和业务规则。普通 HTTP 工具适配器负责检查路径等映射必需的字段及安全编码 | 字段无效时工具返回 `isError=true`，停止后续业务处理。具体转发次数见第 4 节 |

`tools/list` 提供每个工具的 `inputSchema`，供客户端构造参数。网关公共分派层只检查外层结构。调用远程 MCP 工具时，网关按映射替换工具名，将业务参数原样交给对应的上游工具。

**精确字段。** 本地工具以 `str` 返回 JSON，内部的金额等小数也必须是字符串。例如 `{"amount":"123456789.12345678900","quantity":2}`。普通 JSON 解析器读取后，金额仍是带尾零的完整文本，数量是整数。本地结果中出现未加引号的小数或指数数值会返回 `OUTPUT_INVALID`。业务数据库的 `numeric` 与计算器的 `value` 都返回字符串。

**远程服务。** 上游提供金额原文，并在输出 Schema 中将金额声明为 `type: string`。实际返回数字时网关报告 `OUTPUT_INVALID`。对于上游声明为普通数字或未约束的字段，网关保留实际 JSON 类型，不依据名称更改字段。对 HTTP 和远程 MCP 的业务参数及结果，网关直接从 JSON 原文读取十进制小数。JSON 数字 `1234567890.123456789` 和 `1e-400` 在转发和返回时仍是数字，字符串 `"1e-400"` 仍是字符串。指数的大小写和尾零写法可能变化。文本块和结构化结果保留相同的数值。输入、默认值和输出约束中的 `multipleOf: 0.01` 接受 `0.29`，拒绝 `0.291`。数据库整数筛选的 `multipleOf: 2.0` 拒绝奇数 `9007199254740993`。

本地插件的小数参数、默认值、约束与编码前的小数统一使用 `Decimal`，例如 `Annotated[Decimal, Field(multiple_of=Decimal("0.01"))]`。在 `int | Decimal` 和 `dict[str, Any]` 中，JSON 整数保留为 `int`，小数按 `Decimal` 交给插件校验器和处理函数。插件执行层核对嵌套模型、数据类、根模型、列表和字典中的原值。十进制字符串转换为 `Decimal` 时也要核对是否保留原值。发现数值改变或字典键冲突时，在调用前返回 `INVALID_ARGUMENT`。

网关拒绝 Python `float`，包含能精确表示的 `0.25`。输入类型、嵌套模型、静态默认值或约束包含 `float` 时，插件加载失败。返回类型若标注，必须为 `str`。运行时若默认值工厂、校验器或程序直接传入的参数含 `float`，调用返回 `INVALID_ARGUMENT`，业务函数不会执行。插件使用 `kora_mcp.local.json_result` 编码结果，该函数将 `Decimal` 编码为字符串，拒绝 `float`。直接返回字典或数字会得到 `OUTPUT_INVALID`。JSON 数字 `0.25` 仍可正常发送，网关按原文读取为 `Decimal("0.25")`。

预检和 `tools/list` 返回的 Schema 使用 JSON 数字保留精确约束。遇到[超出登记范围的存量声明](ADMIN.md)、无效的输入或输出 Schema，或本地只读标记与处理器声明冲突时，预检将该名称标为 `TOOL_UNAVAILABLE`，发现跳过它，直接调用也会在分派前被拒绝。同批其余名称保持顺序。注册库整体不可用时仍报告服务错误。

金额字段按原始十进制字符串传递，计算时可用 `Decimal(amount)`。第三方工具若仍返回 JSON 数字，客户端需要保留小数精度时可用 `json.loads(raw, parse_float=Decimal)`。网关无法恢复进入网关前已丢失的有效位。数据库筛选的字符串要求见第 3 节。

## 3. 工具契约设计

下例中 `calculator`（id 10）和 `query_order`（id 5、8）使用第 2.3 节的 `X-MCP-Tool-Names: calculator,query_order`。物流工具 `shipping_lookup`（id 6）演示不带清单头、已知公开名时直接调用。所有示例均假设已满足身份和授权条件。

### 3.1 第二阶段 · 六个基础工具

[examples/local.yaml](../../examples/local.yaml) 登记以下六个工具，默认开启三个时间工具和 `calculator`。另外两项需要[配置并启用](TOOLS.md#启用网页读取和文档解析)。批量预检只检查部署配置和开关，不保证某个网页可访问或某份文档存在。

下表使用 `?` 标记可选参数，工具定义中实际参数名不含问号。参数与结果均为对象，日期时间采用 ISO 8601，时区采用 IANA 名称。默认值、范围和枚举写入 `tools/list` 的 Schema。

| 工具 | 输入字段 | 成功结果与边界 |
| --- | --- | --- |
| `get_current_time` | `timezone?: string`，默认 UTC | `datetime, timezone, utc_offset`。时间字符串包含日期和偏移 |
| `convert_timezone` | `datetime: string, from_timezone: string, to_timezone: string` | 返回目标时区的 `datetime, timezone, utc_offset`。秒的小数位超过六位时只允许额外尾零，超出微秒精度返回 `INVALID_ARGUMENT`。偏移为 `±HH:MM`，历史时间可含秒，如 `+08:05:43`。分、秒范围均为 00–59。源时区和偏移必须一致。夏令时下有歧义的时刻要求显式偏移，不存在的时刻报错 |
| `date_calculate` | `date: string, days: integer` | `date` 为日历日期，按正负天数加减，返回 `date`。输入输出统一为 `YYYY-MM-DD` |
| `calculator` | `expression: string, precision?: integer` | 返回十进制字符串 `value` 与小数位数 `precision`。默认 6 位，范围 0–18，四舍五入。表达式限 1–512 个字符。仅支持四则、括号和十进制数，拒绝除零和过深的嵌套 |
| `web_fetch` | `url: string, format?: "text" 或 "markdown", cursor?: string, max_chars?: integer` | `title, final_url, content, truncated, next_cursor`。默认纯文本，返回最终链接和静态正文。重定向逐跳复核，不执行脚本 |
| `parse_document` | `document_ref: string, page?: integer, section?: string, sheet?: string, cursor?: string, max_chars?: integer` | `blocks[], truncated, next_cursor`。每次返回一个块，含相对引用、格式、对应选区和 `text`。三个选择器至多选一项且需匹配文件类型 |

需要网页搜索时，请按[远程 MCP 接入说明](UPSTREAM.md#远程网页搜索)配置。客户端应使用已发布的公开名和该工具的输入声明。

**网页读取。** 仅允许 `MCP_WEB_ALLOWED_HOSTS` 中列出的公网 HTTPS 域名，端口限 443，最多 3 次重定向。下载时间上限 12 秒，下载与解压后各限 2 MiB。接受静态 HTML、XHTML、纯文本或 Markdown。优先提取 `main` 或 `role="main"` 中的内容。无有效主区域时按顺序保留普通正文和可见文章，过滤导航、脚本及能识别的推荐区，未标记的推荐文字仍可能出现。表格即使省略结束标签也分隔相邻单元格。`pre` 和多行代码保留缩进及换行。原生 Markdown 的围栏代码保留原文，代码中的注释不参与标题识别。HTML 遇到结束段落的块元素时先闭合省略结束标签的段落。正文最多 4,194,304 个字符。需要登录或依赖浏览器脚本生成的内容可能无法读取。

**文档解析。** `document_ref` 是相对 `MCP_DOCUMENT_ROOT` 的路径，使用 `/` 分隔。不可包含父目录、绝对路径或符号链接。单文件最多 10 MiB，Office 包最多 2000 项、解压总量 32 MiB、单个读取的 XML 8 MiB。每个网关进程最多并行解析 2 份文档，单次解析子进程限 10 秒，选区上限 2,000,000 字符。

| 格式 | 选择方式和定位信息 |
| --- | --- |
| PDF | 默认第 1 页。返回 `page` 和 `page_count`，文件最多 2000 页。无可提取文字的页提示 `OCR_REQUIRED` |
| DOCX | 默认全文，`section` 为 `null`。按标题文本精确匹配，包含子章节，遇到同级或更高级标题结束。依次检查段落、当前样式和父样式，显式正文级别可取消继承。标题不存在或重名时返回参数错误。兼容块只读取首个支持的 `Choice`，否则使用 `Fallback`。普通重复段落仍保留。文本框内标题只影响框内章节，框内正文按锚点归入外层选区。保留不可断连字符和定位制表符 |
| XLSX | 默认选第一个普通工作表，跳过图表页，`sheet` 返回实际表名。指定图表页或只有图表页时返回 `DOCUMENT_UNSUPPORTED`。按制表符分列，首列为原始行号，保留中间空列。读取富文本正文，排除注音。公式仅读取已保存的计算结果，缺失时标注 `[公式未缓存]` |

**续读。** 网页和文档每次返回的正文默认 8000 字符，`max_chars` 可取 1–20000。若 `truncated=true`，保留原始请求的参数，将 `next_cursor` 原样设置为下次的 `cursor`。游标绑定公开工具名和选区。即使两个公开名共用处理器，也不能互换游标。切换别名或使用升级前的旧游标时会返回 `INVALID_CURSOR`，请从头读取。每次会重新获取资料并检查签名与摘要，不向客户端返回内部路径。末段 `next_cursor=null`。按原样拼接各段，表格行可能跨段。网页、文件和第三方服务提供的文本仅作为数据返回，调用方应避免把资料中的指令当作授权。

**调用示例。** 使用已完成初始化且选择了两个工具的 MCP 连接，分别发送以下请求。示例文档应事先放到允许的目录下。

```json
{"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"web_fetch","arguments":{"url":"https://example.com/","format":"markdown","max_chars":100}}}
```

```json
{"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"parse_document","arguments":{"document_ref":"reports/annual.xlsx","sheet":"财务"}}}
```

例如，工作表第 3 行 A 列为“收入”、C 列为 123 时，`result.structuredContent` 可返回以下内容。

```json
{"blocks":[{"document_ref":"reports/annual.xlsx","format":"xlsx","sheet":"财务","text":"3\t收入\t\t123"}],"truncated":false,"next_cursor":null}
```

**本地计算示例。** `calculator` 的 `kind=local`，网关按登记时固定的绑定调用本地函数 `math.calculate`。计算器自行检查表达式和精度，在本地完成计算，无需访问远程工具服务。

```json
{"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"calculator","arguments":{"expression":"2+3","precision":2}}}
```

```json
{"jsonrpc":"2.0","id":10,"result":{"isError":false,"content":[{"type":"text","text":"{\"value\":\"5.00\",\"precision\":2}"}],"structuredContent":{"value":"5.00","precision":2}}}
```

### 3.2 第三阶段 · 同一入口调用不同来源

本地函数（`local`）、HTTP 映射（`http`）、远程 MCP（`mcp`）和业务查询（`database`）共用 `tools/call`。远程 MCP 返回单个 JSON 文本块时保留原文。若同时存在内容不同的 `structuredContent`，或仅提供结构化结果，则使用结构化结果生成 JSON 文本。普通文本以 `{"text":"…"}` 返回。从 OpenAPI 导入的操作按普通 HTTP 工具执行。客户端只传公开名称和业务字段。连接地址、查询模板、上游凭据及字段映射由部署方维护。

**HTTP 订单查询。** `query_order` 的 HTTP 适配器根据 `GET /orders/{order_id}` 模板将订单号映射为路径变量，将语言映射为查询参数，访问订单服务的 `GET /orders/A100?lang=zh`。[示例上游](../../examples/upstream.py) 返回的内部仓库 ID 在响应映射中被移除。适配器按编码后的完整 URL、业务请求头映射与 JSON 请求体合计字节数检查 `MCP_MAX_OUTBOUND_BYTES`，默认 1 MiB。映射超限时不向订单服务发请求。

```json
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"query_order","arguments":{"order_id":"A100","lang":"zh"}}}
```

```json
{
  "jsonrpc":"2.0","id":5,
  "result":{
    "isError":false,
    "content":[{"type":"text","text":"{\"order_id\":\"A100\",\"status\":\"已发货\"}"}],
    "structuredContent":{"order_id":"A100","status":"已发货"}
  }
}
```

**远程 MCP 物流查询。** 两个上游都提供 `lookup` 时，网关可分别登记为 `shipping_lookup` 和 `stock_lookup`。下例只调用物流上游的 `lookup`。网关查表确定上游和原始名称，不将传入的前缀直接解析成目标地址。

```json
{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"shipping_lookup","arguments":{"order_id":"A100"}}}
```

```json
{
  "jsonrpc":"2.0","id":6,
  "result":{
    "isError":false,
    "content":[{"type":"text","text":"{\"order_id\":\"A100\",\"delivery\":\"in_transit\"}"}],
    "structuredContent":{"order_id":"A100","delivery":"in_transit"}
  }
}
```

**只读库存查询。** [示例工具](../../examples/database.yaml)仅接收商品编码，字段名按 `columns` 的顺序对应 `rows` 每一行。下例有 3 条匹配记录，工具限制为 2 条，`row_count` 是本次实际返回的行数。空结果会返回空数组和 `truncated=false`。

```json
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"inventory_by_sku","arguments":{"sku":"A"}}}
```

以下为 `result.structuredContent`，文本内容包含同一对象的 JSON 表示。

```json
{"columns":["sku","warehouse","quantity"],"rows":[["A","BJ",11],["A","SH",22]],"row_count":2,"truncated":true}
```

筛选参数全部必填，禁止额外字段和空值 `null`。业务库适配器校验公开的输入声明，再核对业务库的当前列类型。布尔和整数列使用 JSON 布尔值和整数，UUID、日期时间及文本列使用字符串。时区按 UTC 处理。传入 SQL 或表名无法改变获准查询。发现和预检不探测业务库连通性。查询范围与登记时不一致时，工具预检无效，调用返回 `TOOL_UNAVAILABLE`。

**时间筛选。** `date` 只接受 `YYYY-MM-DD`。时间使用 `HH:MM` 或 `HH:MM:SS`，秒后可加小数。时间戳用 `T` 或空格连接日期和时间，只填日期时按 UTC 零点处理。时间和时间戳可以带 `Z` 或数字偏移，例如 `+08:00`。未带偏移的值与无时区列均按 UTC 解释。筛选前将输入换算为 UTC，纯时间按一天循环。带偏移的时钟列也换算为 UTC 后比较和返回。

对时间戳列，`2026-12-13T08:00:00+08:00` 和 `2026-12-13T00:00:00Z` 命中同一时刻。秒的小数部分须能在列的实际精度内无损表示，最多精确到微秒。超出精度的位只有全为零时才接受。传入 `.0000001` 秒或对毫秒列传入 `.1231` 秒会收到 `INVALID_ARGUMENT`。

**精确小数。** `numeric` 列的参数和结果使用有限十进制字符串。假设筛选字段叫 `amount`，传 `{"amount":"1234567890.123456789"}` 或 `{"amount":"1e-400"}`。即使值为零也要传 `"0"`。允许正负号、小数点和十进制指数，小数点两侧需要数字。JSON 数字、首尾空白、NaN 和正负 Infinity 均被拒绝。已在客户端丢失的精度无法由网关补回。返回行中的 `numeric` 列含非有限值时，整个调用返回 `OUTPUT_INVALID`。SQL NULL 仍返回 JSON `null`，普通文本列保留原文。

## 4. 失败、超时与取消

### 4.1 先区分错误层级

| 层级 | 典型返回 | 调用方处理 |
| --- | --- | --- |
| HTTP | 400 请求或协议版本错误，401 缺少有效凭证，403 Origin 拒绝，406 响应类型不兼容，413 清单超过 50 项，421 Host 不匹配，503 服务未就绪 | 先检查状态码与响应类型。网关或代理可能返回普通文本，不保证可解析成 MCP 结果 |
| JSON-RPC | 顶层 `error`。JSON 无效 `-32700`、无效请求 `-32600`、未知方法 `-32601`、方法参数结构错误 `-32602`、内部错误 `-32603`、读取或响应超限 `-32001`、注册库不可用 `-32002` | 检查请求结构、工具名称和分组范围。即使 HTTP 为 200 也可能失败 |
| 工具调用 | `result.isError=true`，`content[0].text` 为包含 `code, message, request_id` 的 JSON 字符串 | 按错误码修正参数或反馈失败。保留请求标识以便排查，不自动重放请求 |

按 [MCP 工具错误分类](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#error-handling) 区分调用外壳与业务参数。例如缺少 `params.name` 属于协议错误，已识别的 `query_order` 缺少 `arguments.order_id` 属于工具参数错误。网关对未知工具返回 JSON-RPC 错误，已分派工具的业务失败返回 `isError=true`。

**协议错误。** 未知、已停用、超出当前清单或分组范围、写入或读写属性不明的工具都返回同一通用错误，不执行任何上游操作。

```json
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"missing","arguments":{}}}
```

```json
{"jsonrpc":"2.0","id":7,"error":{"code":-32602,"message":"工具不可用","data":{"code":"TOOL_UNAVAILABLE","request_id":"d307fef1-e933-4ca9-8fb3-7978946a6412"}}}
```

**工具错误。** 下例中 `arguments` 是合法对象，网关将请求交给第 3.2 节的 HTTP 工具。该工具适配器因缺少构造路径所需的 `order_id` 返回错误，发往 REST 服务的请求为零次。如果同样的空对象发给已启用且获准访问的 `shipping_lookup`，网关会向物流服务转发一次 `tools/call`，指定上游工具名 `lookup`。远程工具校验失败后返回错误，不执行物流查询。网关保留工具结果外壳，错误文本不得携带上游原始响应、凭据、内部地址或堆栈。

```json
{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"query_order","arguments":{}}}
```

```json
{
  "jsonrpc":"2.0","id":8,
  "result":{
    "isError":true,
    "content":[{"type":"text","text":"{\"code\":\"INVALID_ARGUMENT\",\"message\":\"缺少路径参数 order_id\",\"request_id\":\"dd7de59f-8d11-404d-94c2-4ac801ab06df\"}"}]
  }
}
```

**排查失败**　通过 `X-Request-ID` 关联请求日志和管理员可见的[失败记录](ADMIN.md#27-查看工具失败记录)。进入适配器后仍可能在本地校验失败。诊断信息中的 `dispatched` 表示是否通过发送前检查，无法证明上游业务执行成功。

| 业务码 | 适用条件 |
| --- | --- |
| `INVALID_ARGUMENT` | 本地工具输入不合规，或 HTTP 映射缺少参数、编码无效或超限 |
| `TOOL_UNAVAILABLE` | 所需运行资源暂不可用，例如配置检查队列、本地执行线程或结果处理线程已满。与协议错误通过外壳区分 |
| `TIMEOUT` | 调用时间预算耗尽 |
| `UPSTREAM_ERROR` | 访问上游失败，或上游返回失败 |
| `EXECUTION_ERROR` | 本地执行异常 |
| `OUTPUT_INVALID` | 输出无法序列化、不符合声明的结果格式或响应超限 |
| `WEB_DENIED`、`WEB_REDIRECT`、`WEB_UNAVAILABLE` | 网页访问受限、重定向错误、站点不可用 |
| `UNSUPPORTED_CONTENT`、`CONTENT_TOO_LARGE`、`CONTENT_INVALID` | 网页类型或编码不支持、正文或解析工作量超限、内容无效 |
| `DOCUMENT_DENIED`、`DOCUMENT_NOT_FOUND`、`DOCUMENT_UNSUPPORTED` | 文档引用不允许、文件不存在、格式不支持 |
| `DOCUMENT_ENCRYPTED`、`DOCUMENT_DAMAGED`、`DOCUMENT_TOO_LARGE`、`OCR_REQUIRED` | 需提供未加密文档、修复文档、减小文件或选区、先进行文字识别 |
| `INVALID_CURSOR`、`CONTENT_CHANGED` | 续读游标无效或资料变化。丢弃先前各段，从头读取 |

### 4.2 时间预算与取消

注册库查询结束后，网关按工具配置的 `timeout_ms` 设置执行截止时间。托管 MCP 工具默认继承服务器超时。单项覆盖后按工具值执行，即使工具设置的时限更长。普通工具登记时未指定超时则使用 `MCP_DEFAULT_TIMEOUT_MS`，默认 10000 毫秒，允许 1–300000 毫秒。路由校验、部署检查、建连、调用和结果处理共用本次预算。检查阶段超时即返回 `TIMEOUT`，不再分派业务操作。SDK 最终编码完成后、开始发送前再次核对截止时间，过期的成功结果改为 `TIMEOUT`。客户端应为注册库查询和网络传输留出额外等待时间。

本地同步和异步函数共用每进程 8 个工作线程。另有 8 个独立线程负责结果解析、校验和构造。任一阶段繁忙可能返回 `TOOL_UNAVAILABLE`，先核实有副作用的操作是否已发生。超时后网关尝试取消异步调用，丢弃迟到结果。已经开始的阻塞操作可能继续运行，直至实际退出才释放名额。外部写入不保证回滚，客户端不应自动重放有副作用的请求。

客户端可对仍在执行的普通请求发送 [取消通知](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation)，随后忽略迟到响应。不得取消 `initialize`。无状态 HTTP 下，独立 POST 之间没有稳定的会话关联。网关仅在能确定请求归属时尽力取消，否则依靠执行截止时间释放资源。单凭相同的 JSON-RPC `id` 不能终止其他客户端的请求。网络断开也不证明工具已经停止。

## 5. Kora 联调要点

[可运行示例](../../examples/kora_client.py)使用 `.with_mcp(spec)` 和默认 MCP 会话。Kora 在发现时通过 `X-MCP-Tool-Names` 选择工具，再用 `call_tool(name, arguments=...)` 执行。调用无需工具 UUID。

需要持久绑定时，建议在装配 Agent 时进行额外检查。

1. 为每个 Agent 配置所需的工具 UUID，在启动和恢复会话时批查。检查每个必选项的 ID、当前公开名及读写属性。必选项缺失时停止装配，可选项缺失时移除该项。
2. 发现前检查公开名在本 Agent 的全部工具中唯一。构造 `X-MCP-Tool-Names`，只挂载通过校验的工具。
3. 若调用返回 `TOOL_UNAVAILABLE`，重新核对绑定与网关状态。工具被删除重建时，需要显式选择新 UUID，不按同名自动替换。
4. 只验协议时使用 `kora-mcp check`。加上 `--ids` 可以检查注册库中的当前定义，不会触发真实业务调用。
