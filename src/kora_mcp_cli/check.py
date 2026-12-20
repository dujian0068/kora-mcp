"""Check MCP and an optional preselected tool list, without invoking business tools."""

import asyncio
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def check(url: str, *, ids: list[str] | None = None) -> None:
    endpoint = httpx.URL(url)
    token = os.getenv("MCP_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with asyncio.timeout(15), httpx.AsyncClient(headers=headers, trust_env=False) as client:
        if ids is not None and not endpoint.path.endswith("/mcp"):
            raise ValueError("Expected a URL ending in /mcp")
        if ids is not None:
            resolve_url = endpoint.copy_with(path=endpoint.path[:-4] + "/agent/v1/tools/resolve", query=None)
            response = await client.post(resolve_url, json={"ids": ids})
            response.raise_for_status()
            data = response.json()
            if [item["id"] for item in data["items"]] != ids:
                raise RuntimeError("Resolved tool IDs differ from the selected list")
            missing = [item["id"] for item in data["items"] if not item["valid"]]
            if missing or not data["all_valid"]:
                raise RuntimeError(f"Unavailable tools: {missing}")
            print("Resolved:", [item["name"] for item in data["items"]])
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                info = await session.initialize()
                print(f"Connected to {info.serverInfo.name} (MCP {info.protocolVersion})")
                await session.send_ping()
