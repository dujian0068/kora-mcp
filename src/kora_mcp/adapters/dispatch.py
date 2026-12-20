"""Route validation, deployment checks and one-shot execution."""

import asyncio
import re
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import BoundedSemaphore, Event, Lock

import httpx

from kora_mcp import local
from kora_mcp.core import numbers
from kora_mcp.core.config import check_tool_schema
from kora_mcp.core.errors import GatewayError, InvalidRoute, ToolError
from kora_mcp.local.context import current_tool_name

from . import database, diagnostics, http, outbound
from .database import approval
from .mcp import legacy, managed
from .mcp.privacy import Provider
from .output import process_output, validate_output

# Deployment checks can touch slow mounts. Keep them out of both execution
# pools, including while a timed-out filesystem operation is still running.
_checks = ThreadPoolExecutor(max_workers=8, thread_name_prefix="kora-config")
_check_slots = BoundedSemaphore(64)
_HANDLER_WORKERS = 2
_HANDLER_CAPACITY = 16
_check_lock = Lock()
_tickets: dict[str, list[Future[None]]] = {}
_PREFLIGHT_SECONDS = 1.0


def validate_target(kind: str, target: dict) -> dict | http.HttpTarget | database.DatabaseTarget:
    if not isinstance(target, dict):
        raise ValueError("需要工具目标对象")
    if kind == "local":
        if set(target) != {"handler"} or not local.has_handler(target["handler"]):
            raise ValueError("需要已安装的本地处理器")
    elif kind == "http":
        return http.HttpTarget.model_validate(target)
    elif kind == "database":
        return database.DatabaseTarget.model_validate(target)
    elif kind == "mcp":
        name = target.get("remote_name")
        if set(target) != {"remote_name"} or not isinstance(name, str) or not re.fullmatch(r"\S{1,128}", name):
            raise ValueError("需要有效的上游工具名")
    else:
        raise ValueError("未安装该工具适配器")
    return target


def _resolve_route(route: dict):
    """Check the selected record before any handler or upstream can run."""
    try:
        kind = route["kind"]
        target = validate_target(kind, route["target"])
        if route.get("input_schema") is not None:
            check_tool_schema(route["input_schema"])
        if kind == "local":
            if (route.get("source") is not None or route.get("source_key") is not None
                    or not local.input_matches(target["handler"], route["input_schema"], route["side_effects"])):
                raise ValueError
            connection = (None, None)
        elif kind == "database":
            database.check_tool(route["source_key"], target, route["input_schema"], route["side_effects"])
            policy = database.resolve(route["source_key"], route["source"])
            if not approval.matches(policy.source_key, target.query_id, route.get(approval.DIGEST), policy.binding):
                raise ValueError
            connection = (policy, None)
        elif kind == "mcp" and route.get("managed"):
            connection = (None, None)
        else:
            connection = outbound.resolve_connection(kind, route["source"], route["source_key"])
    except (KeyError, TypeError, ValueError, httpx.InvalidURL):
        raise InvalidRoute("TOOL_UNAVAILABLE", "工具运行配置不可用") from None
    if route.get("output_schema") is not None:
        try:
            check_tool_schema(route["output_schema"])
        except ValueError:
            raise InvalidRoute("OUTPUT_INVALID", "输出声明或引用无效") from None
    return target, connection


def available(route: dict, *, check_deployment=True) -> bool:
    """Check deployment state only. In particular, never open a socket here."""
    try:
        _resolve_route(route)
        return not check_deployment or route["kind"] != "local" or local.configured(route["target"]["handler"])
    except ToolError:
        return False


def _reserve(handler: str, slots: BoundedSemaphore) -> Future[None] | None:
    # The first two tickets may submit work. Others wait outside the pool, so
    # a slow mount cannot consume all workers or fill the entire global queue.
    with _check_lock:
        queue = _tickets.get(handler, [])
        if len(queue) >= _HANDLER_CAPACITY or not slots.acquire(blocking=False):
            return None
        ticket = Future()
        if len(queue) < _HANDLER_WORKERS:
            ticket.set_result(None)
        queue.append(ticket)
        _tickets[handler] = queue
        return ticket


def _release(handler: str, ticket: Future[None], slots: BoundedSemaphore) -> None:
    # This can run on any worker or event loop. A ticket signals only admission,
    # never another request's configuration result.
    with _check_lock:
        queue = _tickets[handler]
        queue.remove(ticket)
        slots.release()
        if not queue:
            del _tickets[handler]
        elif len(queue) >= _HANDLER_WORKERS:
            next_ticket = queue[_HANDLER_WORKERS - 1]
            if not next_ticket.done():
                next_ticket.set_result(None)


