"""Use Kora's default MCP session to discover and call a tool by name."""

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from kora import FakeLLMBackend, LLMConfig, MCPServerSpec, ReActBuilder, ScriptedReply, SessionState


def settings():
    here = Path(__file__).resolve().parent
    if (here / "endpoint").is_file():
        base = (here / "endpoint").read_text().strip().rstrip("/")
        host = urlsplit(base).hostname
        if not base.startswith("https://") or not host:
            raise ValueError("内网检查需要 HTTPS 地址。")
        # The default MCP client reads the CA and proxy exclusions from the environment.
        os.environ["SSL_CERT_FILE"] = str(here / "gateway.pem")
        os.environ["NO_PROXY"] = ",".join(filter(None, (os.getenv("NO_PROXY"), host)))
        return base, (here / "mcp.token").read_text().strip()
    return os.getenv("GATEWAY_URL", "http://127.0.0.1:8765").rstrip("/"), os.getenv("MCP_TOKEN")


async def main():
    base, token = settings()
    headers = {"X-MCP-Tool-Names": "calculator"}  # Select tools for discovery.
    if token:
        headers["Authorization"] = f"Bearer {token}"
    spec = MCPServerSpec(name="example", transport="streamable_http", url=f"{base}/mcp", headers=headers)
    # Only the model is simulated. Kora performs discovery and calls the running gateway.
    backend = FakeLLMBackend(
        replies=[
            ScriptedReply(
                tool_calls=[
                    {
                        "id": "calc",
                        "type": "function",
                        "function": {"name": "calculator", "arguments": {"expression": "(2+3)*4", "precision": 2}},
                    }
                ]
            ),
            ScriptedReply(text="完成"),
        ]
    )
    agent = ReActBuilder().llm(LLMConfig(model="fake", backend=backend)).with_mcp(spec).build()
    state = SessionState(session_id=uuid4().hex)
    try:
        frames = [frame async for frame in agent.run("计算 (2+3)*4", state)]
        history = state.memory.node_states["react"].history
        results = [m["content"] for m in history if m.get("tool_call_id") == "calc"]
        if not frames or frames[-1].status != "completed" or not results or json.loads(results[-1])["value"] != "20.00":
            raise RuntimeError("Kora 没有取得预期的计算结果。")
        print("Kora → kora-mcp → calculator", results[-1])
    finally:
        await agent.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
