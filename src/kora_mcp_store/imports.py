"""Atomic bootstrap, discovery and reviewed configuration imports."""

import asyncio
import hmac
from contextlib import aclosing

from kora_mcp.adapters.database import approval
from kora_mcp.core.config import json_equal
from kora_mcp.core.errors import GatewayError

from . import records
from .conditions import policy_changed, signature
from .upstreams.storage import managed_only


def _preview_changed():
    return GatewayError(412, "PRECONDITION_FAILED", "导入正文或相关记录已变化，请重新预览。")


def _query_reviews(actions):
    """Make the approved tables and limits visible before YAML confirmation."""
    reviews = {}
    for resource, name, config, _ in actions:
        if resource != "tools" or config["kind"] != "database":
            continue
        key, query_id = config["source_key"], config["target"]["query_id"]
        if (key, query_id) not in reviews:
            info = approval.query_info(key, query_id)
            if not info or policy_changed(config):
                raise _preview_changed()
            reviews[key, query_id] = {"source_key": key, "query": info, "tools": []}
        reviews[key, query_id]["tools"].append(name)
    return list(reviews.values())


class RegistryImporter:
    def __init__(self, connection):
        self._connection = connection

    async def import_config(
        self, data: dict, *, update: bool = False, dry_run: bool = False, skip_existing: bool = False,
        preview_key: bytes | None = None, preview_token: str | None = None, preview_body: bytes | None = None,
    ) -> dict:
        if update and skip_existing:
            raise records.invalid("不能同时覆盖和跳过已有配置。")
        if update and not preview_key:
            raise GatewayError(428, "PREVIEW_REQUIRED", "覆盖导入需要确认预览。")
        if preview_token is not None and not preview_key:
            raise _preview_changed()
        if preview_key is not None and (not preview_key or (update and not dry_run and not preview_token)):
            raise _preview_changed()
        mode = "bootstrap" if skip_existing else "update" if update else "create"
        return await self._import(data, mode=mode, dry_run=dry_run, preview_key=preview_key,
                                  preview_token=preview_token, preview_body=preview_body)

    async def discover(self, data: dict, *, dry_run: bool = False) -> dict:
        return await self._import(data, mode="discovery", dry_run=dry_run)

    @staticmethod
    def _entries(data):
        if not isinstance(data, dict) or not data or data.keys() - records.TABLES.keys():
            raise records.invalid("配置根对象只支持 groups、sources 和 tools。")
        for resource in records.TABLES:
            entries = data.get(resource, {})
            if not isinstance(entries, dict) or not all(isinstance(key, str) for key in entries):
                raise records.invalid(f"{resource} 必须是按名称组织的对象。")
            if entries:
                yield resource, entries

    async def _missing(self, data):
        """Skip existing entries before parsing, including retired handlers."""
        missing, skipped = {}, 0
        entries = list(self._entries(data))
        async with self._connection() as conn:
            for resource, items in entries:
                table = records.TABLES[resource]
                result = await conn.execute(
                    f"SELECT {table.key} FROM {table.name} WHERE {table.key} = ANY(%s::text[])",
                    (list(items),),
                )
                existing = {row[table.key] for row in await result.fetchall()}
                skipped += len(existing)
                missing[resource] = {key: item for key, item in items.items() if key not in existing}
        return missing or data, skipped

    @staticmethod
    async def _check_bootstrap_parents(conn, data, tools):
        """Only successful inserts depend on the parents declared in this file."""
        for resource in ("sources", "groups"):
            table = records.TABLES[resource]
            declared = data.get(resource, {})
            keys = {tool[table.key] for tool in tools if tool[table.key] in declared}
            if not keys:
                continue
            # A concurrent startup can win ON CONFLICT even for parents that
            # were missing at first. Compare the final values under row locks.
            query = (f"SELECT {table.key}, {', '.join(table.fields)} FROM {table.name} "
                     f"WHERE {table.key} = ANY(%s::text[]) ORDER BY {table.key} FOR SHARE NOWAIT")
            async with conn.cursor() as cur, aclosing(cur.stream(query, (list(keys),))) as rows:
                async for row in rows:
                    key = row.pop(table.key)
                    keys.remove(key)
                    expected = records.validate(resource, key, declared[key])
                    if not json_equal(expected, records.validate(resource, key, row)):
                        raise GatewayError(412, "PRECONDITION_FAILED",
                                           f"新工具依赖的 {resource}.{key} 与启动文件不一致，已取消整批补录。")
            if keys:
                raise records.invalid(f"无法核对新工具依赖的 {resource}.{min(keys)}，已取消整批补录。")

    @classmethod
    def _prepare(cls, data, mode):
        pending = []
        for resource, entries in cls._entries(data):
            for key in sorted(entries):
                clean = records.validate(resource, key, entries[key])
                if mode == "discovery" and "enabled" in clean:
                    clean["enabled"] = False
                pending.append((resource, key, clean))
        return pending

    async def _import(self, data, *, mode, dry_run, preview_key=None, preview_token=None, preview_body=None):
        # Parsing and checking large schemas must not block MCP or hold a DB connection.
        declarations, skipped = data, 0
        inserted_tools = []
        if mode == "bootstrap":
            declarations, skipped = await self._missing(data)
        pending = await asyncio.to_thread(self._prepare, declarations, mode)
        stats = {"created": 0, "updated": 0, "skipped": skipped, "dry_run": dry_run}
        if mode == "discovery":
            stats["differences"] = {}
        async with self._connection(timeout=60) as conn, conn.transaction(force_rollback=dry_run):
            # Lock references and existing targets until the entire batch commits.
            # Later impact reads may see newly committed dependents, so the final
            # signature always covers the set actually affected by the writes.
            stamps, before_groups = await records.lock_references(conn, pending, update=mode == "update")
            if any(kind == "managed" for kind, _ in stamps):
                raise managed_only()
            planned_groups = {k: c["enabled"] for r, k, c in pending if r == "groups"}
            actions = []
            changed_sources, enabling_groups, will_enable = set(), set(), set()
            for resource, key, config in pending:
                table = records.TABLES[resource]
                if resource == "sources" and config["kind"] == "mcp" and mode == "bootstrap":
                    raise managed_only()
                if mode == "bootstrap":
                    # Another instance may insert a missing key after our first read.
                    created = await records.write(conn, table, key, config, "*", skip_existing=True)
                    stats["created" if created else "skipped"] += 1
                    if created and resource == "tools":
                        inserted_tools.append(config)
                    continue
                tool_id = stamps.get(("tool_id", key)) if resource == "tools" else None
                row = await records.read(conn, table, key, lock=True, tool_id=tool_id)
                current, expected = records.split_token(row) if row else ({}, "*")
                if resource == "sources":
                    if (current and current["endpoint_ref"] is None) or (
                            config["kind"] == "mcp" and (current.get("kind") != "mcp" or not config["secret_ref"])):
                        raise managed_only()
                if resource == "tools" and mode == "update" and stamps.get((resource, key), "*") != expected:
                    raise _preview_changed()
                stamps[(resource, key)] = expected
                if resource == "sources" and preview_key is not None:
                    stamps[("destination", key)] = records.source_tag(
                        key, config["kind"], expected, config["endpoint_ref"])
                if current and mode == "discovery":
                    changed = [k for k in config if k != "enabled" and not json_equal(config[k], current[k])]
                    if changed:
                        stats["differences"][f"{resource}.{key}"] = changed
                if current and (mode == "discovery" or json_equal(current, config)):
                    stats["skipped"] += 1
                    continue
                if current and mode != "update":
                    raise GatewayError(412, "PRECONDITION_FAILED",
                                       f"{resource}.{key} 已存在且配置不同，确认后显式允许更新。")
                if current and resource == "tools":
                    records.check_published(key, current, config)
                if current and resource == "sources":
                    changed_sources.add(key)
                if resource == "groups" and config["enabled"]:
                    enabling_groups.add(key)
                if resource == "tools" and config["enabled"]:
                    # Show both direct switch activations and tools that become
                    # visible by moving from a disabled group into an active one.
                    group = config["group_name"]
                    was_visible = (current.get("enabled") and before_groups.get(current["group_name"])
                                   and not policy_changed(current))
                    group_active = planned_groups.get(group, before_groups.get(group))
                    if not current.get("enabled") or (not was_visible and group_active):
                        will_enable.add(key)
                actions.append((resource, key, config, expected))
            if preview_key is not None:
                impact = await records.impact(conn, changed_sources, enabling_groups)
                affected = []
                group_sources = set()
                tool_changes = {k: c for r, k, c, _ in actions if r == "tools"}
                for row in impact:
                    name = row["name"]
                    stamps[("tools", name)] = str(row["write_token"])
                    if row["source_key"] in changed_sources:
                        affected.append(name)
                    # Explicitly changed tools were evaluated against their final
                    # group above. Only unchanged members follow the old group.
                    if row["group_name"] in enabling_groups and name not in tool_changes:
                        will_enable.add(name)
                        if row["source_key"]:
                            group_sources.add(row["source_key"])
                stamps.update(await records.lock_impact_sources(conn, group_sources))
                review = [pending, sorted(will_enable), affected]
                digest = signature(preview_key, preview_body, mode, review, stamps)
                if dry_run:
                    if mode == "update":
                        stats["tool_ids"] = {k: stamps["tool_id", k] for r, k, _, tag in actions
                                             if r == "tools" and tag != "*"}
                    stats.update(preview_token=digest, affected_tools=affected, will_enable=sorted(will_enable))
                elif (mode == "update" or preview_token is not None) and (
                    not isinstance(preview_token, str) or not preview_token.isascii()
                    or not hmac.compare_digest(digest, preview_token)
                ):
                    raise _preview_changed()
            if dry_run and (reviews := _query_reviews(actions)):
                stats["database_queries"] = reviews
            for resource, key, config, expected in actions:
                await records.write(conn, records.TABLES[resource], key, config, expected,
                                    tool_id=stamps.get(("tool_id", key)) if resource == "tools" else None)
                stats["created" if expected == "*" else "updated"] += 1
            # Validate against the final parent records, even for bootstrap races
            # or a YAML file that includes only tools. Failure rolls back all rows.
            if mode == "bootstrap":
                await self._check_bootstrap_parents(conn, data, inserted_tools)
                tools = inserted_tools
            else:
                tools = (c for r, _, c in pending if r == "tools")
            sources = {c["source_key"] for c in tools if c["source_key"]}
            await records.check_sources(conn, sources, enabling_groups, importing=True)
        return stats
