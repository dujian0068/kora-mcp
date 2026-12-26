"""Decimal-only valuation of named FCFF scenarios or comparable per-share models."""

from datetime import date
from decimal import Decimal, localcontext

from .precision import amount_context

_ENTERPRISE = {"dcf", "ev_ebitda"}
_SENSITIVITY = {
    "wacc_minus_100bp": (Decimal("-0.01"), 0),
    "wacc_plus_100bp": (Decimal("0.01"), 0),
    "growth_minus_50bp": (0, Decimal("-0.005")),
    "growth_plus_50bp": (0, Decimal("0.005")),
}


def _date(day):
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("估值日期须为 YYYY-MM-DD")
    return day


class _Dates:
    """An inferred origin may price a scenario, but never authorizes price comparisons."""

    def __init__(self, data, dcf):
        self.as_of = _date(data["as_of"])
        self.capital_as_of = data.get("capital_as_of")
        self.discount_origin = dcf.get("discount_origin")
        self.first_flow_date = dcf.get("first_flow_date")
        self.price = data.get("price")
        self.price_as_of = data.get("price_as_of")
        for day in (self.capital_as_of, self.discount_origin, self.first_flow_date, self.price_as_of):
            if day is not None:
                _date(day)
        if self.price_as_of and (self.price is None or self.price_as_of > self.as_of):
            raise ValueError("报价日须与报价同时提供且不能晚于研究截止日")
        self.origin = self.discount_origin or self.capital_as_of or self.as_of
        if self.origin > self.as_of or (self.capital_as_of and self.capital_as_of != self.origin):
            raise ValueError("折现起点与权益调整须同日且不能晚于研究截止日")
        first = self.first_flow_date
        if first and not 364 <= (date.fromisoformat(first) - date.fromisoformat(self.origin)).days <= 371:
            raise ValueError("首个预测年末距折现起点须为 364 至 371 天")
        self.first_period = Decimal(1)
        self.enterprise_date = self.origin
        if "alignment" in data:
            alignment = data["alignment"]
            if (data["issuer_type"] != "corporate" or alignment["method"] != "year_end_act365"
                    or not alignment["basis"].strip() or not first or not self.origin < self.as_of < first):
                raise ValueError("调整日须在基期末之后、首个预测年末之前，且须声明年末收付依据")
            remaining = (date.fromisoformat(first) - date.fromisoformat(self.as_of)).days
            self.first_period = Decimal(remaining) / 365
            self.enterprise_date = self.as_of


class _Quote:
    """Only expose a price to the model if dates and share units permit inversion."""

    def __init__(self, method, dates, share_status):
        enterprise = method in _ENTERPRISE
        self.valuation_date = dates.enterprise_date if enterprise else dates.as_of
        self.first_period = dates.first_period
        required = ["capital_as_of"] if enterprise else []
        if method == "dcf":
            required.extend(("discount_origin", "first_flow_date"))
        self.missing_dates = [key for key in required if not getattr(dates, key)]
        self.reasons = ["missing_" + key for key in self.missing_dates]
        if share_status == "incomplete_window":
            self.reasons.append("incomplete_action_window")
        elif share_status not in ("adjusted", "unchanged", "declared"):
            self.reasons.append("missing_share_basis")
        if dates.price is not None:
            if not dates.price_as_of:
                self.reasons.append("missing_price_as_of")
            elif dates.price_as_of != dates.as_of or self.valuation_date != dates.as_of:
                self.reasons.append("date_mismatch")
        self.price = None if self.reasons else dates.price


def _bridge(capital):
    if not capital or capital["shares"] <= 0:
        raise ValueError("企业价值换算到每股价值需要同口径资本结构和股数")
    return capital["excess_cash"] + capital["other_assets"] - capital["debt"] - capital["other_claims"]


