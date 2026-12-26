"""Read-only financial tools. Only explicitly supplied observations enter the calculations."""

from decimal import Context, FloatOperation, localcontext
from typing import Annotated

from pydantic import WithJsonSchema

from kora_mcp.core.errors import ToolError
from kora_mcp.local import json_result, tool

from . import contracts, market, performance, portfolio, valuation
from .precision import decimal_inputs


def _calculate(function, data, guidance, *, is_partial=None):
    try:
        with localcontext(Context(prec=50)) as ctx:
            ctx.traps[FloatOperation] = True
            result = function(decimal_inputs(data))
        partial = is_partial(result) if is_partial else any(
            result.get(key) for key in ("notes", "mwr_note", "benchmark_note")
        )
        return json_result({"status": "partial" if partial else "ok", "data": result})
    except (ValueError, ArithmeticError, TypeError, KeyError):
        # Never include amounts, security identifiers or user-defined labels in errors.
        raise ToolError("INVALID_ARGUMENT", guidance) from None


def _output(description, fields, required):
    return {
        "type": "object", "additionalProperties": False, "required": ["status", "data"],
        "properties": {
            "status": {"type": "string", "enum": ["ok", "partial"],
                       "description": "ok 表示计算完成，partial 表示有可用结果，但部分指标或比较缺少条件。"},
            "data": {"type": "object", "description": description + "十进制结果为字符串，回报率为小数。",
                     "properties": fields, "required": required},
        },
    }


@tool(handler="finance.valuation", name="calculate_valuation", group="company_research",
      description="公司研究。按具名 DCF 情景或 PE、PB、EV/EBITDA、DDM、DCF 模型估算每股价值。"
                  "只在对应结果的 price_comparable 为真时比价。",
      side_effects=False, timeout_ms=10000,
      output_schema=_output("按情景或模型返回估值、报价可比性及限制原因。", {
          "comparison_blocked": {"type": "boolean", "description": "已提供报价但有项目无法比价。"},
          "scenarios": {"type": "object", "description": "各情景的每股价值、敏感性和可用的报价反推。"},
          "methods": {"type": "object", "description": "按模型名索引的估算结果和适用性。"},
          "usable_count": {"type": "integer", "description": "得到有效正估值的方法数。"},
          "range_per_share": {"type": ["array", "null"], "items": {"type": "string"},
                              "description": "可汇总时返回每股估值下限和上限，否则为 null。"},
      }, ["comparison_blocked"]))
def calculate_valuation(data: Annotated[dict, WithJsonSchema(contracts.VALUATION)]) -> str:
    return _calculate(valuation.evaluate, data, "请核对估值依据、现金流、股数与资本口径、折现日期及各模型参数。",
                      is_partial=valuation.is_partial)


@tool(handler="finance.market_metrics", name="calculate_market_metrics", group="market_analysis",
      description="市场分析。按标的和基准的同窗行情计算区间收益差、回撤、波动率、均线和成交容量，不联网补数。",
      side_effects=False, timeout_ms=10000,
      output_schema=_output("同窗比较及成交容量。", {
          "stock": {"type": "object", "description": "标的区间收益、最大回撤、波动率及 20 日均线。"},
          "benchmark": {"type": "object", "description": "基准的同口径指标。"},
          "return_gap_pp": {"type": "string", "description": "标的相对基准的收益差，单位为百分点。"},
          "liquidity": {"type": "object", "description": "成交额中位数、成交额倍数和预计交易日数。"},
          "notes": {"type": "array", "items": {"type": "string"}, "description": "缺失指标和数据完整性提示。"},
      }, ["stock", "benchmark", "return_gap_pp", "liquidity", "notes"]))
def calculate_market_metrics(data: Annotated[dict, WithJsonSchema(contracts.MARKET)]) -> str:
    return _calculate(market.analyze, data, "请核对行情日期、交易日历、价格、订单金额及参与率。")


@tool(handler="finance.portfolio", name="simulate_portfolio", group="risk_analysis",
      description="风险分析。模拟多头组合调仓前后的持仓权重、情景损失、限额和外币现金冲击。仅传脱敏代号和金额。",
      side_effects=False, timeout_ms=10000,
      output_schema=_output("模拟结果无需真实账户，不会执行交易。", {
          "before": {"type": "object", "description": "当前净值、可用现金、权重、情景损益和超限明细。"},
          "after": {"type": "object", "description": "提供调仓时返回计入交易成本后的同口径结果。"},
          "limits": {"type": "object", "description": "本次模拟使用的现金、权重和亏损限额。"},
      }, ["before", "limits"]))
def simulate_portfolio(data: Annotated[dict, WithJsonSchema(contracts.PORTFOLIO)]) -> str:
    return _calculate(portfolio.analyze, data, "请核对持仓与调仓代号、现金余额、外币明细、情景覆盖及风险限额。")


@tool(handler="finance.performance", name="calculate_performance", group="performance_analysis",
      description="绩效分析。按净值和出入金计算投资盈亏、时间加权收益、适用时的年化金额加权收益及同资金流基准。",
      side_effects=False, timeout_ms=10000,
      output_schema=_output("按每次出入金切分区间，区分投资盈亏与净流入。", {
          "investment_pnl": {"type": "string", "description": "扣除净入金后的投资盈亏。"},
          "period_returns": {"type": "array", "items": {"type": "string"}, "description": "各区间回报率。"},
          "twr": {"type": "string", "description": "区间时间加权收益率。"},
          "annualized_mwr": {"type": ["string", "null"], "description": "可计算时的年化金额加权收益率。"},
          "mwr_note": {"type": "string", "description": "不报告年化金额加权收益率的原因。"},
          "benchmark_note": {"type": "string", "description": "基准账户无法比较的原因。"},
          "wealth_difference": {"type": ["string", "null"], "description": "实际与同资金流基准的期末净值差。"},
      }, ["investment_pnl", "period_returns", "twr", "annualized_mwr"]))
def calculate_performance(data: Annotated[dict, WithJsonSchema(contracts.PERFORMANCE)]) -> str:
    return _calculate(performance.analyze, data, "请核对区间日期、期初净值、出入金方向、末笔零流量和基准覆盖。")
