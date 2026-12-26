"""Explicit, typed administration surface for authenticated upstream MCP servers."""

import os
import re
from typing import Annotated, Literal, Union

from pydantic import Field, TypeAdapter, ValidationError, field_validator
from starlette.routing import Route

from kora_mcp.adapters.mcp import oauth, security
from kora_mcp.adapters.mcp.headers import validated_headers
from kora_mcp.adapters.mcp.profiles import PROFILES
from kora_mcp.core.config import Key, StrictModel
from kora_mcp.core.errors import GatewayError
from kora_mcp_store.upstreams import authorization, catalog, jobs, servers
from kora_mcp_store.upstreams.storage import enqueue, lock_server, required, transaction

from .identity import valid_id
from .management import ROW_TAG, Page, bad_request, boolean_filter, page_response, query_params, resource_key
from .transport import read_body

Identity = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")]


class Destination(StrictModel):
    endpoint: str
    auth_type: Literal["bearer", "api_key", "query_token", "oauth2"]


class StaticConnection(Destination):
    auth_type: Literal["bearer", "api_key", "query_token"]
    secret: str = Field(min_length=1, max_length=4096, repr=False)
    extra_headers: dict[str, str] = Field(default=None, repr=False)

    @field_validator("extra_headers")
    @classmethod
    def check_headers(cls, value, info):
        return validated_headers(value, info.data.get("auth_type"))

    @field_validator("secret")
    @classmethod
    def check_credential(cls, value, info):
        pattern = security.BEARER_PATTERN if info.data.get("auth_type") == "bearer" else r"[!-~]+"
        if not re.fullmatch(pattern, value):
            raise ValueError
        return value


class OAuthStart(StrictModel):
    endpoint: str
    redirect_uri: str = Field(max_length=2048)
    scopes: list[str] = Field(min_length=1, max_length=16)
    extra_headers: dict[str, str] = Field(default=None, repr=False)

    @field_validator("extra_headers")
    @classmethod
    def check_headers(cls, value):
        return validated_headers(value, "oauth2")


class OAuthConnection(Destination):
    auth_type: Literal["oauth2"]
    flow_id: Identity
    state: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    code: str = Field(min_length=1, max_length=4096, pattern=r"^[!-~]+$", repr=False)
    iss: str = Field(default=None, min_length=1, max_length=2048)


Connection = Annotated[StaticConnection | OAuthConnection, Field(discriminator="auth_type")]


class Settings(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    prefix: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,63}$")
    timeout_ms: int = Field(default=30000, ge=1000, le=300000)
    auto_discover: bool = False
    interval_seconds: int = Field(default=600, ge=60, le=86400)

    @field_validator("name", mode="before")
    @classmethod
    def normalize(cls, value):
        if not isinstance(value, str) or not value.strip().isprintable():
            raise ValueError
        return value.strip()


class Create(Settings):
    connection: Connection
    adopt_source_key: Key | None = None


class Enabled(StrictModel):
    enabled: bool


class Job(StrictModel):
    kind: Literal["discover", "probe"]


class EnablePreview(StrictModel):
    action: Literal["enable"]


class ChangePreview(Destination):
    action: Literal["connection"]


Condition = Annotated[str, Field(pattern="^" + ROW_TAG.pattern + "$")]


class Selection(StrictModel):
    item_id: Identity
    item_etag: Condition
    public_description: str = Field(default=None, min_length=1, max_length=8192)


class Register(Selection):
    action: Literal["create"]
    name: Key
    group_name: Key
    side_effects: bool


class Confirm(Selection):
    action: Literal["update"]
    tool_id: Identity
    tool_etag: Condition


class Publication(StrictModel):
    items: list[Annotated[Register | Confirm, Field(discriminator="action")]] = Field(min_length=1, max_length=50)


def _id(value):
    if not valid_id(value):
        raise bad_request("请使用标准小写 UUID。")
    return value


def _conditions(request, *names):
    values = []
    for name in ("if-none-match", "if-match", "if-source-match", "x-impact-token"):
        entries = request.headers.getlist(name)
        if name not in names:
            if entries:
                raise bad_request("该操作不支持此条件。")
            continue
        if not entries:
            raise required()
        if len(entries) != 1 or (name != "x-impact-token" and not ROW_TAG.fullmatch(entries[0])):
            raise bad_request("请提交唯一、完整的写入条件。")
        values.append(entries[0])
    return values


async def _input(request, model, *, partial=False):
    await read_body(request)
    obj = request.state.body
    if not isinstance(obj, dict) or not obj:
        raise bad_request("请提交非空 JSON 对象。")
    if model == Publication and isinstance(obj.get("items"), list) and len(obj["items"]) > 50:
        raise GatewayError(413, "TOO_MANY_ITEMS", "单次最多确认 50 项。")
    try:
        if partial:
            full = Settings.model_validate({"name": "_", **obj}).model_dump()
            return {k: full[k] for k in obj}
        return TypeAdapter(model).validate_python(obj).model_dump(exclude_none=True)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        problem = bad_request("请求字段不完整、类型错误或含不支持的参数。")
        if "extra_headers" in error["loc"]:
            problem = bad_request("附加请求头无效，请检查名称、值、重复项、保留字段及长度限制。")
        if model == Publication and error["loc"][:1] == ("items",) and len(error["loc"]) > 1:
            if error["loc"][-1] in ("item_etag", "tool_etag") and error["type"] == "missing":
                problem = required()
            problem.item_index = error["loc"][1]
        raise problem from None


