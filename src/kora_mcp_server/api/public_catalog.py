"""Explicit public projection for clients, separate from administrator routes."""

from starlette.responses import Response
from starlette.routing import get_route_path

from kora_mcp.core.errors import GatewayError
from kora_mcp_store.public_tools import summaries

from .identity import valid_id
from .management import Page, bad_request, page_response, query_params, resource_key


def unavailable():
    return GatewayError(404, "NOT_FOUND", "未找到资源。")


async def catalog(request):
    path = get_route_path(request.scope)
    store = request.app.state.store
    if path == "/tools" and request.method in ("GET", "HEAD"):
        params = query_params(request, ["group_name", "limit", "cursor", "q"])
        group = resource_key(params["group_name"]) if "group_name" in params else None
        q = params.get("q", "")
        if len(q) > 120 or "\x00" in q:
            raise bad_request("查询内容无效。")
        page = Page(request, ["public-catalog", group, q])
        rows, after, _ = await summaries(store, page.limit, after=page.position, group=group, q=q)
        return page_response(request, {"items": rows, "next_cursor": page.cursor(after)})
    key = path.removeprefix("/tools/")
    if not path.startswith("/tools/") or not valid_id(key) or request.method not in ("GET", "HEAD", "PATCH"):
        raise unavailable()
    params = query_params(request, [] if request.method == "PATCH" else ["include_schema"])
    include = params.get("include_schema", "false")
    if include not in ("true", "false"):
        raise bad_request("include_schema 只接受 true 或 false。")
    rows, _, condition = await summaries(store, 1, tool_id=key, include_schema=include == "true")
    if not rows:
        raise unavailable()
    item = rows[0]
    if request.method == "PATCH":
        return await _switch(request, item, condition)
    detail = {"id": key, "name": item["name"], "config": {
        k: item[k] for k in ("kind", "group_name", "description", "enabled", "side_effects",
                            "input_schema", "output_schema") if k in item
    }}
    if condition:
        detail["source_etag"] = item["source_etag"]
    response = page_response(request, detail, too_large="工具详情超过响应上限。")
    response.headers["ETag"] = item["etag"]
    return response


async def _switch(request, item, condition):
    from .transport import read_body

    await read_body(request)
    body = request.state.body
    if any(name in request.headers for name in ("if-none-match", "x-impact-token", "x-move-token")):
        raise bad_request("工具启停不接受额外的写入条件。")
    if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
        raise bad_request("只可切换已登记工具的开关。")
    for name, expected in (("if-match", item["etag"]), ("if-source-match", item.get("source_etag"))):
        values = request.headers.getlist(name)
        if not values and expected:
            raise GatewayError(428, "PRECONDITION_REQUIRED", "请先核对工具条件。")
        if values != ([expected] if expected else []):
            raise GatewayError(412, "PRECONDITION_FAILED", "工具配置已变化。")
    try:
        _, etag = await request.app.state.store.set_tool_enabled(
            item["name"], body["enabled"], item["etag"][1:-1], source_etag=condition, tool_id=item["id"],
        )
    except GatewayError as exc:
        raise GatewayError(exc.status, exc.code, "工具状态未更新，请核对网关配置。") from None
    return Response(status_code=204, headers={"ETag": f'"{etag}"'})
