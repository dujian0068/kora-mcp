"""Bind publication to operator-approved identifiers and limits, never to DSN values."""

import hashlib
import json
from uuid import UUID

from .declarations import Binding, _binding

# Private registry metadata. It is never accepted in a public DatabaseTarget.
DIGEST = "_query_digest"


def _digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def source_tag(key: str, kind: str, token: str) -> str:
    """The catalog covers all queries, so a change to any query expires old drafts."""
    if kind != "database":
        return token
    try:
        fingerprint = _binding(key).fingerprint
    except ValueError:
        # A revoked source must still be readable and permit an emergency stop.
        fingerprint = None
    return str(UUID(hex=_digest(["database-source", key, token, fingerprint])[:32]))


def query_info(key: str, query_id: str, binding: Binding | None = None) -> dict | None:
    try:
        binding = binding or _binding(key)
        query = binding.queries[query_id]
    except (KeyError, ValueError, TypeError):
        return None
    return {"query_id": query_id, "max_rows": binding.max_rows, "timeout_ms": binding.timeout_ms,
            **query.model_dump(by_alias=True)}


def query_digest(key: str, query_id: str, binding: Binding | None = None) -> str | None:
    """Only a change affecting this query suspends a previously published route."""
    try:
        binding = binding or _binding(key)
    except ValueError:
        return None
    info = query_info(key, query_id, binding)
    return _digest([key, binding.endpoint_ref, info]) if info else None


def matches(key: str, query_id: str, digest: str | None, binding: Binding | None = None) -> bool:
    return bool(digest) and digest == query_digest(key, query_id, binding)