async def _configured(handler: str, *, preflight: bool) -> bool | None:
    if not local.needs_check(handler):
        return True
    slots = _check_slots
    ticket = _reserve(handler, slots)
    if ticket is None:
        if preflight:
            return None
        raise ToolError("TOOL_UNAVAILABLE", "配置检查繁忙，请稍后重试。")
    expired = Event()
    job = None

    def check():
        return not expired.is_set() and local.configured(handler)

    # Execution already has its own absolute tool deadline. Discovery checks
    # run concurrently so a slow handler does not hide unrelated results.
    try:
        async with asyncio.timeout(_PREFLIGHT_SECONDS if preflight else None):
            if not ticket.done():
                await asyncio.shield(asyncio.wrap_future(ticket))
            job = _checks.submit(copy_context().run, check)
            job.add_done_callback(lambda _: _release(handler, ticket, slots))
            # Cancelling a queued Future releases its callbacks immediately
            # but leaves its work item in the executor's unbounded queue.
            # Keep the slot until dequeued, then skip the expired check.
            return await asyncio.shield(asyncio.wrap_future(job))
    except TimeoutError:
        return None
    finally:
        if job is None:
            _release(handler, ticket, slots)
        else:
            expired.set()


async def available_routes(rows: dict, *, require_complete=False) -> dict:
    """Check each deployment once per selected batch, even with multiple aliases."""
    valid = await asyncio.to_thread(lambda: {
        key: row for key, row in rows.items() if available(row, check_deployment=False)
    })
    handlers = {key: row["target"]["handler"] for key, row in valid.items() if row["kind"] == "local"}
    checks = list(dict.fromkeys(h for h in handlers.values() if local.needs_check(h)))
    if not checks:
        return valid
    ready = await asyncio.gather(*(_configured(h, preflight=True) for h in checks))
    if require_complete and None in ready:
        raise GatewayError(503, "CHECK_UNAVAILABLE", "暂时无法确认工具配置，请稍后重试。")
    unavailable = {h for h, ok in zip(checks, ready) if not ok}
    return {key: row for key, row in valid.items() if handlers.get(key) not in unavailable}


def _prepare_call(route: dict, arguments: dict):
    try:
        numbers.require_exact(arguments)
    except (ValueError, RecursionError):
        raise ToolError("INVALID_ARGUMENT", "小数必须使用有限的 Decimal。") from None
    return _resolve_route(route)


async def execute(route: dict, arguments: dict) -> str:
    target, (endpoint, token) = await process_output(_prepare_call, route, arguments)
    kind = route["kind"]
    if kind == "mcp" and route.get("managed"):
        return await managed.execute(route, arguments)
    diagnostics.stage("initialize" if kind == "mcp" else kind)
    if kind == "local" and not await _configured(target["handler"], preflight=False):
        raise InvalidRoute("TOOL_UNAVAILABLE", "工具运行配置不可用")
    try:
        if kind == "local":
            scope = current_tool_name.set(route.get("name"))
            try:
                result = await local.invoke(target["handler"], arguments)
            finally:
                current_tool_name.reset(scope)
        elif kind == "http":
            result = await http.invoke(endpoint, token, target, arguments)
        elif kind == "database":
            result = await database.invoke(endpoint, target, arguments, route["input_schema"])
        else:
            async def check_legacy(request):
                # A live takeover can retire this environment binding mid-handshake.
                old = route["legacy_mcp"]
                key = old["tool_id"]
                fresh = await route["_store"].resolve_ids([key], execution=True)
                if fresh.get(key, {}).get("legacy_mcp") != old:
                    raise InvalidRoute("TOOL_UNAVAILABLE", "存量 MCP 路由已经变更。")

            result = await legacy.invoke(endpoint, token, target["remote_name"], arguments,
                                      guard=check_legacy if route.get("legacy_mcp") else None)
            if route.get("legacy_mcp"):
                await process_output(Provider(None, endpoint).check_result, result)
        diagnostics.stage("output")
        return await process_output(
            validate_output, result, token, route.get("output_schema"), decimal_strings=kind == "local",
        )
    except Exception as exc:
        diagnostics.failed(exc, arguments=arguments)
        raise outbound.failure(exc, remote=kind != "local") from None
