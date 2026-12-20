"""Discovery read model and atomic publication of explicitly selected tools."""

import asyncio

from psycopg import errors

from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.privacy import Provider
from kora_mcp.adapters.mcp.profiles import PROFILES
from kora_mcp.core.config import json_equal, valid_name
from kora_mcp.core.errors import GatewayError
from kora_mcp_store import records

from .routing import connection_error
from .storage import conflict, lock_server, many, missing, one, page_total, stale, state, tag

_FIELDS = ("description", "input_schema", "output_schema")
_MARKET_TOOLS = ("quote_stock_quote", "quote_market_snapshot", "quote_cur_kline", "quote_history_kline")
_ITEM = """
 SELECT i.id::text,i.server_id::text,i.remote_name,i.status,i.write_token AS item_token,
        s.prefix,s.enabled AS active,s.write_token AS source_token,h.auth_blocked,h.catalog_ready,h.last_error_code,
        t.id::text AS tool_id,t.name,t.write_token AS tool_token,t.group_name,t.enabled,t.side_effects,t.timeout_ms,
        i.definition->'read_only_hint' AS hint, s.endpoint,k.key_id,
        i.status='new' AND NOT EXISTS (
            SELECT FROM tool occupied WHERE occupied.name=s.prefix || i.remote_name
        ) AS can_suggest {details}
 FROM mcp_item i JOIN mcp_server s ON s.id=i.server_id
 LEFT JOIN mcp_server_secret k ON k.server_id=s.id
 JOIN mcp_server_state h ON h.server_id=s.id LEFT JOIN tool t ON t.id=i.tool_id
"""
_DETAILS = ", i.definition,t.description,t.input_schema,t.output_schema,s.name AS server_name"


def blocked(row):
    if not row["active"]:
        return "SERVER_DISABLED"
    if row["last_error_code"] == "KEY_UNAVAILABLE":
        return "KEY_UNAVAILABLE"
    if row["auth_blocked"]:
        return "AUTH_BLOCKED"
    if code := connection_error(row["endpoint"], row["key_id"]):
        return code
    if not row["catalog_ready"]:
        return "DISCOVERY_REQUIRED"
    if row["status"] == "missing":
        return "REMOTE_MISSING"
    if row["tool_id"] and row["hint"] is row["side_effects"]:
        return "SIDE_EFFECTS_CONFLICT"
    if row["status"] == "changed":
        return "UPDATE_REQUIRED"
    if row["status"] == "review":
        return "REVIEW_REQUIRED"
    return None


def _differences(old, new, path=""):
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            child = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key not in old or key not in new:
                yield child
            else:
                yield from _differences(old[key], new[key], child)
    elif not json_equal(old, new):
        yield path


def _item(row, detailed):
    name = row["prefix"] + row["remote_name"]
    published = None
    if row["tool_id"]:
        published = {k: row[k] for k in ("tool_id", "name", "group_name", "enabled", "side_effects", "timeout_ms")}
        published["tool_etag"] = tag(row["tool_token"])
    result = {k: row[k] for k in ("id", "server_id", "remote_name", "status")}
    result.update(suggested_name=name if row["can_suggest"] and valid_name(name) and name != "server_status" else None,
                  blocked_reason=blocked(row), published=published, item_etag=tag(row["item_token"]),
                  source_etag=tag(row["source_token"]))
    if detailed:
        definition = row["definition"]
        candidate = {k: definition[k] for k in (*_FIELDS, "read_only_hint")} if definition else None
        paths = []
        if published:
            published.update({k: row[k] for k in _FIELDS})
            if candidate:
                paths = list(_differences({k: row[k] for k in _FIELDS}, {k: candidate[k] for k in _FIELDS}))
                if (row["hint"] is row["side_effects"]
                        or definition.get("confirmed_hint", row["hint"]) is not row["hint"]):
                    paths.append("/read_only_hint")
        suggestion = None
        if candidate:
            provider = Provider(row["server_name"], row["endpoint"])
            suggestion = provider.suggested_description(candidate["description"])
        result.update(candidate=candidate, changed_paths=paths, suggested_description=suggestion)
    else:
        # The console can skip writes without loading every candidate's schema.
        result["read_only_hint"] = row["hint"]
    return result


async def item(db, iid):
    row = await one(db, _ITEM.format(details=_DETAILS) + " WHERE i.id=%s", (iid,))
    if not row:
        raise missing()
    return _item(row, True)


async def items(db, page, server_id, status, q, category=None, include_total=False):
    filters, params = ["true"], []
    if server_id:
        filters.append("i.server_id=%s")
        params.append(server_id)
    if status:
        filters.append("i.status=%s")
        params.append(status)
    if q:
        filters.append("(strpos(lower(i.remote_name),lower(%s))>0 OR strpos(lower(t.name),lower(%s))>0)")
        params.extend([q, q])
    if category in ("futu_quotes", "futu_market"):
        filters += ["s.endpoint=%s", "left(i.remote_name,6)='quote_'",
                    "i.definition->'read_only_hint'='true'::jsonb"]
        params.append(PROFILES["futu"].endpoint)
        if category == "futu_market":
            filters.append("i.remote_name = ANY(%s::text[])")
            params.append(list(_MARKET_TOOLS))
    total = await page_total(db, """mcp_item i JOIN mcp_server s ON s.id=i.server_id
        JOIN mcp_server_state h ON h.server_id=s.id LEFT JOIN tool t ON t.id=i.tool_id""",
                             filters, params, include_total)
    if page.position:
        filters.append("(i.server_id,i.remote_name,i.id)>(%s::uuid,%s,%s::uuid)")
        params.extend(page.position)
    sql = _ITEM.format(details="") + " WHERE " + " AND ".join(filters)
    rows = await many(db, sql + " ORDER BY i.server_id,i.remote_name,i.id LIMIT %s", (*params, page.limit + 1))
    data = [_item(row, False) for row in rows[:page.limit]]
    pos = [data[-1][k] for k in ("server_id", "remote_name", "id")] if len(rows) > page.limit else None
    return {"items": data, "next_cursor": page.cursor(pos), **total}


