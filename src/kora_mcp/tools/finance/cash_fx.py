"""Base-currency cash balances and settlement restrictions for portfolio stress tests."""

import re
from datetime import date
from decimal import Decimal


def _currency(code: str) -> str:
    if not re.fullmatch("[A-Z]{3}", code):
        raise ValueError("现金币种须为三位大写代码")
    return code


def _day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("现金可用日与核对日须为 YYYY-MM-DD")
    return day


class CashBook:
    """Balances are local units. Only settled balances count toward available cash."""

    def __init__(self, details: dict, total: Decimal):
        self.base = _currency(details["base_currency"])
        self.balances = details["balances"]
        dates = details.get("available_on", {})
        if dates.keys() - self.balances.keys() or dates and "as_of" not in details:
            raise ValueError("现金可用日须对应已列明的币种和核对日")
        as_of = _day(details["as_of"]) if "as_of" in details else None
        self.locked = {code for code, day in dates.items() if _day(day) > as_of}

        rates = {self.base: Decimal(1)}
        for code, rate in details["fx_rates"].items():
            if rate <= 0 or code == self.base and rate != 1:
                raise ValueError("汇率须为正，基准币汇率须为 1")
            rates[_currency(code)] = rate

        self.values = {}
        for code, balance in self.balances.items():
            if balance < 0 or code not in rates:
                raise ValueError("现金余额须非负，每个外币余额均须有汇率")
            self.values[code] = balance * rates[code]
        self.total = sum(self.values.values(), Decimal(0))
        if total != self.total:
            raise ValueError("分币现金按汇率折算后与现金总额不符")
        self.foreign = {c for c, value in self.values.items() if c != self.base and value}
        self.available = self.total - sum(self.values[c] for c in self.locked)

    def after_trade(self, details: dict, total: Decimal, balances: dict | None) -> "CashBook":
        if balances is None:
            if self.foreign and total != self.total:
                raise ValueError("持有外币现金且调仓改变现金总额时，须提供扣费后各币种余额")
            balances = dict(self.balances)
            if not self.foreign:
                balances[self.base] = total
        after = CashBook({**details, "balances": balances}, total)
        if any(after.values[c] != self.values[c] for c in self.locked):
            raise ValueError("调仓不能改变尚未到可用日的现金")
        return after
