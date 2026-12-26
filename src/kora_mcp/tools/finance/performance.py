"""Link period returns and compare an account with a benchmark under the same cash flows."""

from datetime import date
from decimal import Decimal, localcontext

from .precision import amount_context


def _day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return day


def _money_weighted(flows: list[tuple[int, Decimal]]) -> tuple[Decimal | None, str | None]:
    """Annualized investor return, using elapsed days and a 365-day year."""
    if flows[-1][0] < 365:
        return None, "不足一年，仅报告区间业绩"
    positive_seen = False
    for _, payment in flows:
        if payment > 0:
            positive_seen = True
        elif payment < 0 and positive_seen:
            return None, "出入金多次变号，未假设存在唯一的金额加权收益率"
    if not positive_seen:
        return None, "缺少正回款，无法求解金额加权收益率"

    # Evaluate the cash flows by compounding adjacent gaps toward the first
    # or last payment. Factors never exceed 1, even for very long histories.
    payments = [(day, value) for day, value in flows if value]
    gaps = [right[0] - left[0] for left, right in zip(payments, payments[1:])]
    distinct = set(gaps)

    def npv(log_rate: Decimal) -> Decimal:
        daily = (-abs(log_rate) / 365).exp()
        discount = {days: daily ** days for days in distinct}
        if log_rate >= 0:
            total = payments[-1][1]
            for i in range(len(gaps) - 1, -1, -1):
                total = total * discount[gaps[i]] + payments[i][1]
        else:
            total = payments[0][1]
            for i, gap in enumerate(gaps):
                total = total * discount[gap] + payments[i + 1][1]
        return total

    low, high = Decimal(-32), Decimal(32)
    if npv(low) <= 0 or npv(high) >= 0:
        return None, "收益率超出数值求解范围"
    if len(payments) == 2 and payments[-1][0] == 365:
        return payments[-1][1] / -payments[0][1] - 1, None
    # Bound both the number of periods (1,000) and the root-finding work.
    for _ in range(240):
        mid = (low + high) / 2
        if mid in (low, high):
            break
        value = npv(mid)
        if not value:
            break
        if value > 0:
            low = mid
        else:
            high = mid
    return mid.exp() - 1, None


def analyze(data: dict) -> dict:
    start = previous = _day(data["start"])
    opening = current = data["opening"]
    periods = data["periods"]
    if opening <= 0 or not 1 <= len(periods) <= 1000:
        raise ValueError("期初净值须为正，分段数须在 1 至 1000 之间")

    # Allow a large opening balance and a tiny withdrawal to coexist exactly.
    amounts = amount_context()
    net_flow = Decimal(0)
    linked = index = Decimal(1)
    shadow = opening
    flows = [(0, -opening)]
    returns = []
    benchmark = "benchmark_return" in periods[0]
    for i, period in enumerate(periods, 1):
        end = _day(period["date"])
        closing, flow = period["before_flow"], period["flow"]
        last = i == len(periods)
        if end <= previous or closing < 0 or last and flow:
            raise ValueError("日期须严格递增，净值须非负，末段出入金须为零")
        linked = amounts.multiply(linked, amounts.divide(closing, current))
        returns.append(amounts.subtract(closing, current) / current)
        current = amounts.add(closing, flow)
        if not last and current <= 0:
            raise ValueError("下一段期初净值须为正，账户清空后需分开复盘")
        net_flow = amounts.add(net_flow, flow)
        if last or flow:
            # Deposits are negative and withdrawals positive from the investor's perspective.
            flows.append(((end - start).days, closing if last else -flow))
        if ("benchmark_return" in period) != benchmark:
            raise ValueError("同期基准回报须覆盖每一段，缺数据时整列省略")
        if benchmark:
            factor = 1 + period["benchmark_return"]
            if factor < 0:
                raise ValueError("基准回报不得低于 -100%")
            index = amounts.multiply(index, factor)
            if shadow is not None:
                shadow = amounts.fma(shadow, factor, flow)
                if shadow < 0:
                    shadow = None
        previous = end

    with localcontext(amounts):
        annual, reason = _money_weighted(flows)
    result = {
        "currency": data["currency"], "start": start.isoformat(), "end": end.isoformat(),
        "opening": opening, "ending": current, "net_flow": net_flow,
        "investment_pnl": amounts.subtract(amounts.subtract(current, opening), net_flow),
        "period_returns": returns, "twr": linked - 1, "annualized_mwr": +annual if annual is not None else None,
    }
    if reason:
        result["mwr_note"] = reason
    if benchmark:
        result.update(benchmark_twr=index - 1, excess_pp=100 * (linked - index),
                      benchmark_ending=shadow,
                      wealth_difference=amounts.subtract(current, shadow) if shadow is not None else None)
        if shadow is None:
            result["benchmark_note"] = "基准账户无法支付相同提款，未假设允许借款"
    return result