def _response(request, data, status=200, location=None):
    response = page_response(request, data)
    response.status_code = status
    if "etag" in data:
        response.headers["ETag"] = data["etag"]
    if location:
        response.headers["Location"] = f"/admin/v1/{location}/{data['id']}"
    return response


async def list_records(request):
    resource = request.url.path.rstrip("/").split("/")[-1]
    fields = {"mcp-servers": ("q", "enabled", "health"),
              "mcp-jobs": ("server_id", "kind", "status"), "mcp-items": ("server_id", "status", "q", "category")}[resource]
    args = query_params(request, ["limit", "cursor", "include_total", *fields])
    include_total = boolean_filter(args, "include_total")
    filters = {f: args.get(f) for f in fields}
    choices = {"category": ("futu_quotes","futu_market"), "enabled": ("true","false"), "health": ("unknown","healthy","auth_failed","forbidden",
               "unreachable","protocol_error"), "kind": ("probe","discover"), "status": (
                   ("new","current","changed","missing","review") if resource == "mcp-items"
                   else ("queued","running","failed","cancelled","succeeded"))}
    for field, value in filters.items():
        if value is None:
            continue
        if field == "server_id":
            _id(value)
        elif (field == "q" and (len(value) > 120 or "\0" in value)) or (
                field in choices and value not in choices[field]):
            raise bad_request("筛选条件不合法。")
    if filters.get("enabled") is not None:
        filters["enabled"] = filters["enabled"] == "true"
    page = Page(request, [resource, filters])
    fetch = {"mcp-servers": servers.servers, "mcp-items": catalog.items, "mcp-jobs": jobs.list_jobs}[resource]
    async with transaction(request.app.state.store, snapshot=include_total) as db:
        return _response(request, await fetch(db, page, include_total=include_total, **filters))


async def read_record(request):
    query_params(request, [])
    resource = request.url.path.rstrip("/").split("/")[-2]
    fetch = {"mcp-servers": servers.detail, "mcp-items": catalog.item, "mcp-jobs": jobs.detail}[resource]
    async with transaction(request.app.state.store) as db:
        return _response(request, await fetch(db, _id(request.path_params["sid"])))


def _browser_callback(request):
    """A proxy may strip the public prefix and replace Host with loopback."""
    bases = request.headers.getlist("x-mcp-admin-base")
    if not bases:
        callback = str(request.base_url).rstrip("/") + "/oauth/callback"
    else:
        # The browser can only select the exact deployment setting. Never
        # register a URL taken from a request header or forwarded host.
        callback = os.getenv("MCP_UPSTREAM_OAUTH_REDIRECT_URI", "")
        if len(bases) != 1 or not callback.startswith("https://"):
            return None
        base = bases[0]
        if not base.endswith("/admin/") or callback not in (
            base + "index.html", base.removesuffix("admin/") + "oauth/callback"
        ):
            return None
        if request.url.scheme == "https":
            if not callback.startswith(f"https://{request.url.netloc}/"):
                return None
        elif request.url.hostname != "127.0.0.1":
            return None
    try:
        oauth.check_redirect(callback)
    except GatewayError:
        return None
    return callback


async def connection_profiles(request):
    """Only the operator console receives presets and its own usable callback."""
    query_params(request, [])
    return _response(request, {
        "redirect_uri": _browser_callback(request),
        "profiles": {key: {
            "name": p.name, "endpoint": p.endpoint, "auth_type": p.auth_type,
            "scopes": list(p.scopes), "oauth_origin": p.oauth_origin,
        } for key, p in PROFILES.items()},
    })


async def oauth_start(request):
    query_params(request, [])
    _conditions(request)
    data = await _input(request, OAuthStart)
    security.key_for(os.getenv("MCP_UPSTREAM_KEY_ID"))
    extra = data.get("extra_headers")
    if extra:
        security.check_public_fields({"extra_headers": extra}, *extra, data["redirect_uri"], *data["scopes"])
    endpoint = await security.check_destination(data["endpoint"], {"extra_headers": extra} if extra else None)
    try:
        url, flow = await oauth.begin(endpoint, data["redirect_uri"], data["scopes"], extra_headers=extra)
    except TimeoutError:
        raise GatewayError(503, "TIMEOUT", "上游授权服务超时。") from None
    result = await authorization.save_flow(request.app.state.store, endpoint, flow)
    return _response(request, dict(result, authorization_url=url))


