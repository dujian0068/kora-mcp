"""Aligned stock and benchmark returns, risk and turnover capacity."""

import re
from datetime import date
from decimal import Decimal, localcontext
from statistics import mean, median, stdev

from .precision import amount_context


def _day(value: str) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return value


def _positive(value, *, allow_zero=False) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0 or (not allow_zero and value == 0):
        raise ValueError("数值须为有限正数，只有成交额可以是零")


def _validate(data: dict) -> list[str]:
    if not isinstance(data, dict):
        raise ValueError("行情输入须为对象")
    as_of = _day(data.get("as_of"))
    currency = data.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("币种须为三位大写字母")
    if data.get("basis") not in ("price", "total_return"):
        raise ValueError("请使用同口径价格或总回报")
    if "sessions_per_year" in data:
        count = data["sessions_per_year"]
        _positive(count)
        if count > 366 or count != count.to_integral_value():
            raise ValueError("年交易天数须为 1 至 366 的整数")
    if "order_value" in data or "participation_rate" in data:
        _positive(data.get("order_value"))
        _positive(data.get("participation_rate"))
        if data["participation_rate"] > 1:
            raise ValueError("参与率须为 (0, 1] 的小数")

    rows = data.get("rows")
    if not isinstance(rows, list) or not 2 <= len(rows) <= 5000:
        raise ValueError("需要 2 至 5000 个交易日")
    dates = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("每行须为交易日记录")
        day = _day(row.get("date"))
        if day > as_of or (dates and day <= dates[-1]):
            raise ValueError("日期超出截止日、重复或未按升序排列")
        dates.append(day)
        _positive(row.get("stock"))
        _positive(row.get("benchmark"))
        if "amount" in row:
            _positive(row["amount"], allow_zero=True)
    if "calendar" in data and data["calendar"] != dates:
        raise ValueError("交易日历与行情日期不一致")
    return dates


def _price_metrics(rows: list[dict], name: str, sessions: Decimal | None) -> dict:
    prices = [row[name] for row in rows]
    returns = [(b - a) / a for a, b in zip(prices, prices[1:])]
    high = 0
    loss, peak, trough = Decimal(0), None, None
    for i, price in enumerate(prices):
        if price > prices[high]:
            high = i
        drawdown = (prices[high] - price) / prices[high]
        if drawdown > loss:
            loss, peak, trough = drawdown, rows[high]["date"], rows[i]["date"]
    volatility = stdev(returns) if len(returns) >= 2 else None
    annual = volatility * sessions.sqrt() if sessions and len(returns) >= 20 else None
    sma = mean(prices[-20:]) if len(prices) >= 20 else None
    return {
        "interval_return": (prices[-1] - prices[0]) / prices[0],
        "max_drawdown": loss, "peak": peak, "trough": trough,
        "daily_volatility": volatility, "annualized_volatility": annual,
        "sma20": sma, "vs_sma20": (prices[-1] - sma) / sma if sma else None,
    }


def _liquidity(data: dict, notes: list[str]) -> dict:
    amounts = [row.get("amount") for row in data["rows"][-25:]]
    typical = ratio = days = None
    if len(amounts) >= 20 and None not in amounts[-20:]:
        # A midpoint and its participation-adjusted capacity can exceed the
        # input precision. Preserve the remainder even just above a whole day.
        with localcontext(amount_context(2)):
            typical = median(amounts[-20:])
            if typical == 0:
                notes.append("近 20 日成交额中位数为零，无法估算成交天数")
            elif "order_value" in data:
                whole, remainder = divmod(data["order_value"], typical * data["participation_rate"])
                days = int(whole) + bool(remainder)
    else:
        notes.append("近 20 日成交额不齐，略去成交额中位数和成交天数")
    if len(amounts) == 25 and None not in amounts and any(amounts[:20]):
        ratio = mean(amounts[-5:]) / mean(amounts[:20])
    else:
        notes.append("近 25 日成交额不齐或前 20 日均值为零，略去成交额倍数")
    if amounts[-1] == 0:
        notes.append("末日成交额为零，请核实停牌或交易限制，不能据历史成交额认定可成交")
        days = None
    return {"median_amount_20": typical, "amount_ratio_5_vs_prior_20": ratio, "estimated_sessions": days}


def analyze(data: dict) -> dict:
    """Compute paired daily metrics on validated Decimal inputs without filling missing values."""
    dates = _validate(data)
    notes = []
    if dates[-1] < data["as_of"]:
        notes.append("最后观测早于截止日，核实休市、停牌或缺数")
    if "calendar" not in data:
        notes.append("未提供交易日历，日频指标假定逐日数据完整")
    if len(dates) < 3:
        notes.append("不足两个日收益，略去样本波动率")
    if len(dates) < 20:
        notes.append("不足 20 个收盘值，略去均线")
    if len(dates) < 21 and "sessions_per_year" in data:
        notes.append("不足 20 个日收益，略去年化波动率")

    result = {key: data[key] for key in ("as_of", "currency", "basis", "sessions_per_year",
                                        "order_value", "participation_rate") if key in data}
    result.update(start=dates[0], end=dates[-1], observations=len(dates))
    for symbol in ("stock", "benchmark"):
        result[symbol] = _price_metrics(data["rows"], symbol, data.get("sessions_per_year"))
    # Subtract before dividing so two nearly equal ratios retain a small spread.
    first, last = data["rows"][0], data["rows"][-1]
    with localcontext(amount_context(2)):
        spread = last["stock"] * first["benchmark"] - last["benchmark"] * first["stock"]
        base = first["stock"] * first["benchmark"]
    result["return_gap_pp"] = 100 * spread / base
    result["liquidity"] = _liquidity(data, notes)
    result["notes"] = notes
    return result