def _dcf(params, capital, quote):
    flows = params["fcff"]
    wacc, growth = params["wacc"], params["growth"]
    ronic, nopat = params["ronic"], params["terminal_nopat"]
    if not (1 <= len(flows) <= 100 and 0 <= growth < wacc < 1 and growth < ronic and nopat > 0):
        raise ValueError("请核对预测年数、折现率、永续增长率、增量资本回报率与终值利润")
    bridge, shares = _bridge(capital), capital["shares"]

    def discounted(rate, g):
        discount = 1 + rate
        explicit = sum(flow / discount ** t for t, flow in enumerate(flows, 1))
        terminal = nopat * (ronic - g) / ronic / (rate - g) / discount ** len(flows)
        # Shift operating assets only. Reprice the time adjustment at each sensitivity rate.
        factor = discount ** (1 - quote.first_period)
        return explicit * factor, terminal * factor, factor

    explicit, terminal, factor = discounted(wacc, growth)
    ev = explicit + terminal
    equity = ev + bridge
    result = {
        "pv_fcff": explicit,
        "terminal_reinvestment_rate": growth / ronic,
        "terminal_fcff": nopat * (ronic - growth) / ronic,
        "pv_terminal": terminal,
        "terminal_share_of_ev": terminal / ev if ev > 0 else None,
        "operating_value": ev,
        "common_equity_residual": equity,
        "value_per_share": equity / shares if equity > 0 else None,
    }
    if equity <= 0:
        result["warning"] = "普通股剩余价值非正，需另估持续经营、重组与清算情景"
    elif quote.price is not None:
        # Carry the implied enterprise value forward instead of dividing two rounded PVs.
        residual = (quote.price * shares - bridge) / factor
        for flow in flows:
            residual = residual.fma(1 + wacc, -flow)
        implied = residual * (wacc - growth) * ronic / (ronic - growth)
        result["value_vs_price"] = equity / (shares * quote.price) - 1
        result["implied_terminal_nopat"] = implied if implied > 0 else None
        if implied <= 0:
            result["inversion_warning"] = "当前价格不需要正的终值贡献，检查显式预测与权益调整项"

    sensitivity = {}
    for key, (dw, dg) in _SENSITIVITY.items():
        rate, g = wacc + dw, growth + dg
        value = None
        if 0 <= g < rate < 1 and g < ronic:
            first, last, _ = discounted(rate, g)
            residual = first + last + bridge
            if residual > 0:
                value = residual / shares
        sensitivity[key] = value
    result["sensitivity_per_share"] = sensitivity
    return result


def _scenarios(data, dates):
    basis = data.get("share_basis")
    if basis is not None and (basis["as_of"] != dates.as_of or not basis["basis"].strip()):
        raise ValueError("须明确研究日的同口径股数及核对依据")
    quote = _Quote("dcf", dates, "declared" if basis else "not_checked")
    scenarios = data["scenarios"]
    if not 1 <= len(scenarios) <= 32:
        raise ValueError("须提供 1 至 32 个具名情景")
    years = len(next(iter(scenarios.values()))["fcff"])
    rows = {}
    for name, params in scenarios.items():
        if len(params["fcff"]) != years:
            raise ValueError("各情景预测期须相同")
        row = _dcf(params, data, quote)
        row["price_comparable"] = quote.price is not None and row["value_per_share"] is not None
        rows[name] = row
    return {
        **data, "scenario_only": True, "valuation_date": quote.valuation_date, "comparison_reasons": quote.reasons,
        "comparison_blocked": dates.price is not None and any(not r["price_comparable"] for r in rows.values()),
        "forecast_years": years, "equity_adjustment": _bridge(data), "scenarios": rows,
    }


def _action_terms(action, currency):
    if action.get("is_complete", True) is not True:
        raise ValueError("公司行动资料不完整")
    if action.get("type") == "split":
        factor = action.get("shares_after_per_before")
        if (not isinstance(factor, Decimal) or factor <= 0 or action.get("cash_per_share") is not None
                or action.get("stock_per_share") is not None):
            raise ValueError("拆并股比例无效或与分派混填")
        return factor, Decimal(0)
    if action.get("type") != "dividend" or action.get("shares_after_per_before") is not None:
        raise ValueError("不支持该公司行动或组合")
    cash = action.get("cash_per_share", Decimal(0))
    stock = action.get("stock_per_share", Decimal(0))
    if (not isinstance(cash, Decimal) or not isinstance(stock, Decimal) or cash < 0 or stock < 0
            or not (cash or stock) or (cash and action.get("currency") != currency)):
        raise ValueError("核对分派金额、币种和送转比例")
    return 1 + stock, cash


