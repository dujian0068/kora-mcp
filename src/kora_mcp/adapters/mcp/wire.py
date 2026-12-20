"""Preserve business numbers around the MCP SDK's JSON model conversions.

One HTTP client per session, one outstanding tools request. The SDK still owns
negotiation, correlation, cancellation, framing and validation. Retain only
the current bounded reply, including the bytes already consumed for SSE.
"""

import httpx
from httpx_sse import EventSource

from kora_mcp.core import numbers
from kora_mcp.core.errors import ToolError


class MCPClient(httpx.AsyncClient):
    arguments: dict | None = None

    def build_request(self, method, url, **kwargs):
        rpc = kwargs.get("json")
        rpc_method = rpc.get("method") if isinstance(rpc, dict) else None
        if rpc_method == "tools/call":
            # The SDK converts Decimal to str in model_dump(mode="json").
            # Serialize only the original arguments, leaving all protocol fields intact.
            if self.arguments is None:
                raise ValueError("Missing call parameters")
            params = {**rpc["params"], "arguments": self.arguments}
            kwargs.pop("json")
            kwargs["content"] = numbers.dumps({**rpc, "params": params}).encode()
            headers = httpx.Headers(kwargs.get("headers"))
            headers["Content-Type"] = "application/json"
            kwargs["headers"] = headers
        request = super().build_request(method, url, **kwargs)
        if rpc_method:
            request.extensions["kora_method"] = rpc_method
        if rpc_method in ("tools/call", "tools/list"):
            self.reply = Reply(rpc["id"])
            request.extensions["kora_reply"] = self.reply
        return request


class Reply:
    def __init__(self, request_id):
        self.request_id = request_id
        self.raw = bytearray()
        self.sse = False

    def _messages(self):
        if not self.sse:
            yield self.raw
            return
        # Replay only what the SDK already read. Never wait for a long-lived
        # SSE connection to close or initiate another upstream request.
        response = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=bytes(self.raw))
        for event in EventSource(response).iter_sse():
            if event.event == "message" and event.data:
                yield event.data

    def data(self):
        for message in self._messages():
            rpc = numbers.loads(message)
            if (isinstance(rpc, dict) and rpc.get("id") == self.request_id
                    and type(rpc.get("id")) is type(self.request_id) and "result" in rpc):
                return rpc["result"]
        raise ToolError("OUTPUT_INVALID", "上游结果与当前请求不匹配。")

    def result(self, model):
        return model.model_validate(self.data())
