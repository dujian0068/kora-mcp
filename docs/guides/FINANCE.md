# 本地金融计算工具

四个工具都只使用本次请求提供的数据，默认超时 10 秒。网关不拉取行情、不读取证券账户、不保存持仓快照，也不提交交易。若需实时行情，由调用方先取得报价、币种和报价日期，再把数据交给计算工具。持仓和现金流请使用脱敏代号及汇总金额。

| 用途 | 公开工具名 | 分组 | 可直接用作 `arguments` 的示例 |
| --- | --- | --- | --- |
| 公司研究 | `calculate_valuation` | `company_research` | [具名 DCF 情景](../../examples/finance/valuation-scenarios.json) · [五模型对照](../../examples/finance/valuation-models.json) |
| 市场分析 | `calculate_market_metrics` | `market_analysis` | [标的与基准行情](../../examples/finance/market.json) |
| 风险分析 | `simulate_portfolio` | `risk_analysis` | [调仓和超限](../../examples/finance/portfolio.json) · [外币与待结算现金](../../examples/finance/portfolio-fx.json) |
| 绩效分析 | `calculate_performance` | `performance_analysis` | [出入金与同资金流基准](../../examples/finance/performance.json) |

## 接入和试算

使用新版 [local.yaml](../../examples/local.yaml) 启动时，网关会补登记缺少的分组和工具，保留已有记录的开关。仅通过 `kora-mcp discover` 登记时，新记录默认停用，需在管理页分别启用分组和工具。四个处理器随网关安装，无需额外插件、上游凭据或数据库迁移。