def _at(exc, index):
    exc.item_index = index
    return exc


async def publish(db, sid, expected, selections):
    groups = sorted({r["group_name"] for r in selections if r["action"] == "create"})
    found = await many(db, """SELECT group_name FROM tool_group WHERE group_name=ANY(%s::text[])
                            ORDER BY group_name FOR SHARE""", (groups,))
    available = {r["group_name"] for r in found}
    server = await lock_server(db, sid, expected)
    health = await state(db, sid)
    if not server["enabled"]:
        raise conflict("SERVER_DISABLED", "服务器已停用。")
    if health["last_error_code"] == "KEY_UNAVAILABLE":
        raise security.key_error()
    if health["auth_blocked"] or not health["catalog_ready"]:
        raise conflict("DISCOVERY_REQUIRED", "须先完成一次可用的完整发现。")
    source = await one(db, """SELECT s.source_key,k.key_id,k.nonce,k.ciphertext FROM tool_source s
                            JOIN mcp_server_secret k USING(server_id) WHERE server_id=%s""", (sid,))
    if not source:
        raise stale()
    credential = security.credential({**server, **source})
    security.check_host(server["endpoint"])
    rows = await many(db, """SELECT * FROM mcp_item WHERE server_id=%s AND id=ANY(%s::uuid[])
                          ORDER BY id FOR UPDATE""", (sid, [s["item_id"] for s in selections]))
    candidates = {str(r["id"]): r for r in rows}
    tools = await many(db, """SELECT id,write_token,name,enabled,timeout_ms,group_name,side_effects,source_key,
                            target->>'remote_name' AS remote_name FROM tool
                            WHERE id=ANY(%s::uuid[]) ORDER BY id FOR UPDATE""",
                       ([r["tool_id"] for r in rows if r["tool_id"]],))
    existing = {str(t["id"]): t for t in tools}
    provider = Provider(server["name"], server["endpoint"])
    results = []
    for index, choice in enumerate(selections):
        try:
            candidate = candidates.get(choice["item_id"])
            if not candidate or tag(candidate["write_token"]) != choice["item_etag"]:
                raise stale()
            definition = candidate["definition"]
            if not definition:
                raise conflict("DISCOVERY_REQUIRED", "该工具当前不可见。")
            create = choice["action"] == "create"
            if create:
                if candidate["status"] != "new" or candidate["tool_id"]:
                    raise conflict("BINDING_CONFLICT", "该发现项已登记。")
                security.check_public_fields(credential, choice["name"], choice["group_name"])
                if choice["group_name"] not in available:
                    raise records.invalid("请指定已登记的工具分组。")
                name = choice["name"]
                effects = choice["side_effects"]
                values = {"group_name": choice["group_name"], "enabled": False, "timeout_ms": server["timeout_ms"]}
            else:
                tool = existing.get(choice["tool_id"])
                if (not tool or tool["id"] != candidate["tool_id"]
                        or tool["source_key"] != source["source_key"]
                        or tool["remote_name"] != candidate["remote_name"]
                        or tag(tool["write_token"]) != choice["tool_etag"]):
                    raise stale()
                if candidate["status"] not in ("review", "changed"):
                    raise conflict("BINDING_CONFLICT", "当前没有待确认的变更。")
                name, effects = tool["name"], tool["side_effects"]
                values = {k: tool[k] for k in ("group_name", "enabled", "timeout_ms")}
            if definition["read_only_hint"] is effects:
                raise conflict("SIDE_EFFECTS_CONFLICT", "远程读写提示与所选或已发布属性冲突。")
            values.update(kind="mcp", source_key=source["source_key"], side_effects=effects,
                          target={"remote_name": candidate["remote_name"]},
                          **{k: definition[k] for k in _FIELDS})
            if "public_description" in choice:
                security.check_public_fields(credential, choice["public_description"])
                values["description"] = choice["public_description"]
            if provider.contains(values["description"]):
                raise records.invalid("工具描述含上游标识，请单独填写公开描述。")
            try:
                provider.public_schemas(values)
            except ValueError:
                raise records.invalid("输入或输出参数的字段名或约束含上游标识，请核对工具声明。") from None
            clean = await asyncio.to_thread(records.validate, "tools", name, values)
            if create:
                # Updates keep both the current value and the operator's choice of mode.
                clean["inherit_timeout"] = True
            saved, tool_token = await records.write(
                db, records.TABLES["tools"], name, clean, "*" if create else str(tool["write_token"]),
                tool_id=choice.get("tool_id"), return_id=True,
            )
            updated = await one(db, """UPDATE mcp_item SET tool_id=%s,status='current',updated_at=now(),
                                     definition=definition-'confirmed_hint'
                                     WHERE id=%s RETURNING write_token""", (saved["id"], candidate["id"]))
            results.append(dict(item_id=choice["item_id"], item_etag=tag(updated["write_token"]),
                                tool_id=saved["id"], tool_etag=tag(tool_token), name=name,
                                enabled=saved["enabled"], status="current"))
        except errors.UniqueViolation:
            raise _at(conflict("NAME_CONFLICT", "公开名已登记。"), index) from None
        except GatewayError as exc:
            raise _at(exc, index)
    return {"items": results, "source_etag": expected}
