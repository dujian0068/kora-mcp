"""Stateless continuation for web and document content. Cursors never grant access."""

import base64
import hmac
import json
import os
import secrets
from typing import Annotated

from pydantic import Field

from kora_mcp.core.errors import ToolError
from kora_mcp.local.context import current_tool_name

Cursor = Annotated[str | None, Field(min_length=1, max_length=128, description="续读时传入上次的 next_cursor，其他参数保持不变。")]
MaxChars = Annotated[int, Field(ge=1, le=20000, description="本次最多返回的正文字符数。")]
_PROCESS_KEY = secrets.token_bytes(32)


def paged_output(**fields) -> dict:
    """Web pages and document blocks always include both continuation fields."""
    fields["truncated"] = {"type": "boolean", "description": "是否还有剩余内容可继续读取。"}
    fields["next_cursor"] = {"type": ["string", "null"], "description": "下一段的续读游标，读完时为 null。"}
    return {"type": "object", "properties": fields, "required": list(fields)}


class Continuation:
    """Bind the next character position to the tool, its inputs and the original content."""

    def __init__(self, cursor: str | None, context: list):
        self.offset = 0
        self._expected = None
        shared = os.getenv("MCP_CONTENT_CURSOR_KEY")
        self._key = shared.encode() if shared else _PROCESS_KEY
        self._context = json.dumps([current_tool_name.get(), *context], separators=(",", ":")).encode()
        if cursor is None:
            return
        try:
            raw = base64.urlsafe_b64decode(cursor)
            if (len(raw) != 68 or base64.urlsafe_b64encode(raw).decode() != cursor
                    or not hmac.compare_digest(raw[36:], self._sign(raw[:36]))):
                raise ValueError
        except ValueError:
            raise ToolError("INVALID_CURSOR", "续读游标无效或参数已变更，请从头读取。") from None
        self.offset = int.from_bytes(raw[:4], "big")
        self._expected = raw[4:36]

    def _sign(self, payload: bytes) -> bytes:
        return hmac.digest(self._key, b"kora-content\0" + self._context + b"\0" + payload, "sha256")

    def finish(self, content_id: str, next_offset: int | None) -> str | None:
        digest = bytes.fromhex(content_id)
        if self._expected is not None and not hmac.compare_digest(digest, self._expected):
            raise ToolError("CONTENT_CHANGED", "内容已变化，请从头读取。")
        if next_offset is None:
            return None
        payload = next_offset.to_bytes(4, "big") + digest
        return base64.urlsafe_b64encode(payload + self._sign(payload)).decode()