1. 在「工具」搜索公开工具名，点击「测试」。表单只有一个 `data` 字段时，粘贴示例文件中 `data` 对应的对象。使用完整参数 JSON 时，粘贴整个文件。
2. 客户端发现时，通过 `X-MCP-Tool-Names` 传入所需的公开工具名，多个名称用逗号分隔。下方示例使用 [MCP 调用约定](MCP.md#24-调用工具)。
3. 先检查 JSON-RPC 的 `error` 和 `result.isError`。成功时读取 `result.structuredContent`，或将 `result.content[0].text` 解析为同一对象。工具计算结果包含 `status` 和 `data`。

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "calculate_performance",
    "arguments": {
      "data": {
        "currency": "CNY",
        "start": "2022-01-01",
        "opening": 10000,
        "periods": [
          {"date": "2023-01-01", "before_flow": 12000, "flow": 12000, "benchmark_return": 0.02},
          {"date": "2024-01-01", "before_flow": 21600, "flow": 0, "benchmark_return": 0.02}
        ]
      }
    }
  }
}
```

这个例子中，第一期收益率为 20%，期末再入金 12,000。第二期期初为 24,000，跌至 21,600，收益率为 −10%。两期时间加权收益率 `twr` 为 `"0.08"`，即 8%。第二期投入的资金更多，最终 `investment_pnl` 为 `"-400"`，比相同出入金的基准账户少 1,044。

### 数值和状态

- 金额、价格和比率使用 JSON 数值。请用支持十进制的客户端构造请求。工具按 `Decimal` 计算，调用前已经发生的二进制舍入无法恢复。最多 38 位有效数字、38 位整数和 24 位小数，超出范围会报错。金额或股数过大时应统一换算单位。
- 输出的十进制值是字符串，计数为整数。比率按小数传入，例如 5% 输入 `0.05`。以 `_pp` 结尾的差值按百分点表示。日期格式为 `YYYY-MM-DD`，币种使用三位大写字母。
- `status=ok` 表示完成了本次计算。风险限额超标也可能是 `ok`，判断超限应检查 `breaches`。估值能否比价须逐项检查 `price_comparable`。
- `status=partial` 表示部分指标或比较条件不足。其余结果仍可使用。缺失和 `null` 都不得按零处理。输入自相矛盾时返回 `INVALID_ARGUMENT`，错误中不回显持仓与金额。

## 公司研究

`scenarios` 和 `models` 只能选择一种。金额和股数须按相同数量级输入。例如现金流用百万元，股数用百万股，得到的每股估值以元计。报价 `price` 使用每股基本货币单位。

- **具名情景**支持 1 至 32 个情景。每个情景提供等长的 1 至 100 年 `fcff`、加权平均资本成本 `wacc`、稳态增长率 `growth`、新增资本回报率 `ronic` 和稳态首年税后经营利润 `terminal_nopat`。增长率须低于资本成本和新增资本回报率。每个情景返回显式期现值、终值现值、每股价值和敏感性结果。
- **多模型**可选择 `pe`、`pb`、`ev_ebitda`、`ddm`、`dcf`，每个模型用 `basis` 说明假设依据。企业价值法需提供 `capital`。金融企业会排除 EV/EBITDA 和 DCF。使用 `methods` 核对各项结果，`blocked_methods` 说明哪些方法暂不能比价。只有满足汇总条件时才返回每股区间 `range_per_share`。
- **日期和股数**须核对 `price_as_of`、`share_basis` 及方法所需的资本和折现日期。提供旧股数时还需提供公司行动明细和核对截止日。资料不足时可以保留试算，但不会用不可比的价格反推利润。示例中删除 DCF 的 `discount_origin` 只会阻止该模型比价，PE 仍可反推。

## 市场分析

`rows` 提供 2 至 5,000 条日期严格升序的同口径标的与基准值。交易日历 `calendar` 如提供，必须与行日期逐项一致。缺少日历会在 `notes` 提示，网关不推测停牌和休市。

| 指标 | 数据要求 |
| --- | --- |
| 区间收益与最大回撤 | 至少两个观测值。回撤按从历史高点到随后低点的损失比例返回 |
| 日收益样本波动率与年化波动率 | 日波动率至少需要两个日收益。年化还需至少 20 个日收益和 `sessions_per_year` |
| `sma20` | 至少 20 个收盘值 |
| 预计成交天数 | 近 20 日成交额完整，同时提供 `order_value` 与 `participation_rate`。按成交额中位数乘参与率估算并向上取整，末日零成交时不报告 |
| 成交额倍数 | 最近 5 日平均成交额除以此前 20 日平均成交额，两个窗口不重叠 |

[行情示例](../../examples/finance/market.json) 的标的最大回撤为 25%，收益差为 5 个百分点，预计成交 3 天。示例未提供交易日历，预期状态为 `partial`。

## 风险分析

`positions` 使用证券代号和基准币市值。`changes` 为净交易金额，买入为正、卖出为负。每个情景要覆盖调仓前后所有非零持仓，回报率以基准币表示。调仓后现金和持仓均不得为负。

- 查看 `before` 和有调仓时的 `after`。交易成本从调仓后现金扣除，情景损失按同一笔调仓前财富比较。`breaches` 记录最低可用现金、单一持仓权重及最大亏损的超限差额。[调仓示例](../../examples/finance/portfolio.json) 中，需求回落情景下调仓后损失超过预算 2,500。
- `cash_details.balances` 按原币计，`fx_rates` 表示一单位外币折合多少基准币。折算合计须与 `cash` 一致。未到可用日的现金计入净值，不计入可用余额。
- 持有外币现金时，为每个情景提供同名 `cash_fx_shocks`。仅重估外币现金，避免重复计算证券的汇率变动。调仓改变外币组合的现金总额时，提供扣费后的分币种余额 `cash_after`。

## 绩效分析

`periods` 按日期升序提供 1 至 1,000 个估值时点。`before_flow` 为出入金前净值，`flow` 为该时点之后发生的净入金，最后一笔必须为零。基准回报须逐段提供或全部省略。

`twr` 由各段收益连乘计算。`annualized_mwr` 按实际间隔天数和 365 天年基准计算。不足一年、现金流多次变号或无法求解时，检查 `mwr_note`。若基准账户不足以支付相同提款，`benchmark_note` 会说明原因，基准期末净值及财富差额留空。
