"""JSON Schema for the four financial calculators. Rates are ratios unless marked as percentage points."""


def _text(description, **constraints):
    return {"type": "string", "description": description, "minLength": 1, **constraints}


def _date(description):
    return _text(description, format="date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _number(description, **constraints):
    return {"type": "number", "description": description, **constraints}


def _object(description, fields, required=()):
    return {"type": "object", "description": description, "properties": fields,
            "required": list(required), "additionalProperties": False}


def _record(description, **fields):
    return _object(description, fields, fields)


def _map(description, values, **constraints):
    return {"type": "object", "description": description, "additionalProperties": values, **constraints}


def _array(description, items, minimum, maximum):
    return {"type": "array", "description": description, "items": items, "minItems": minimum, "maxItems": maximum}


_CURRENCY = _text("三位大写币种代码，如 CNY。", pattern="^[A-Z]{3}$")
_AS_OF = _date("研究截止日，格式为 YYYY-MM-DD。")
_BASIS = _text("可比样本、数据口径或模型假设的依据。", pattern=r"\S")
_DCF = {
    "fcff": _array("逐年企业自由现金流，按时间升序。", _number("当年 FCFF。"), 1, 100),
    "wacc": _number("加权平均资本成本，如 0.095。", exclusiveMinimum=0),
    "growth": _number("稳态增长率，须低于资本成本和新增资本回报率。", minimum=0, maximum=1),
    "ronic": _number("稳态新增投资资本回报率。", exclusiveMinimum=0),
    "terminal_nopat": _number("稳态首年的税后经营利润。", exclusiveMinimum=0),
}
_DATES = {
    "discount_origin": _date("折现起点。"),
    "first_flow_date": _date("首个预测年末，距折现起点 364 至 371 天。"),
}
_CAPITAL = {
    "shares": _number("普通股股数，与金额使用同一数量级。", exclusiveMinimum=0),
    "debt": _number("有息负债。", minimum=0),
    "excess_cash": _number("富余现金。", minimum=0),
    "other_assets": _number("其他非经营性资产。", minimum=0),
    "other_claims": _number("其他优先于普通股的权益要求。", minimum=0),
}
_QUOTE = {
    "as_of": _AS_OF, "currency": _CURRENCY, "unit": _text("金额与股数单位，如百万元、百万股。"),
    "price": _number("每股报价，使用基本货币单位。", exclusiveMinimum=0),
    "price_as_of": _date("报价日，未提供时禁止比价和反推。"),
    "capital_as_of": _date("权益调整各项的基准日。"),
}
_SHARES = {"as_of": _date("股数口径日。"), "basis": _BASIS}
_SCENARIOS = _object("具名 DCF 情景，所有情景使用同一资本结构和预测期。", {
    **_QUOTE, **_CAPITAL, **_DATES,
    "share_basis": _object("研究日同股同权的核对依据。", _SHARES, _SHARES),
    "scenarios": _map("情景名称到 DCF 参数。", _object("情景参数。", _DCF, _DCF),
                      minProperties=1, maxProperties=32),
}, ("as_of", "currency", "unit", *_CAPITAL, "scenarios"))

_MULTIPLE = _number("可比估值倍数。", exclusiveMinimum=0)
_MODELS = _object("至少提供一种模型，金融企业仅适用 PE、PB 和 DDM。", {
    "pe": _record("市盈率法。", eps=_number("正常化每股收益。"), multiple=_MULTIPLE, basis=_BASIS),
    "pb": _record("市净率法。", bvps=_number("普通股每股净资产。"), multiple=_MULTIPLE, basis=_BASIS),
    "ev_ebitda": _record("企业价值倍数法。", ebitda=_number("同口径 EBITDA。"), multiple=_MULTIPLE, basis=_BASIS),
    "ddm": _record("股利折现法。", next_dividend=_number("下一期每股股利。", minimum=0),
                   equity_cost=_number("股权成本。", exclusiveMinimum=0, exclusiveMaximum=1),
                   growth=_number("稳态股利增速。", exclusiveMinimum=-1, exclusiveMaximum=1), basis=_BASIS),
    "dcf": _object("企业自由现金流折现法。", {**_DCF, **_DATES, "basis": _BASIS}, (*_DCF, "basis")),
})
_SECURITY = _text("市场前缀和证券代码，如 US:DEMO。", pattern=r"^(US|CN|HK):[A-Za-z0-9.\-]+$")
_ACTION = {
    "type": "object", "description": "同一股票的公司行动，可保留其他来源字段。",
    "properties": {
        "type": _text("拆并股或分派。", enum=["split", "dividend"]),
        "date": _date("生效日。"), "available_on": _date("披露日。"), "security_id": _SECURITY,
        "source": _text("公司行动来源。"), "currency": _CURRENCY,
        "shares_after_per_before": _number("拆并股后每股对应股数。", exclusiveMinimum=0),
        "cash_per_share": _number("每股现金分派。", minimum=0),
        "stock_per_share": _number("每股送转股数。", minimum=0),
        "is_complete": {"type": "boolean", "description": "公司行动资料是否完整。"},
    },
    "required": ["type", "date", "available_on", "security_id", "source"],
}
_MULTI = _object("多模型估值。", {
    **_QUOTE, "security_id": _SECURITY,
    "issuer_type": _text("普通公司或金融企业。", enum=["corporate", "financial"]),
    "share_basis": _object("同股同权的核对依据。", {
        **_SHARES, "actions_through": _date("使用历史股数时，公司行动核对截止日。"),
    }, _SHARES),
    "corporate_actions": _array("按生效日记录的公司行动。", _ACTION, 1, 5000),
    "alignment": _record("将年末现金流从基期滚动到研究日的假设。",
                         method=_text("年末一次收付，无期间现金分派，资本结构和股数不变。",
                                      enum=["year_end_act365"]), basis=_BASIS),
    "models": {**_MODELS, "minProperties": 1},
    "capital": _object("DCF 和 EV/EBITDA 使用的权益调整。", {
        **_CAPITAL, "cash": _number("同期账面现金，校验富余现金上限。", minimum=0),
    }, _CAPITAL),
}, ("security_id", "issuer_type", "as_of", "currency", "unit", "models"))
VALUATION = {"type": "object", "description": "选择 scenarios 或 models，不能混用。利率填小数。",
             "oneOf": [_SCENARIOS, _MULTI]}

_ROW = _object("同一交易日的标的与基准。", {
    "date": _date("交易日。"), "stock": _number("标的价格或指数。", exclusiveMinimum=0),
    "benchmark": _number("基准价格或指数。", exclusiveMinimum=0),
    "amount": _number("标的成交额，使用原币金额。", minimum=0),
}, ("date", "stock", "benchmark"))
MARKET = _object("日期严格升序的成对行情。订单金额与参与率须同时提供。", {
    "as_of": _AS_OF, "currency": _CURRENCY,
    "basis": _text("价格或总回报，标的和基准口径须一致。", enum=["price", "total_return"]),
    "rows": _array("每日行情，不自动补缺。", _ROW, 2, 5000),
    "calendar": _array("与行情逐日对应的完整交易日历。", _date("交易日。"), 2, 5000),
    "sessions_per_year": {"type": "integer", "minimum": 1, "maximum": 366, "description": "每年交易日数，用于波动率年化。"},
    "order_value": _number("拟成交金额。", exclusiveMinimum=0),
    "participation_rate": _number("占日成交额的比例，如 0.1。", exclusiveMinimum=0, maximum=1),
}, ("as_of", "currency", "basis", "rows"))

_VALUE = _number("非负金额。", minimum=0)
_BALANCES = _map("各币种现金原币余额。", _VALUE)
_CASH = _object("多币种现金，折算合计须与 cash 一致。", {
    "base_currency": _CURRENCY, "balances": _BALANCES,
    "fx_rates": _map("按外币索引。", _number("一单位外币折合的基准币金额。", exclusiveMinimum=0)),
    "as_of": _AS_OF, "available_on": _map("按币种注明资金可用日。", _date("可用日。")),
}, ("base_currency", "balances", "fx_rates"))
_SHOCKS = _map("按代号或外币索引的变动率。", _number("以小数表示的变动率。", minimum=-1))
PORTFOLIO = _object("多头组合调仓及压力测试，金额以基准币计，仅使用脱敏代号。", {
    "cash": _number("含暂不可用余额的现金总额。", minimum=0),
    "positions": _map("证券代号到持仓市值。", _VALUE),
    "changes": _map("证券代号到调仓金额。", _number("净买入为正，净卖出为负。")),
    "scenarios": _map("情景名到调仓前后全部标的的基准币回报率。", _SHOCKS, maxProperties=64),
    "limits": _object("风险限额。", {
        "min_cash": _number("最低可用现金。", minimum=0),
        "max_weight": _number("单一持仓权重上限。", minimum=0, maximum=1),
        "max_loss": _number("最大允许亏损金额。", minimum=0),
    }),
    "trade_cost": _number("本次调仓成本。", minimum=0),
    "cash_details": _CASH, "cash_after": _BALANCES,
    "cash_fx_shocks": _map("同名情景下所有外币现金的汇率变动率。", _SHOCKS, maxProperties=64),
}, ("cash", "positions"))

_PERIOD = _object("一个外部现金流或结算时点。", {
    "date": _date("时点日期。"), "before_flow": _number("出入金前净值。", minimum=0),
    "flow": _number("入金为正，出金为负，最后一笔必须为零。"),
    "benchmark_return": _number("同期基准回报率，按小数填写。若提供则须覆盖全部区间。", minimum=-1),
}, ("date", "before_flow", "flow"))
PERFORMANCE = _record("以同一币种提供期初净值和各期出入金。", currency=_CURRENCY, start=_date("期初日期。"),
                      opening=_number("期初净值。", exclusiveMinimum=0),
                      periods=_array("严格按时间升序排列。", _PERIOD, 1, 1000))
