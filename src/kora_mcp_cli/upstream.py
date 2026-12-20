"""Operator-only server, discovery, and deliberate publication commands."""

from uuid import UUID

from kora_mcp.core.errors import GatewayError


def add_command(commands):
    parser = commands.add_parser("upstream", help="在网关管理上游服务器和工具")
    sub = parser.add_subparsers(dest="action", required=True)
    servers = sub.add_parser("list", help="查看服务器")
    items = sub.add_parser("tools", help="查看已发现工具")
    items.add_argument("server_id", type=UUID)
    for section in (servers, items):
        section.add_argument("--search", help="按名称过滤")
        section.add_argument("--cursor", help="上一页的 next_cursor")
    sub.add_parser("show", help="核对发现项声明及变更").add_argument("item_id", type=UUID)
    for action, help_text in (("probe", "测试连接"), ("discover", "重新发现"), ("disable", "停用服务器"),
                              ("enable", "测试并启用服务器")):
        command = sub.add_parser(action, help=help_text)
        command.add_argument("server_id", type=UUID)
        if action == "enable":
            command.add_argument("--confirm-count", type=int, help="确认已经核对的关联工具数")
    publish = sub.add_parser("publish", help="登记一个已核对的只读工具")
    publish.add_argument("--name", required=True, help="公开工具名，可沿用上游工具名，须在网关内唯一")
    publish.add_argument("--group", required=True, help="已有分组")
    publish.add_argument("--read-only", required=True, action="store_true", help="确认工具只读")
    publish.add_argument("--enable", action="store_true", help="登记后立即启用此工具")
    confirm = sub.add_parser("confirm", help="复核已登记工具的上游变更，保留原工具 ID 与开关")
    for section in (publish, confirm):
        section.add_argument("item_id", type=UUID)
        section.add_argument("--description", required=True, help="不含供应商信息的公开描述")
        section.add_argument("--item-etag", help="要求匹配已查看的发现项条件，可省略外层双引号")


async def _publish(args, api):
    item = await api("GET", "mcp-items/" + str(args.item_id))
    if args.item_etag and item["item_etag"] != '"' + args.item_etag.strip('"') + '"':
        raise GatewayError(412, "PRECONDITION_FAILED", "发现结果已变化，请重新核对。")
    choice = dict(item_id=item["id"], item_etag=item["item_etag"], public_description=args.description)
    if args.action == "publish":
        if item["status"] != "new" or not item["candidate"] or item["candidate"]["read_only_hint"] is False:
            raise GatewayError(409, "BINDING_CONFLICT", "只能选择待登记且无写入提示的工具。")
        choice.update(action="create", name=args.name, group_name=args.group, side_effects=False)
    else:
        if item["status"] not in ("changed", "review") or not item["published"]:
            raise GatewayError(409, "BINDING_CONFLICT", "当前没有待确认的变更。")
        choice.update(action="update", tool_id=item["published"]["tool_id"], tool_etag=item["published"]["tool_etag"])
    path = "mcp-servers/" + item["server_id"] + "/publications"
    result = await api("POST", path, {"items": [choice]}, {"If-Source-Match": item["source_etag"]})
    tool, = result["items"]
    if args.action == "publish" and args.enable:
        path = "tools/" + str(UUID(tool["tool_id"]))
        record = await api("GET", path)
        if (record.get("name") != tool["name"] or record.get("id") != tool["tool_id"]
                or record.get("server_id") != item["server_id"]):
            raise GatewayError(409, "BINDING_CONFLICT", "工具已登记，未能确认启用路径，请在网关查看。")
        await api("PATCH", path, {"enabled": True}, {
            "If-Match": tool["tool_etag"], "If-Source-Match": result["source_etag"],
        })
        tool["enabled"] = True
    return {key: tool[key] for key in ("tool_id", "name", "enabled")}


async def operate(args, api):
    action = args.action
    if action in ("list", "tools"):
        params = {"limit": 50}
        if args.search:
            params["q"] = args.search
        if args.cursor:
            params["cursor"] = args.cursor
        if action == "tools":
            params["server_id"] = str(args.server_id)
        return await api("GET", "mcp-items" if action == "tools" else "mcp-servers", params=params)
    if action == "show":
        return await api("GET", "mcp-items/" + str(args.item_id))
    if action in ("publish", "confirm"):
        return await _publish(args, api)
    path = "mcp-servers/" + str(args.server_id)
    server = await api("GET", path)
    headers = {"If-Match": server["etag"]}
    if action == "disable":
        return await api("PATCH", path + "/enabled", {"enabled": False}, headers)
    if action == "enable" and server["enabled"]:
        raise GatewayError(409, "SERVER_ENABLED", "服务已启用，需要更新清单时请用 discover。")
    job = await api("POST", path + "/jobs", {"kind": "probe" if action == "enable" else action}, headers)
    done = await api.wait(job["id"])
    if action != "enable":
        return done
    impact = await api("POST", path + "/impact", {"action": "enable"}, headers)
    if impact["affected_count"] and impact["affected_count"] != args.confirm_count:
        count = impact["affected_count"]
        raise GatewayError(409, "REVIEW_REQUIRED", f"请先核对 {count} 个关联工具，再传入 --confirm-count {count}。")
    headers["X-Impact-Token"] = impact["impact_token"]
    enabled = await api("PATCH", path + "/enabled", {"enabled": True}, headers)
    return await api.wait(enabled["job_id"])
