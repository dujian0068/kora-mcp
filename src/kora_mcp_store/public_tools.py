"""Clients can browse published tool summaries without access to the server registry."""

from uuid import UUID, uuid5

from kora_mcp.adapters.mcp.privacy import Provider

from .records import source_tag


def public_tag(tool_id, source):
    # Do not hand the server's own write token, shared by its tools, to clients.
    return '"' + str(uuid5(UUID(tool_id), source)) + '"'


async def _visible_rows(conn, limit, after, group, q, tool_id, include_schema):
    clauses, args = ["true"], []
    for field, value in (("t.id=", tool_id), ("t.group_name=", group)):
        if value is not None:
            clauses.append(field + "%s")
            args.append(value)
    if q:
        clauses.append("(strpos(lower(t.name), lower(%s))>0 OR strpos(lower(t.description), lower(%s))>0)")
        args.extend((q, q))
    # Read the public schemas and edit conditions from the same published row.
    # A page of summaries must never load a page of potentially large schemas.
    columns = ", t.input_schema, t.output_schema" if include_schema and tool_id else ""
    sql = f"""
        SELECT t.id::text,t.name,t.group_name,t.kind,t.enabled,t.description,t.side_effects,
               t.write_token::text, coalesce(ms.write_token,s.write_token)::text AS source_token,
               t.source_key,s.endpoint_ref,ms.name AS server_name,ms.endpoint{columns}
        FROM kora_mcp.tool t
        LEFT JOIN kora_mcp.tool_source s USING(source_key,kind)
        LEFT JOIN kora_mcp.mcp_server ms ON ms.id=s.server_id
        WHERE """ + " AND ".join(clauses)
    # Only public matches may influence the cursor, even for records created
    # before the private server boundary was introduced.
    while True:
        query = sql + (" AND t.id>%s" if after else "") + " ORDER BY t.id LIMIT %s"
        params = [*args, after, limit] if after else [*args, limit]
        rows = await (await conn.execute(query, params)).fetchall()
        for row in rows:
            if row["kind"] == "mcp":
                try:
                    provider = (Provider(row["server_name"], row["endpoint"]) if row["server_name"]
                                else Provider.from_reference(row["endpoint_ref"]))
                    provider.project(row)
                except ValueError:
                    continue
                if q and not any(q.casefold() in row[k].casefold() for k in ("name", "description")):
                    continue
            yield row
        if len(rows) < limit:
            return
        after = rows[-1]["id"]


async def summaries(store, limit, *, after=None, group=None, q="", tool_id=None, include_schema=False):
    result, condition = [], None
    async with store._connection() as conn:
        async for row in _visible_rows(conn, limit + 1, after, group, q, tool_id, include_schema):
            if len(result) == limit:
                return result, result[-1]["id"], condition
            item = {k: row[k] for k in ("id", "name", "group_name", "kind", "enabled", "description", "side_effects")}
            if include_schema and tool_id:
                item["input_schema"] = row["input_schema"]
                if row["output_schema"] is not None:
                    item["output_schema"] = row["output_schema"]
            item["etag"] = '"' + row["write_token"] + '"'
            if row["source_token"]:
                original = source_tag(row["source_key"], row["kind"], row["source_token"], row["endpoint_ref"])
                item["source_etag"] = public_tag(row["id"], original)
                if tool_id:
                    condition = original
            result.append(item)
    return result, None, condition
