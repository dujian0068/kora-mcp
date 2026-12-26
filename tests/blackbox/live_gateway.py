"""Opt-in black-box checks for an isolated local gateway seeded with examples/local.yaml.

Set MCP_TEST_URL to its base URL and provide both MCP_TOKEN and MCP_ADMIN_TOKEN.
Run with .venv/bin/python tests/blackbox/live_gateway.py -v. No registry writes.
"""

import asyncio
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import simplejson
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

CATALOG = "/admin/v1/tools"
RESOLVE = "/agent/v1/tools/resolve"
SELECT = "X-MCP-Tool-Names"
VERSION = "2025-11-25"
CALC = {"name": "calculator", "arguments": {"expression": "(2+3)*4", "precision": 2}}


class LiveGateway(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for key in ("MCP_TEST_URL", "MCP_TOKEN", "MCP_ADMIN_TOKEN"):
            if not os.environ.get(key):
                raise ValueError(f"Set {key} for the isolated test gateway")
        url = httpx.URL(os.environ["MCP_TEST_URL"])
        if (
            url.host != "127.0.0.1"
            or url.scheme != "http"
            or url.path != "/"
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError("Use an isolated http://127.0.0.1:<port> gateway")
        cls.client_token = "Bearer " + os.environ["MCP_TOKEN"]
        cls.admin_token = "Bearer " + os.environ["MCP_ADMIN_TOKEN"]
        cls.http = httpx.Client(base_url=url, trust_env=False, timeout=10)
        cls.addClassCleanup(cls.http.close)
        cls.ids = count(1)

    def request(self, path, method="GET", *, status=200, headers=None, **kwargs):
        auth = {"Authorization": self.client_token}
        response = self.http.request(method, path, headers={**auth, **(headers or {})}, **kwargs)
        self.assertEqual(response.status_code, status, path)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(UUID(response.headers["x-request-id"]).version, 4)
        return response

    def rpc(self, method, params=None, *, names=None, suffix="", status=200, rid=None):
        message = {"jsonrpc": "2.0", "method": method, "id": next(self.ids) if rid is None else rid}
        if params is not None:
            message["params"] = params
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}
        if names is not None:
            headers[SELECT] = names
        headers["Content-Type"] = "application/json"
        body = simplejson.dumps(message, use_decimal=True, allow_nan=False).encode()
        resp = self.request("/mcp" + suffix, "POST", headers=headers, content=body, status=status)
        result = resp.json()
        if "jsonrpc" in result:
            self.assertEqual(result["id"], message["id"])
        if "error" in result:
            self.assertEqual(result["error"]["data"]["request_id"], resp.headers["x-request-id"])
        if result.get("result", {}).get("isError"):
            self.assertEqual(
                json.loads(result["result"]["content"][0]["text"])["request_id"], resp.headers["x-request-id"]
            )
        return result

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})["result"]
        data = json.loads(result["content"][0]["text"])
        if not result["isError"]:
            self.assertEqual(data, result["structuredContent"])
        return data

    def test_probes(self):
        for path, expected in (("/healthz", "ok"), ("/readyz", "ready")):
            r = self.http.get(path)
            self.assertEqual((r.status_code, r.json()), (200, {"status": expected}))

    def test_sdk(self):
        async def check():
            headers = {"Authorization": self.client_token, SELECT: "calculator"}
            async with asyncio.timeout(15), httpx.AsyncClient(trust_env=False, headers=headers) as http:
                async with streamable_http_client(str(self.http.base_url.join("/mcp")), http_client=http) as streams:
                    async with ClientSession(*streams[:2]) as session:
                        self.assertEqual((await session.initialize()).serverInfo.name, "kora-mcp")
                        await session.send_ping()
                        self.assertEqual([t.name for t in (await session.list_tools()).tools], ["calculator"])
                        result = await session.call_tool(**CALC)
                        self.assertFalse(result.isError)
                        self.assertEqual(json.loads(result.content[0].text), {"value": "20.00", "precision": 2})

        asyncio.run(check())

    def test_auth(self):
        self.assertEqual(self.http.get(CATALOG).status_code, 401)
        self.request("/admin/v1/groups", status=404)
        self.request("/admin/v1/groups", headers={"Authorization": self.admin_token})
        for path in ("/mcp", RESOLVE):
            self.request(path, "POST", json={}, headers={"Authorization": self.admin_token}, status=401)

    def test_notification(self):
        r = self.request(
            "/mcp",
            "POST",
            status=202,
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        self.assertEqual(r.content, b"")

    def test_ping_ids(self):
        for rid in [0, -1, 9007199254740993, "001", "测试"]:
            with self.subTest(rid=rid):
                self.assertEqual(self.rpc("ping", rid=rid)["result"], {})

    def test_discovery_and_group(self):
        self.assertEqual(self.rpc("tools/list")["result"]["tools"], [])
        names = "date_calculate,calculator,parse_document,qa_unknown"
        found = self.rpc("tools/list", names=names)["result"]["tools"]
        self.assertEqual([t["name"] for t in found], ["date_calculate", "calculator"])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in found))
        single = self.rpc("tools/list", names=names, suffix="?group=math")["result"]["tools"]
        self.assertEqual([t["name"] for t in single], ["calculator"])

    def test_selection_limits(self):
        for names in ("", "calculator,calculator", "calculator,,date_calculate"):
            self.assertEqual(self.rpc("tools/list", names=names, status=400)["code"], "INVALID_NAMES")
        names = ",".join("t" + str(n) for n in range(50))
        self.assertEqual(self.rpc("tools/list", names=names)["result"]["tools"], [])
        self.assertEqual(self.rpc("tools/list", names=names + ",t50", status=413)["code"], "TOO_MANY_NAMES")

    def test_call_scope(self):
        for scope in ({"names": "date_calculate"}, {"suffix": "?group=time"}):
            error = self.rpc("tools/call", CALC, **scope)["error"]
            self.assertEqual((error["code"], error["data"]["code"]), (-32602, "TOOL_UNAVAILABLE"))
        for name in ("qa_unknown", "parse_document"):
            self.assertEqual(self.rpc("tools/call", {"name": name})["error"]["data"]["code"], "TOOL_UNAVAILABLE")

    def test_invalid_rpc(self):
        for method, params, code in [
            ("qa/unknown", {}, -32601),
            ("tools/list", {"cursor": "a"}, -32602),
            ("tools/call", {**CALC, "arguments": []}, -32602),
        ]:
            self.assertEqual(self.rpc(method, params)["error"]["code"], code)
        for raw in (b"{", b'{"id":1,"id":2}', b'{"n":NaN}'):
            r = self.request("/mcp", "POST", headers={"Content-Type": "application/json"}, content=raw, status=400)
            self.assertEqual(r.json()["error"]["code"], -32700)

    def test_body_limit(self):
        raw = b'{"jsonrpc":"2.0","id":42,"method":"ping"}'
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        payload = raw.ljust(1024**2)
        self.assertEqual(self.request("/mcp", "POST", headers=headers, content=payload).json()["result"], {})
        self.request("/mcp", "POST", headers=headers, content=payload + b" ", status=413)

    def test_public_catalog(self):
        page = self.request(CATALOG, params={"limit": 2}).json()
        self.assertEqual(len(page["items"]), 2)
        self.assertTrue(page["next_cursor"])
        params = {"limit": 2, "cursor": page["next_cursor"]}
        second = self.request(CATALOG, params=params).json()
        self.assertEqual(len({t["id"] for t in page["items"] + second["items"]}), 4)
        self.request(CATALOG, params={**params, "group_name": "time"}, status=400)
        row = self.request(CATALOG, params={"q": "calculator"}).json()["items"][0]
        path = CATALOG + "/" + row["id"]
        brief = self.request(path)
        self.assertEqual(brief.headers["etag"], row["etag"])
        self.assertEqual(set(brief.json()["config"]), {"kind", "group_name", "description", "enabled", "side_effects"})
        config = self.request(path + "?include_schema=true").json()["config"]
        self.assertIn("expression", config["input_schema"]["required"])
        self.assertNotIn("target", config)

    def test_resolve(self):
        ids = {r["name"]: r["id"] for r in self.request(CATALOG).json()["items"]}
        keys = [ids["calculator"], str(uuid4()), ids["parse_document"], ids["date_calculate"]]
        reply = self.request(RESOLVE, "POST", json={"ids": keys}).json()
        self.assertFalse(reply["all_valid"])
        self.assertEqual([r["id"] for r in reply["items"]], keys)
        self.assertEqual([r["valid"] for r in reply["items"]], [True, False, False, True])
        for row in reply["items"][1:3]:
            self.assertEqual(row, {"id": row["id"], "valid": False, "code": "TOOL_UNAVAILABLE"})
        many = [str(uuid4()) for _ in range(50)]
        self.assertEqual(len(self.request(RESOLVE, "POST", json={"ids": many}).json()["items"]), 50)
        for bad in ([], [keys[0], keys[0]], ["calculator"]):
            self.request(RESOLVE, "POST", status=400, json={"ids": bad})
        self.request(RESOLVE, "POST", status=413, json={"ids": many + keys[:1]})

    def test_console_call(self):
        headers = {"Authorization": self.admin_token}
        rows = self.request(CATALOG, headers=headers, params={"q": "calculator"}).json()["items"]
        row = next(r for r in rows if r["name"] == "calculator")
        url = f"{CATALOG}/{row['id']}/test"
        body = {"arguments": CALC["arguments"]}
        self.request(url, "POST", headers=headers, json=body, status=428)
        self.request(url, "POST", headers={**headers, "If-Match": f'"{uuid4()}"'}, json=body, status=412)
        r = self.request(url, "POST", headers={**headers, "If-Match": row["etag"]}, json=body)
        self.assertEqual(r.json()["request_id"], r.headers["x-request-id"])
        self.assertEqual(json.loads(r.json()["result"]["content"][0]["text"]), {"value": "20.00", "precision": 2})

    def test_failure_correlation(self):
        data = self.call("calculator", expression="1/0")
        self.assertEqual(data["code"], "INVALID_ARGUMENT")
        headers = {"Authorization": self.admin_token}
        errors = self.request("/admin/v1/tool-failures", headers=headers).json()["items"]
        row = next(item for item in errors if item["request_id"] == data["request_id"])
        self.assertEqual(row["failure"], data["code"])
        self.assertNotIn("1/0", json.dumps(row))

    def test_decimal(self):
        for expr, digits, expected in [("0.1+0.2", 2, "0.30"), ("-2.5", 0, "-3"), ("1/3", 18, "0." + "3" * 18)]:
            self.assertEqual(self.call("calculator", expression=expr, precision=digits)["value"], expected)
        for expr, digits in [("1/0", 2), ("0", 19), ("0", True), ("1" * 513, 2)]:
            self.assertEqual(self.call("calculator", expression=expr, precision=digits)["code"], "INVALID_ARGUMENT")

    def test_finance_examples_through_registered_routes(self):
        cases = {
            "calculate_valuation": ("valuation-scenarios", "valuation-models"),
            "calculate_market_metrics": ("market",),
            "simulate_portfolio": ("portfolio", "portfolio-fx"),
            "calculate_performance": ("performance",),
        }
        tools = self.rpc("tools/list", names=",".join(cases))["result"]["tools"]
        self.assertCountEqual([tool["name"] for tool in tools], cases)
        for name, files in cases.items():
            for filename in files:
                with self.subTest(example=filename):
                    path = Path(__file__).resolve().parents[2] / "examples" / "finance" / (filename + ".json")
                    arguments = simplejson.loads(path.read_bytes(), use_decimal=True)
                    payload = self.call(name, **arguments)
                    self.assertEqual(payload["status"], "partial" if filename == "market" else "ok")

    def test_calendar(self):
        self.assertEqual(self.call("date_calculate", date="2024-03-01", days=-1), {"date": "2024-02-29"})
        for date in ("2023-02-29", "9999-12-31"):
            self.assertEqual(self.call("date_calculate", date=date, days=1)["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.call("get_current_time", timezone="Asia/Shanghai")["utc_offset"], "+08:00")

    def test_dst(self):
        args = {"from_timezone": "America/New_York", "to_timezone": "UTC"}
        for val in ("2024-03-10T02:30", "2024-11-03T01:30"):
            self.assertEqual(self.call("convert_timezone", datetime=val, **args)["code"], "INVALID_ARGUMENT")
        for offset, hour in [("-04:00", "05"), ("-05:00", "06")]:
            result = self.call("convert_timezone", datetime="2024-11-03T01:30" + offset, **args)
            self.assertEqual(result["datetime"], f"2024-11-03T{hour}:30:00+00:00")

    def test_concurrent_requests(self):
        def worker(i):
            if i % 2:
                tool = "date_calculate" if i % 4 == 1 else "calculator"
                tools = self.rpc("tools/list", names=tool)["result"]["tools"]
                self.assertEqual([t["name"] for t in tools], [tool])
            else:
                value = self.call("calculator", expression=f"{i}+1", precision=0)
                self.assertEqual(value["value"], str(i + 1))

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(worker, range(60)))


if __name__ == "__main__":
    unittest.main()