def _share_basis(data, dates):
    """Restate share counts and per-share quantities together, without mutating the supplied history."""
    models, capital = data["models"], data.get("capital")
    actions, basis = data.get("corporate_actions"), data.get("share_basis")
    anchor = None
    if basis is not None:
        anchor = _date(basis["as_of"])
        through = _date(basis.get("actions_through", dates.as_of))
        if not basis["basis"].strip() or not anchor <= through <= dates.as_of:
            raise ValueError("股数口径、公司行动核对截止日和研究日不一致")
    if actions is None:
        if not basis:
            return models, capital, {"status": "not_checked", "factor": None}
        if anchor != dates.as_of:
            raise ValueError("无公司行动明细时须已核对至研究日")
        return models, capital, {"status": "declared", "factor": Decimal(1), "input_basis": basis}
    if not 1 <= len(actions) <= 5000:
        raise ValueError("公司行动明细需 1 至 5000 项")

    seen, factor, needs_basis = set(), Decimal(1), False
    for action in actions:
        if (action.get("security_id") != data["security_id"] or action.get("asset_type", "stock") != "stock"
                or not isinstance(action.get("source"), str) or not action["source"].strip()):
            raise ValueError("公司行动须来自同一股票并注明来源")
        day = _date(action.get("date"))
        if day in seen or day > dates.as_of or _date(action.get("available_on")) > dates.as_of:
            raise ValueError("同日重复的公司行动，或生效日和披露日晚于研究日")
        seen.add(day)
        ratio, cash = _action_terms(action, data["currency"])
        if cash and data.get("alignment") and day > dates.origin:
            raise ValueError("期间存在现金分派，不能假设资本结构不变滚动估值")
        if ratio != 1:
            if not anchor:
                needs_basis = True
            elif day > anchor:
                factor *= ratio
    if needs_basis:
        return models, capital, {"status": "unconfirmed", "factor": None, "actions": actions}
    if not factor.is_finite() or factor <= 0:
        raise ValueError("累计拆并股比例无效")
    if not basis:
        status = "not_checked"
    elif anchor < dates.as_of and basis.get("actions_through") != dates.as_of:
        status = "incomplete_window"
    else:
        status = "unchanged" if factor == 1 else "adjusted"
    audit = {"status": status, "factor": factor, "input_basis": basis, "actions": actions}
    if factor != 1:
        inputs = audit["original"] = {}
        if capital:
            inputs["shares"] = capital["shares"]
            capital = dict(capital, shares=capital["shares"] * factor)
        models = models.copy()
        for name, key in (("pe", "eps"), ("pb", "bvps"), ("ddm", "next_dividend")):
            if name in models:
                inputs[key] = models[name][key]
                models[name] = dict(models[name], **{key: inputs[key] / factor})
    return models, capital, audit


def _method(name, args, capital, quote):
    if not args["basis"].strip():
        raise ValueError("请说明估值假设依据")
    if name in ("pe", "pb"):
        field = "eps" if name == "pe" else "bvps"
        if args[field] <= 0:
            return {"excluded": "每股盈利或普通股净资产非正，倍数法不适用"}
        row = {"value_per_share": args[field] * args["multiple"]}
        if quote.price is not None:
            row["implied_" + field] = quote.price / args["multiple"]
        return row
    if name == "ddm":
        gap = args["equity_cost"] - args["growth"]
        if gap <= 0:
            raise ValueError("股利折现要求股权成本高于永续增长率")
        if args["next_dividend"] <= 0:
            return {"excluded": "没有可持续正股利"}
        return {"value_per_share": args["next_dividend"] / gap}
    if name == "ev_ebitda":
        ev = args["ebitda"] * args["multiple"]
        equity = ev + _bridge(capital)
        if ev <= 0 or equity <= 0:
            return {"excluded": "EBITDA 或调整后普通股权益非正"}
        return {"value_per_share": equity / capital["shares"], "operating_value": ev}
    if name == "dcf":
        return _dcf(args, capital, quote)
    raise ValueError("不支持的估值方法")


