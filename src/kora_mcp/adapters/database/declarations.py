"""The operator approves identifiers and resource limits outside the registry."""

import hashlib
import json
import os
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from typing import Annotated

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, TypeAdapter, model_validator

from kora_mcp.core import numbers
from kora_mcp.core.config import _RESERVED_REFS, MAX_CONFIG_BYTES, Key, Ref, Source, StrictModel

# PostgreSQL truncates longer identifiers. Reject them before matching grants.
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")]
RowLimit = Annotated[int, Field(ge=1, le=1000)]


class DatabaseTarget(StrictModel):
    query_id: Key
    params: dict[Identifier, Key] = Field(max_length=16)
    max_rows: RowLimit

    @model_validator(mode="after")
    def unique_arguments(self):
        if len(set(self.params.values())) != len(self.params):
            raise ValueError
        return self


class Query(StrictModel):
    schema_name: Identifier = Field(alias="schema")
    table: Identifier
    columns: list[Identifier] = Field(min_length=1, max_length=64)
    filters: list[Identifier] = Field(max_length=16)

    @model_validator(mode="after")
    def allowed(self):
        schema = self.schema_name.lower()
        if schema.startswith("pg_") or schema in ("information_schema", "kora_mcp"):
            raise ValueError
        if len(set(self.columns)) != len(self.columns) or len(set(self.filters)) != len(self.filters):
            raise ValueError
        if not set(self.filters).issubset(self.columns):
            raise ValueError
        return self


class Binding(StrictModel):
    endpoint_ref: Ref
    max_rows: RowLimit
    timeout_ms: int = Field(ge=1, le=300_000)
    queries: dict[Key, Query] = Field(min_length=1, max_length=64)

    @cached_property
    def fingerprint(self) -> str:
        # One digest per normalized deployment binding, shared by catalog pages.
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    @model_validator(mode="after")
    def allowed(self):
        if self.endpoint_ref.startswith(_RESERVED_REFS):
            raise ValueError
        return self

    def query(self, target: DatabaseTarget) -> Query:
        query = self.queries.get(target.query_id)
        if query is None or self.max_rows < target.max_rows or target.params.keys() != set(query.filters):
            raise ValueError("查询未获批准或参数绑定与部署配置不符。")
        return query


@dataclass(frozen=True, slots=True)
class Policy:
    source_key: str
    binding: Binding
    dsn: str = field(repr=False)


_BINDINGS = TypeAdapter(dict[Key, Binding])


@lru_cache(maxsize=1)
def _load(text: str) -> dict[str, Binding]:
    if len(text.encode()) > MAX_CONFIG_BYTES:
        raise ValueError
    return _BINDINGS.validate_python(numbers.loads(text), strict=True)


def _bindings() -> dict[str, Binding]:
    try:
        return _load(os.getenv("MCP_DATABASE_BINDINGS", "").strip() or "{}")
    except (ValueError, RecursionError):
        raise ValueError("MCP_DATABASE_BINDINGS 配置无效。") from None


def validate_bindings() -> None:
    _bindings()


def _binding(source_key: str) -> Binding:
    if not isinstance(source_key, str) or source_key not in (approved := _bindings()):
        raise ValueError("未批准的业务数据源。")
    return approved[source_key]


def check_target(source_key: str, target: DatabaseTarget) -> None:
    _binding(source_key).query(target)


def check_tool(key: str, target: DatabaseTarget, schema: dict, side_effects: bool) -> None:
    """Only check the advertised contract here. Preflight never opens a data connection."""
    check_target(key, target)
    fields = set(target.params.values())
    if (side_effects is not False or not isinstance(schema, dict) or schema.get("type") != "object"
            or not isinstance(schema.get("properties", {}), dict) or not isinstance(schema.get("required", []), list)
            or set(schema.get("properties", {})) != fields or set(schema.get("required", [])) != fields):
        raise ValueError
    for parameter in schema.get("properties", {}).values():
        if not isinstance(parameter, dict) or parameter.get("type") not in ("string", "boolean", "integer"):
            raise ValueError


def resolve(key: str, source: dict | Source) -> Policy:
    checked = Source.model_validate(source)
    if checked.kind != "database" or checked.secret_ref is not None:
        raise ValueError
    return policy(key, checked.endpoint_ref)


def policy(source_key: str, endpoint_ref: str) -> Policy:
    """Resolve the approved DSN again for each call. No DNS or database I/O here."""
    binding = _binding(source_key)
    if binding.endpoint_ref != endpoint_ref:
        raise ValueError("数据源引用与部署配置不符。")
    dsn = os.getenv(endpoint_ref[4:], "")
    try:
        if not dsn or "\x00" in dsn:
            raise ValueError
        options = conninfo_to_dict(dsn)
        if not all(options.get(key) for key in ("host", "user", "dbname")):
            raise ValueError
        # libpq otherwise inherits the registry's address and credentials. A
        # service file can also override the explicit connection parameters.
        if "service" in options or os.getenv("PGSERVICE") or "passfile" in options:
            raise ValueError
        if (os.getenv("PGPASSWORD") or os.getenv("PGPASSFILE")) and not options.get("password"):
            raise ValueError
        if any(os.getenv("PG" + name.upper()) and not options.get(name) for name in ("hostaddr", "port")):
            raise ValueError
    except (ValueError, psycopg.Error):
        raise ValueError("业务数据库连接配置无效。") from None
    return Policy(source_key, binding, dsn)
