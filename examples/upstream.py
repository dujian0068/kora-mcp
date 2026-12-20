"""Loopback-only demo upstream. The two API styles share a port for local testing."""

import json

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

server = FastMCP("sample-shipping", host="127.0.0.1", port=18766, stateless_http=True, json_response=True)


@server.custom_route("/orders/{order_id}", methods=["GET"])
async def order(request: Request):
    return JSONResponse({
        "order_id": request.path_params["order_id"],
        "status": "已发货" if request.query_params.get("lang") == "zh" else "shipped",
        "warehouse_internal_id": 42,
    })


@server.tool(structured_output=False)
def lookup(order_id: str) -> str:
    """按订单号查询物流状态（示例数据）。"""
    return json.dumps({"order_id": order_id, "delivery": "in_transit"}, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    server.run(transport="streamable-http")