def _models(data, timing):
    models, capital = data["models"], data.get("capital")
    if data.get("capital_as_of") and capital is None:
        raise ValueError("capital_as_of 须与资本结构同时提供")
    if capital and "cash" in capital and capital["excess_cash"] > capital["cash"]:
        raise ValueError("富余现金超过同期账面现金")
    models, capital, audit = _share_basis(data, timing)
    share_status = audit["status"]
    uncertain = share_status in ("unconfirmed", "incomplete_window")
    rows, values, dates = {}, [], set()
    blocked, missing_dates = [], set()
    for name, model in models.items():
        quote = _Quote(name, timing, share_status)
        if data["issuer_type"] == "financial" and name in _ENTERPRISE:
            row = {"excluded": "金融企业不使用这里的企业自由现金流或 EV/EBITDA"}
        else:
            row = _method(name, model, capital, quote)
            row["valuation_date"] = quote.valuation_date
            if name == "dcf":
                row.update(discount_origin=timing.discount_origin, first_period_years=timing.first_period)
        value = row.get("value_per_share")
        row["price_comparable"] = value is not None and quote.price is not None
        if value is not None:
            if not value.is_finite() or value <= 0:
                raise ValueError("每股估值超出有效数值范围，请核对金额单位")
            values.append(value)
            dates.add(quote.valuation_date)
            missing_dates.update(quote.missing_dates)
            row["comparison_reasons"] = quote.reasons
            if quote.price is not None:
                row["value_vs_price"] = value / quote.price - 1
            elif timing.price is not None or uncertain:
                blocked.append(name)
        rows[name] = dict(row, assumptions=model)
    if not values:
        raise ValueError("未得到适用的正每股估值，请复核模型和经营假设")
    lo, hi = min(values), max(values)
    same_basis = (not uncertain and share_status != "not_checked" and not missing_dates
                  and len(values) >= 2 and len(dates) == 1)
    note = "区间只反映可用方法的最小和最大值，不能代表置信区间或预期回报。"
    if len(dates) > 1:
        note += " 各模型估值日期不同，暂停汇总区间。"
    if missing_dates:
        note += f" 缺少 {', '.join(sorted(missing_dates))}，默认日期只用于试算，暂停区间汇总。"
    note += {
        "incomplete_window": " 旧股数须提供覆盖至研究日的公司行动和 share_basis.actions_through，暂停区间汇总。",
        "unconfirmed": " 有拆并股或送转，股数口径未确认。仅保留输入口径下的测算。",
        "not_checked": " 缺少 share_basis，须核对拆并股、送转和每股口径，暂停区间汇总。",
        "declared": " 股数口径由调用方声明已核至研究日，未提供公司行动明细。",
        "adjusted": " 已按给定股数口径日之后的拆并股或送转调整股数和每股量，未改变企业价值口径。",
    }.get(share_status, "")
    if blocked:
        if timing.price is not None and not timing.price_as_of:
            note += " 缺少报价日。"
        elif any("date_mismatch" in rows[name]["comparison_reasons"] for name in blocked):
            note += " 报价日、估值日和研究日不一致。"
        note += f" {', '.join(blocked)} 暂不比较报价或反推现价条件。"
    if data.get("alignment"):
        note += " 情景假设年末收付，期间无现金分派，净债务、其他调整项及同口径股数不变。首期按剩余天数除以 365，后续按整年。"
    return {
        "security_id": data["security_id"], "issuer_type": data["issuer_type"], "as_of": timing.as_of,
        "currency": data["currency"], "unit": data["unit"], "scenario_only": True,
        "price": timing.price, "price_as_of": timing.price_as_of, "capital_as_of": timing.capital_as_of,
        "capital": capital, "alignment": data.get("alignment"), "share_reconciliation": audit,
        "methods": rows, "usable_count": len(values), "comparison_blocked": bool(blocked), "blocked_methods": blocked,
        "range_per_share": [lo, hi] if same_basis else None,
        "high_to_low": hi / lo if same_basis else None,
        "straddles_price": lo < timing.price < hi if timing.price is not None and same_basis and not blocked else None,
        "note": note,
    }


def evaluate(data: dict) -> dict:
    """Evaluate one validated input branch. All monetary quantities and rates are Decimal."""
    if ("scenarios" in data) == ("models" in data) or not data["unit"].strip():
        raise ValueError("须注明单位，且 scenarios 和 models 只能提供一种")
    scenarios = "scenarios" in data
    dates = _Dates(data, data if scenarios else data["models"].get("dcf", {}))
    # A multiple times an amount can have twice the input precision. Keep
    # the low digits even when enterprise value and debt almost cancel.
    with localcontext(amount_context(2)):
        return _scenarios(data, dates) if scenarios else _models(data, dates)


def is_partial(result: dict) -> bool:
    return result["comparison_blocked"] or ("methods" in result and result["usable_count"] < len(result["methods"]))
