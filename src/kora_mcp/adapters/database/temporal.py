"""Normalize equality filters before PostgreSQL can discard their offset or precision."""

import re
from datetime import UTC, date, datetime

from kora_mcp.core.errors import ToolError

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# fromisoformat truncates after six digits and normalizes malformed offset minutes.
# Accept extra fractional digits only when they cannot change the instant.
_CLOCK = re.compile(
    r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,6}0*)?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?"
)


def temporal_parameter(value: str, kind: str, typmod: int) -> str:
    try:
        if kind == "date":
            if not _DATE.fullmatch(value):
                raise ValueError
            return date.fromisoformat(value).isoformat()
        clock_only = kind.startswith("time ")
        if clock_only:
            # Choose an interior date so shifts across midnight wrap naturally.
            value = "2000-01-01T" + value
        elif _DATE.fullmatch(value):
            value += "T00:00"
        if (len(value) < 16 or not _DATE.fullmatch(value[:10]) or value[10] not in "Tt "
                or not _CLOCK.fullmatch(value[11:])):
            raise ValueError
        instant = datetime.fromisoformat(value)
        utc = instant.astimezone(UTC) if instant.tzinfo else instant.replace(tzinfo=UTC)
        # PostgreSQL uses -1 for unspecified precision, otherwise 0–6 digits.
        if 0 <= typmod < 6 and utc.microsecond % (10 ** (6 - typmod)):
            raise ValueError
        if kind.endswith("without time zone"):
            utc = utc.replace(tzinfo=None)
        return utc.timetz().isoformat() if clock_only else utc.isoformat()
    except (ValueError, OverflowError):
        raise ToolError("INVALID_ARGUMENT", "请使用有效的 ISO 日期时间，精度不能超过列的可表示范围。") from None
