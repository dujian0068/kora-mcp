"""Schedule discovery and run bounded MCP sessions outside database transactions."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.client import Exchange, error_code, fault
from kora_mcp.adapters.mcp.managed import credential
from kora_mcp_store.upstreams import jobs

from .sdk_logging import sdk_log_scope

logger = logging.getLogger("kora_mcp")


async def _run(store, job):
    server = await store.load_upstream(job["server_id"])
    if not server or server["write_token"] != job["server_token"]:
        raise fault("TOOL_UNAVAILABLE")
    security.check_host(server["endpoint"])
    exchange = Exchange(server, await credential(store, server), lambda: jobs.valid(store, job))
    probe = job["kind"] == "probe"
    async with asyncio.timeout(300), exchange.open():
        async for rows in exchange.pages(probe):
            await jobs.stage_page(store, job, rows, exchange.bytes_read)
    if probe:
        await jobs.record_probe(store, job, exchange.bytes_read, exchange.tool_count)


async def execute(store, job):
    # Keep SDK debug output out of background logs just as for foreground calls.
    started = time.monotonic()
    state = SimpleNamespace(request_id=str(job["id"]), method=job["kind"], started=started)
    with sdk_log_scope(state):
        task = asyncio.create_task(_run(store, job))
        error = None
        try:
            while not task.done():
                if not (await asyncio.wait([task], timeout=10))[0]:
                    if not await jobs.valid(store, job, renew=True):
                        return
            await task
        except Exception as exc:
            error = error_code(exc)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    elapsed = int((time.monotonic() - started) * 1000)
    if await jobs.finish(store, job, error, elapsed):
        logger.info("server_id=%s job_id=%s operation=%s failure=%s elapsed_ms=%s",
                    job["server_id"], job["id"], job["kind"], error or "-", elapsed)


async def worker(store, scheduler=False):
    cleanup_at = 0
    schedule_at = 0
    while True:
        try:
            if scheduler and time.monotonic() >= schedule_at:
                await jobs.tick(store)
                schedule_at = time.monotonic() + 2
                if time.monotonic() >= cleanup_at:
                    backlog = await jobs.cleanup(store)
                    cleanup_at = schedule_at if backlog else time.monotonic() + 3600
            job = await jobs.claim(store) if not scheduler else None
            if job:
                await execute(store, job)
                continue
        except Exception as exc:
            logger.warning("operation=mcp_worker failure=%s", error_code(exc))
            await asyncio.sleep(3)
        await asyncio.sleep(1)


@asynccontextmanager
async def running(store, count):
    tasks = []
    if count and store.configured:
        tasks.append(asyncio.create_task(worker(store, scheduler=True)))
        tasks.extend(asyncio.create_task(worker(store)) for _ in range(count))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
