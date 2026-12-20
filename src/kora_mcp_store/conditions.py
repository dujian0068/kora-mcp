"""Conditional writes shared by tool edits, group changes and batch imports."""

import hashlib
import hmac

from kora_mcp.adapters.database import approval
from kora_mcp.core import numbers


def signature(secret, raw_body, mode, pending, stamps):
    # Include the normalized action as well as the original bytes. This also
    # invalidates a preview if deployment defaults changed before confirmation.
    payload = [mode, hashlib.sha256(raw_body or b"").hexdigest(), pending,
               sorted((kind, key, tag) for (kind, key), tag in stamps.items())]
    canonical = numbers.dumps(payload, sort_keys=True).encode()
    return hmac.new(secret, b"registry-import/v1\\0" + canonical, "sha256").hexdigest()


def policy_changed(tool):
    if tool.get("kind") != "database":
        return False
    target = tool["target"]
    return not approval.matches(tool["source_key"], target.get("query_id"), target.get(approval.DIGEST))
