"""Compare long-only portfolios under explicit base-currency return and FX shocks."""

import re
from decimal import Context, Decimal, getcontext, localcontext

from .cash_fx import CashBook
from .precision import amount_context

_ZERO = Decimal(0)


def _security_id(label: str) -> str:
    """Resolve exchange-qualified aliases without changing user-defined labels."""
    if not re.fullmatch(r"(US|CN|HK):[A-Z0-9.-]+", label, re.ASCII | re.IGNORECASE):
        return label
    code = label.upper()
    if re.fullmatch(r"HK:[0-9]{1,5}", code):
        return "HK:" + code[3:].zfill(5)
    return code


def _by_security(values: dict) -> dict:
    normalized = {_security_id(key): value for key, value in values.items()}
    if len(normalized) != len(values):
        raise ValueError("证券代码规范化后重复，请先合并")
    return normalized


def _validate_shocks(shocks: dict, expected: set) -> None:
    if shocks.keys() != expected or any(rate < -1 for rate in shocks.values()):
        raise ValueError("冲击须覆盖调仓前后全部标的或外币，且跌幅不能超过 100%")


def _assess(cash: Decimal, positions: dict, scenarios: dict, limits: dict, book: CashBook | None,
            cash_shocks: dict, ratios: Context, cost: Decimal = _ZERO) -> dict:
    nav = cash + sum(positions.values())
    if cash < 0 or nav <= 0 or any(value < 0 for value in positions.values()):
        raise ValueError("净值须为正，现金和各持仓须非负，请检查超买或超卖")
    weights = {key: ratios.divide(value, nav) for key, value in positions.items() if value}
    available = book.available if book else cash
    breaches, stress = {}, {}
    minimum = limits.get("min_cash", _ZERO)
    if available < minimum:
        breaches["min_cash"] = minimum - available
    if "max_weight" in limits:
        # Compare market values before rounding the reported weight.
        cap = limits["max_weight"] * nav
        excess = {k: ratios.divide(v - cap, nav) for k, v in positions.items() if v > cap}
        if excess:
            breaches["max_weight"] = excess
    for name, shocks in scenarios.items():
        contributions = {key: positions[key] * shocks[key] for key in weights}
        # The security returns already include FX. Only foreign cash needs revaluation.
        fx = {c: book.values[c] * cash_shocks[name][c] for c in sorted(book.foreign)} if book else {}
        cash_pnl = sum(fx.values(), _ZERO)
        pnl = sum(contributions.values()) + cash_pnl - cost
        loss = max(_ZERO, -pnl)
        # Both scenarios use the same pre-trade wealth as their loss denominator.
        row = {"pnl_by_position": contributions, "pnl": pnl, "loss": loss,
               "loss_fraction": ratios.divide(loss, nav + cost)}
        if book:
            stressed = available + sum(value for code, value in fx.items() if code not in book.locked)
            row.update(cash_fx_by_currency=fx, cash_fx_pnl=cash_pnl, available_cash_after_shock=stressed)
            if stressed < minimum:
                breaches.setdefault("min_cash_after_shock", {})[name] = minimum - stressed
        if "max_loss" in limits:
            row["budget_left"] = limits["max_loss"] - loss
            if row["budget_left"] < 0:
                breaches.setdefault("max_loss", {})[name] = -row["budget_left"]
        stress[name] = row
    result = {"nav": nav, "cash": cash, "cash_weight": ratios.divide(cash, nav), "available_cash": available,
              "weights": weights, "scenarios": stress, "breaches": breaches}
    if book:
        result.update(base_currency=book.base, cash_values=book.values)
    if cost:
        result["trade_cost"] = cost
    return result


def analyze(data: dict) -> dict:
    """Use exact amounts for reconciliation and limits, round only the displayed ratios."""
    ratios = getcontext().copy()
    # Cash balance × exchange rate × scenario shock.
    with localcontext(amount_context(3)):
        return _simulate(data, ratios)


def _simulate(data: dict, ratios: Context) -> dict:
    cash, cost = data["cash"], data.get("trade_cost", _ZERO)
    before = _by_security(data["positions"])
    changes = _by_security(data.get("changes", {}))
    after = before.copy()
    for key, delta in changes.items():
        after[key] = after.get(key, _ZERO) + delta
    if cost < 0 or cost and not any(changes.values()):
        raise ValueError("交易费用须非负，非零费用须对应非零调仓金额")
    after_cash = cash - sum(changes.values()) - cost

    symbols = {k for k in after if before.get(k) or after[k]}
    scenarios = {}
    for name, values in data.get("scenarios", {}).items():
        shocks = _by_security(values)
        _validate_shocks(shocks, symbols)
        scenarios[name] = shocks
    limits = data.get("limits", {})
    if any(value < 0 for value in limits.values()) or limits.get("max_weight", _ZERO) > 1:
        raise ValueError("限额须非负，最大权重不能超过 1")
    if "max_loss" in limits and not scenarios:
        raise ValueError("检查最大亏损需要提供情景")

    book = CashBook(data["cash_details"], cash) if "cash_details" in data else None
    if "cash_after" in data and (not book or not any(changes.values())):
        raise ValueError("调仓后分币余额须配合现金明细与非零调仓金额")
    after_book = book
    if book and changes:
        after_book = book.after_trade(data["cash_details"], after_cash, data.get("cash_after"))
    currencies = book.foreign | after_book.foreign if book else set()
    cash_shocks = data.get("cash_fx_shocks", {})
    if cash_shocks.keys() != (scenarios.keys() if currencies else set()):
        raise ValueError("现金汇率情景须与持有外币时的证券情景一一对应")
    for rates in cash_shocks.values():
        _validate_shocks(rates, currencies)

    result = {"limits": limits, "before": _assess(cash, before, scenarios, limits, book, cash_shocks, ratios)}
    if changes:
        result["after"] = _assess(after_cash, after, scenarios, limits, after_book, cash_shocks, ratios, cost)
    return result
