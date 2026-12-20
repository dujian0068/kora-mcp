"""Shared routing and visibility query for discovery, preflight and execution."""

from contextlib import aclosing

from kora_mcp.adapters.database import approval
from kora_mcp.adapters.mcp.privacy import Provider
from kora_mcp.core.errors import GatewayError

from . import records
from .upstreams import routing

_DEFINITION = "t.description, t.input_schema,"
# Omit only documentation-only remote inputs. All constraints, references
# and numeric metadata must pass the same checks on discovery and execution.
_EXECUTION = """
    CASE WHEN t.kind='mcp' AND s.server_id IS NULL THEN jsonb_build_object(
      'tool_id',t.id,'tool_tag',t.write_token,'source_tag',s.write_token,'group_tag',g.write_token
    ) END AS legacy_mcp,
    CASE WHEN t.kind IN ('local','database')
           OR t.input_schema - 'description' <> '{"type":"object"}'::jsonb
           OR jsonb_typeof(t.input_schema->'description') <> 'string'
         THEN t.input_schema END AS input_schema,
"""
_RESOLVE = """
    SELECT t.name, t.group_name, t.kind, t.source_key, t.enabled,
           t.timeout_ms, t.side_effects, {projection} t.output_schema, t.target,
           CASE WHEN s.server_id IS NOT NULL THEN jsonb_build_object(
             'id', s.server_id, 'tool_id', t.id, 'server_tag', ms.write_token, 'tool_tag', t.write_token,
             'group_tag', g.write_token, 'item_tag', mi.write_token, 'key_id', mk.key_id,
             'endpoint', ms.endpoint, 'server_name', ms.name
           ) END AS managed,
           CASE WHEN s.source_key IS NOT NULL AND s.server_id IS NULL THEN jsonb_build_object(
             'kind', s.kind, 'endpoint_ref', s.endpoint_ref,
             'secret_ref', s.secret_ref, 'options', s.options
           ) END AS source
    FROM kora_mcp.tool AS t
    JOIN kora_mcp.tool_group AS g USING (group_name)
    LEFT JOIN kora_mcp.tool_source AS s USING (source_key, kind)
""" + routing.JOINS + """
    WHERE {selection} AND t.enabled AND g.enabled
      AND (s.server_id IS NULL OR (ms.enabled AND mh.catalog_ready AND NOT mh.auth_blocked
           AND mh.last_error_code IS DISTINCT FROM 'KEY_UNAVAILABLE'
           AND mi.status='current' AND mk.key_id IS NOT NULL
           AND mi.definition->'read_only_hint' IS DISTINCT FROM to_jsonb(t.side_effects)))
      AND (t.kind<>'mcp' OR s.server_id IS NOT NULL OR s.secret_ref IS NOT NULL)
      AND (%s::text IS NULL OR t.group_name = %s)
      AND coalesce(s.options->>'binding_mode', 'shared') = 'shared'
"""


def query(*, by_id=False, execution=False, review=False):
    projection = _EXECUTION if execution else _DEFINITION
    if review:
        projection += "t.write_token AS test_tag, coalesce(ms.write_token, s.write_token) AS test_source_tag, "
    if by_id:
        return _RESOLVE.format(projection="t.id, " + projection, selection="t.id = ANY(%s::uuid[])")
    return _RESOLVE.format(projection=projection, selection="t.name = ANY(%s::text[])")


def _review(row, expected):
    """Compare the conditions from the open editor on the exact row being dispatched."""
    token, source_token = row.pop("test_tag"), row.pop("test_source_tag")
    source = row["source_key"]
    if source and expected[1] is None:
        raise GatewayError(428, "SOURCE_REQUIRED", "请带上工具详情中的来源 ETag。")
    if source:
        endpoint = (row.get("source") or {}).get("endpoint_ref")
        source_token = records.source_tag(source, row["kind"], source_token, endpoint)
    if (token, source_token) != expected:
        raise GatewayError(412, "PRECONDITION_FAILED", "工具或来源已变更，请重新打开工具详情后测试。")


async def lookup(store, keys, group, *, by_id, execution, review=None):
    if not keys:
        return {}
    routes = query(by_id=by_id, execution=execution, review=review is not None)
    sql = f"SELECT row_to_json(route)::text AS body FROM ({routes}) AS route"
    remaining, rows = records.read_budget(), {}
    # Streaming in single-row mode avoids buffering every selected schema
    # in libpq. Enforce the cumulative limit before decoding each next row.
    async with store._connection() as conn, conn.cursor() as cur:
        async with aclosing(cur.stream(sql, (keys, group, group))) as stream:
            async for record in stream:
                remaining -= len(record["body"].encode())
                if remaining < 0:
                    raise records.too_large()
                try:
                    row = records.load_record(record["body"])
                except GatewayError as exc:
                    if exc.code != "INVALID_CONFIG":
                        raise
                    # One incompatible legacy row does not invalidate this
                    # batch. Its bytes still count against the read budget.
                    continue
                if review is not None:
                    _review(row, review)
                if row.get("legacy_mcp"):
                    row["_store"] = store
                else:
                    row.pop("legacy_mcp", None)
                if managed := row.get("managed"):
                    if routing.connection_error(managed["endpoint"], managed["key_id"]):
                        continue
                    if execution:
                        row["_store"] = store
                else:
                    row.pop("managed", None)
                if row["kind"] == "mcp":
                    try:
                        provider = (Provider(managed["server_name"], managed["endpoint"]) if managed
                                    else Provider.from_reference(row["source"]["endpoint_ref"]))
                        provider.project(row)
                    except (KeyError, TypeError, ValueError):
                        continue
                if row["kind"] == "database":
                    row[approval.DIGEST] = row["target"].pop(approval.DIGEST, None)
                rows[row["id" if by_id else "name"]] = row
    return rows