async def _connection(request, connection):
    extra = connection.pop("extra_headers", None)
    if extra:
        connection["secret"] = {"access_token": connection["secret"], "extra_headers": extra}
        security.check_public_fields(connection["secret"], *extra)
    endpoint = await security.check_destination(connection["endpoint"], connection.get("secret"))
    if connection["auth_type"] != "oauth2":
        return {**connection, "endpoint": endpoint}
    flow = await authorization.consume_flow(request.app.state.store, endpoint, connection["flow_id"],
                                            connection["state"], connection.get("iss"))
    return dict(endpoint=endpoint, auth_type="oauth2", secret=await oauth.tokens(endpoint, flow, code=connection["code"]))


async def create(request):
    query_params(request, [])
    data = await _input(request, Create)
    expected, token = None, None
    if "adopt_source_key" in data:
        expected, token = _conditions(request, "if-source-match", "x-impact-token")
    else:
        _conditions(request)
    public = (data["name"], data["prefix"], data.get("adopt_source_key", ""))
    security.check_public_fields(data["connection"].get("secret"), *public)
    data["connection"] = await _connection(request, data["connection"])
    security.check_public_fields(data["connection"]["secret"], *public)
    async with transaction(request.app.state.store) as db:
        row = await servers.create(db, data, request.app.state.cursor_key, expected, token)
        return _response(request, row, 201, "mcp-servers")


async def preview(request):
    query_params(request, ["limit","cursor"])
    legacy = request.path_params.get("key")
    if legacy:
        resource_key(legacy)
        sid = None
        expected, = _conditions(request, "if-source-match")
        target = await _input(request, Destination)
        action = "adopt"
    else:
        sid = _id(request.path_params["sid"])
        expected, = _conditions(request, "if-match")
        target = await _input(request, Union[EnablePreview, ChangePreview])
        action = target.pop("action")
    if target:
        target["endpoint"] = security.canonical(target["endpoint"])
        security.check_host(target["endpoint"])
    page = Page(request, ["mcp-impact", sid, legacy, action, expected, target])
    async with transaction(request.app.state.store, snapshot=True) as db:
        result = await servers.impact(db, request.app.state.cursor_key, action, expected,
                                      sid=sid, legacy=legacy, target=target or None, page=page)
        return _response(request, result)


async def update(request):
    query_params(request, [])
    sid = _id(request.path_params["sid"])
    replace = request.method == "PUT"
    expected, *tokens = _conditions(request, "if-match", *(["x-impact-token"] if replace else []))
    data = await _input(request, Connection if replace else Settings, partial=not replace)
    if replace:
        data = await _connection(request, data)
    async with transaction(request.app.state.store) as db:
        row = await servers.change(db, sid, expected, data, request.app.state.cursor_key, *tokens)
        return _response(request, row)


async def switch(request):
    query_params(request, [])
    sid = _id(request.path_params["sid"])
    enabled = (await _input(request, Enabled))["enabled"]
    expected, *tokens = _conditions(request, "if-match", *(["x-impact-token"] if enabled else []))
    async with transaction(request.app.state.store) as db:
        row = await servers.switch(db, sid, expected, enabled, request.app.state.cursor_key,
                                   tokens[0] if enabled else None)
        return _response(request, row)


async def start(request):
    query_params(request, [])
    sid = _id(request.path_params["sid"])
    expected, = _conditions(request, "if-match")
    kind = (await _input(request, Job))["kind"]
    async with transaction(request.app.state.store) as db:
        server = await lock_server(db, sid, expected)
        job = await enqueue(db, server, kind, "manual")
        return _response(request, job, 202, "mcp-jobs")


async def publish(request):
    query_params(request, [])
    sid = _id(request.path_params["sid"])
    expected, = _conditions(request, "if-source-match")
    selections = (await _input(request, Publication))["items"]
    for key in ("tool_id", "item_id"):
        seen = set()
        for i, item in enumerate(selections):
            if key in item:
                if item[key] in seen:
                    exc = bad_request("提交项不能重复。")
                    exc.item_index = i
                    raise exc
                seen.add(item[key])
    async with transaction(request.app.state.store) as db:
        return _response(request, await catalog.publish(db, sid, expected, selections))


routes = [
    Route("/mcp-profiles", connection_profiles, methods=["GET"]),
    Route("/mcp-oauth/start", oauth_start, methods=["POST"]),
    Route("/sources/{key}/adoption-impact", preview, methods=["POST"]),
    Route("/mcp-servers", create, methods=["POST"]),
    Route("/mcp-servers/{sid}", update, methods=["PATCH"]),
    Route("/mcp-servers/{sid}/connection", update, methods=["PUT"]),
    Route("/mcp-servers/{sid}/impact", preview, methods=["POST"]),
    Route("/mcp-servers/{sid}/enabled", switch, methods=["PATCH"]),
    Route("/mcp-servers/{sid}/jobs", start, methods=["POST"]),
    Route("/mcp-servers/{sid}/publications", publish, methods=["POST"]),
    *(Route("/" + name, list_records) for name in ("mcp-servers", "mcp-items", "mcp-jobs")),
    *(Route("/" + name + "/{sid}", read_record) for name in ("mcp-servers", "mcp-items", "mcp-jobs")),
]
