"""Date arithmetic and IANA time zone behavior."""

import unittest
from unittest.mock import patch

from kora_mcp import adapters, local
from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError
from kora_mcp.tools import time as time_tools


class TimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tools = local.discover()["tools"]

    async def test_date_and_dst(self):
        now = numbers.loads(await adapters.execute(self.tools["get_current_time"], {}))
        self.assertEqual(now["utc_offset"], "+00:00")
        args = {"date": "2024-03-01", "days": -1}
        result = numbers.loads(await adapters.execute(self.tools["date_calculate"], args))
        self.assertEqual(result, {"date": "2024-02-29"})
        route = self.tools["convert_timezone"]
        args = {"from_timezone": "America/New_York", "to_timezone": "UTC"}
        for stamp in ("2024-11-03T01:30", "2024-03-10T02:30", "2024-06-01T01:00+08:00"):
            with self.assertRaises(ToolError) as caught:
                await adapters.execute(route, {**args, "datetime": stamp})
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        for offset, hour in [("-04:00", "05"), ("-05:00", "06")]:
            result = numbers.loads(await adapters.execute(route, {**args, "datetime": "2024-11-03T01:30" + offset}))
            self.assertEqual(result["datetime"], f"2024-11-03T{hour}:30:00+00:00")

    async def test_historical_offsets_preserve_seconds_and_round_trip(self):
        route = self.tools["convert_timezone"]
        for zone, expected in (("Asia/Shanghai", "+08:05:43"), ("Africa/Monrovia", "-00:43:08")):
            with self.subTest(zone=zone):
                converted = numbers.loads(await adapters.execute(route, {
                    "datetime": "1900-01-01T00:00:00.123456Z", "from_timezone": "UTC", "to_timezone": zone,
                }))
                self.assertEqual(converted["utc_offset"], expected)
                self.assertTrue(converted["datetime"].endswith(expected))
                for suffix in (expected, expected.replace(":", "")):
                    restored = numbers.loads(await adapters.execute(route, {
                        "datetime": converted["datetime"].removesuffix(expected) + suffix,
                        "from_timezone": zone, "to_timezone": "UTC",
                    }))
                    self.assertEqual(restored["datetime"], "1900-01-01T00:00:00.123456+00:00")

    async def test_fractional_seconds_only_allow_redundant_zeros_beyond_microseconds(self):
        route = self.tools["convert_timezone"]
        args = {"from_timezone": "UTC", "to_timezone": "Asia/Shanghai"}
        for suffix in (".123456000Z", ",12345600+00:00", ".123456"):
            result = numbers.loads(await adapters.execute(route, dict(args, datetime="2026-12-13T00:00:00" + suffix)))
            self.assertEqual(result["datetime"], "2026-12-13T08:00:00.123456+08:00")
        for suffix in (".1234567Z", ",123456789+00:00", ".00000000001"):
            with self.assertRaises(ToolError) as error:
                await adapters.execute(route, dict(args, datetime="2026-12-13T00:00:00" + suffix))
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")

    async def test_offset_components_are_checked_before_normalization(self):
        route = self.tools["convert_timezone"]
        for zone, offset in (("Asia/Tokyo", "+08:60"), ("Asia/Tokyo", "+0860"),
                             ("Asia/Tokyo", "+08:59:60"), ("Asia/Tokyo", "+085960"),
                             ("America/New_York", "-04:60"), ("America/New_York", "-04:59:60")):
            with self.subTest(offset=offset), self.assertRaises(ToolError) as failure:
                await adapters.execute(route, {
                    "datetime": "2026-01-01T12:00:00" + offset, "from_timezone": zone, "to_timezone": "UTC",
                })
            self.assertEqual(failure.exception.code, "INVALID_ARGUMENT")
        for suffix in ("+09", "+0900", "+09:00", "+090000", "+09:00:00"):
            result = numbers.loads(await adapters.execute(route, {
                "datetime": "2026-01-01T12:00:00" + suffix, "from_timezone": "Asia/Tokyo", "to_timezone": "UTC",
            }))
            self.assertEqual(result["datetime"], "2026-01-01T03:00:00+00:00")

    async def test_shanghai_new_year_at_fixed_utc_time(self):
        stamp = "2026-12-31T16:30:00Z"
        instant = time_tools.dt.datetime.fromisoformat(stamp)
        zone = "Asia/Shanghai"
        expected = {"datetime": "2027-01-01T00:30:00+08:00", "timezone": zone, "utc_offset": "+08:00"}
        with patch.object(time_tools, "dt", wraps=time_tools.dt) as clock:
            clock.datetime.now.side_effect = instant.astimezone
            current = numbers.loads(await adapters.execute(self.tools["get_current_time"], {"timezone": zone}))
        self.assertEqual(current, expected)
        converted = numbers.loads(await adapters.execute(self.tools["convert_timezone"], {
            "datetime": stamp, "from_timezone": "UTC", "to_timezone": zone,
        }))
        self.assertEqual(converted, expected)
        previous = numbers.loads(await adapters.execute(self.tools["date_calculate"], {
            "date": converted["datetime"][:10], "days": -1,
        }))
        self.assertEqual(previous, {"date": "2026-12-31"})
        with self.assertRaises(ToolError) as caught:
            await adapters.execute(self.tools["get_current_time"], {"timezone": "Invalid/Timezone"})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIn("时区", caught.exception.message)
