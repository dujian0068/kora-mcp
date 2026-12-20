"""Headers and lifecycle helpers for in-process gateway tests."""

import os
from contextlib import contextmanager
from functools import wraps
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_URL, uuid5

ADMIN = {"Authorization": "Bearer deployer"}
CLIENT = {"Authorization": "Bearer agent"}
RPC = {"Accept": "application/json, text/event-stream", **CLIENT}
SELECT = "X-MCP-Tool-Names"


async def gateway_admin(request):
    """The operator has an admin token. Business RPC requests never carry it."""
    if request.url.path.startswith("/admin/v1/"):
        request.headers.update(ADMIN)


@contextmanager
def offline_environment(**settings):
    """Keep the developer's deployment out of both app startup and request handling."""
    with patch.dict(os.environ):
        for key in tuple(os.environ):
            if key.startswith("MCP_"):
                del os.environ[key]
        os.environ.update(settings)
        yield


def running(test):
    # The SDK task group must enter and exit in the same asyncio task.
    @wraps(test)
    async def run(self):
        async with self.app.router.lifespan_context(self.app):
            await test(self)
    return run


def fixture_id(name):
    """Stable UUID for a tool in the in-memory test registry only."""
    return str(uuid5(NAMESPACE_URL, "fixture/" + name))


def selected_ids(names):
    return {"ids": [fixture_id(name) for name in names]}


def mock_registry(store, entries):
    async def by_name(names, group=None, *, execution=False):
        return {name: dict(row, name=name) for name, row in entries.items()
                if name in names and group in (None, row.get("group_name"))}

    async def by_id(ids, group=None, *, execution=False):
        rows = await by_name(entries, group, execution=execution)
        return {fixture_id(name): dict(row, id=fixture_id(name)) for name, row in rows.items()
                if fixture_id(name) in ids}

    store.resolve = AsyncMock(side_effect=by_name)
    store.resolve_ids = AsyncMock(side_effect=by_id)
