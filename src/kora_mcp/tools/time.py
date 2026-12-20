"""Clock, timezone conversion and calendar date arithmetic."""

import datetime as dt
import re
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field

from kora_mcp.core.errors import ToolError
from kora_mcp.local import json_result, tool


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise ToolError("INVALID_ARGUMENT", "需要有效的 IANA 时区名称") from None


def _timestamp(value: dt.datetime, timezone: str) -> str:
    offset = value.strftime("%z")
    # Historical IANA offsets may include seconds, e.g. Asia/Shanghai +08:05:43.
    formatted = offset[:3] + ":" + offset[3:5]
    if len(offset) > 5:
        formatted += ":" + offset[5:]
    return json_result({"datetime": value.isoformat(), "timezone": timezone, "utc_offset": formatted})


_OFFSET = re.compile(r"(?:[01][0-9]|2[0-3])(?:(?P<sep>:?)[0-5][0-9](?:(?P=sep)[0-5][0-9])?)?")


_TIMESTAMP = {
    "type": "object", "required": ["datetime", "timezone", "utc_offset"],
    "properties": {
        "datetime": {"type": "string", "description": "目标时区的日期时间，采用 ISO 8601 格式并包含 UTC 偏移量。"},
        "timezone": {"type": "string", "description": "结果使用的 IANA 时区名称。"},
        "utc_offset": {"type": "string", "description": "该时刻相对 UTC 的偏移量，如 +08:00。"},
    },
}


@tool(handler="time.get_current_time", name="get_current_time", group="time", side_effects=False,
      description="获取指定 IANA 时区的当前日期、时间和 UTC 偏移量", output_schema=_TIMESTAMP)
def get_current_time(timezone: Annotated[str, Field(description="要查询的 IANA 时区，如 Asia/Shanghai。")] = "UTC") -> str:
    return _timestamp(dt.datetime.now(_zone(timezone)), timezone)


@tool(handler="time.convert_timezone", name="convert_timezone", group="time", side_effects=False,
      description="将 ISO 8601 时间转换到目标 IANA 时区，夏令时重复时刻须指定偏移量", output_schema=_TIMESTAMP)
def convert_timezone(
    datetime: Annotated[str, Field(description="待转换的 ISO 8601 日期时间，如 2026-06-01T09:00:00+08:00。")],
    from_timezone: Annotated[str, Field(description="原始时间所在的 IANA 时区，如 Asia/Shanghai。")],
    to_timezone: Annotated[str, Field(description="要转换到的 IANA 时区，如 Europe/Paris。")],
) -> str:
    source, target = _zone(from_timezone), _zone(to_timezone)
    try:
        if not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ]", datetime):
            raise ValueError
        # fromisoformat normalizes out-of-range offset fields (e.g. +08:60 to +09:00).
        parts = re.split(r"[+-]", datetime[11:], maxsplit=1)
        if len(parts) == 2 and not _OFFSET.fullmatch(parts[1]):
            raise ValueError
        # fromisoformat silently truncates a fraction after six places.
        fraction = re.search(r"[.,]([0-9]+)", parts[0])
        if fraction and fraction[1][6:].strip("0"):
            raise ToolError("INVALID_ARGUMENT", "时间最多精确到微秒，第六位之后只能为零。")
        parsed = dt.datetime.fromisoformat(datetime)
        local = parsed.replace(tzinfo=None)
        # A UTC round trip rejects nonexistent local times, and distinguishes both folds.
        matches = set()
        for fold in (0, 1):
            candidate = local.replace(tzinfo=source, fold=fold)
            instant = candidate.astimezone(dt.timezone.utc)
            if instant.astimezone(source).replace(tzinfo=None) == local:
                if parsed.tzinfo is None or parsed.utcoffset() == candidate.utcoffset():
                    matches.add(instant)
        if len(matches) > 1:
            raise ToolError("INVALID_ARGUMENT", "该时间有歧义，请显式提供 UTC 偏移量")
        if not matches:
            raise ToolError("INVALID_ARGUMENT", "源时区不存在该时间或偏移量不匹配")
        return _timestamp(matches.pop().astimezone(target), to_timezone)
    except (OverflowError, ValueError):
        raise ToolError("INVALID_ARGUMENT", "需要有效的 ISO 8601 日期时间") from None


@tool(handler="time.date_calculate", name="date_calculate", group="time", side_effects=False,
      description="将 YYYY-MM-DD 日期增加或减少指定的日历天数",
      output_schema={
          "type": "object", "required": ["date"],
          "properties": {"date": {"type": "string", "description": "加减天数后的日期，格式为 YYYY-MM-DD。"}},
      })
def date_calculate(
    date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", description="起始日期，格式为 YYYY-MM-DD。")],
    days: Annotated[int, Field(description="要加减的日历天数。正数往后推，负数往前推。")],
) -> str:
    try:
        return json_result({"date": (dt.date.fromisoformat(date) + dt.timedelta(days=days)).isoformat()})
    except (OverflowError, ValueError):
        raise ToolError("INVALID_ARGUMENT", "日期不存在或结果超出有效范围") from None
