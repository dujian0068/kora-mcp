"""Provider authentication, refresh races and the gateway-only administration boundary."""

import asyncio
import base64
import hashlib
import json
import os
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import yaml
from jsonschema import Draft202012Validator

from kora_mcp.adapters.mcp import managed, security
from kora_mcp.adapters.mcp.profiles import PROFILES, Profile
from kora_mcp.core import numbers
from kora_mcp.core.errors import GatewayError, ToolError
from kora_mcp_store.upstreams import jobs, servers
from kora_mcp_store.upstreams.storage import one, transaction
from tests.support import PROJECT_ROOT, legacy
from tests.support.gateway import running
from tests.support.upstreams import ITEMS, JOBS, SECRET, SERVERS, SOURCES, TOOLS, UpstreamCase, condition, path, remote

START = "/admin/v1/mcp-oauth/start"
REDIRECT = "http://127.0.0.1:40912/oauth/callback"
ACCESS = "test-access-012345"
REFRESH = "test-refresh-abcdef"
CODE = "test-auth-code"
HOSTS = ("mcp.futunn.com", "webapi.futunn.com", "market.example.test")
CUSTOM = Profile("MarketFeed", "https://market.example.test/mcp", "oauth2", ("mcp:tools",),
                 "https://market.example.test", "https://market.example.test")
CF_TARGET = {"endpoint": CUSTOM.endpoint, "auth_type": "bearer"}
CF_HEADERS = {"CF-Access-Client-Id": "test-client-01.access", "CF-Access-Client-Secret": "fake-edge-key+/="}
CF_CONNECTION = {**CF_TARGET, "secret": ACCESS, "extra_headers": CF_HEADERS}
CF_VALUES = (ACCESS, *CF_HEADERS.values())


class ProviderTests(UpstreamCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        targets = [{"host": host, "port": 443, "cidrs": ["0.0.0.0/0", "::/0"]} for host in HOSTS]
        os.environ["MCP_UPSTREAM_TARGETS"] = json.dumps(targets)
        self.consumer = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8765"))
        self.profile = PROFILES["futu"]
        self.oauth_requests = []
        self.return_scopes = None
        self.refresh_scopes = None
        self.reject_refresh = False
        self.token_requests = []
        self.refresh_wait = None
        self.token_url = None
        await self.store.open()
        await self.store.import_config({"groups": {self.group: {"enabled": True}}}, skip_existing=True)

    async def peer(self, request):
        p = self.profile
        if (str(request.url) == p.endpoint and not request.url.query
                and "authorization" not in request.headers):
            self.oauth_requests.append(request)
            return httpx.Response(401, headers={"WWW-Authenticate":
                f'Bearer resource_metadata="https://{request.url.host}/.well-known/oauth-protected-resource/mcp"'})
        if request.url.path.startswith("/.well-known/"):
            self.oauth_requests.append(request)
            if "protected-resource" in request.url.path:
                return httpx.Response(200, json={"resource": p.issuer if p is PROFILES["futu"] else p.endpoint,
                                                 "authorization_servers": [p.issuer]})
            return httpx.Response(200, json={
                "issuer": p.issuer, "authorization_endpoint": p.oauth_origin + "/authorize",
                "token_endpoint": self.token_url or p.oauth_origin + "/token",
                "registration_endpoint": p.oauth_origin + "/register", "code_challenge_methods_supported": ["S256"],
                "grant_types_supported": ["authorization_code", "refresh_token"], "response_types_supported": ["code"],
                "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": list(p.scopes),
            })
        if request.url.path == "/register":
            self.oauth_requests.append(request)
            registration = numbers.loads(request.content)
            self.assertEqual(registration["token_endpoint_auth_method"], "none")
            self.assertEqual(registration["scope"], " ".join(p.scopes))
            return httpx.Response(201, json={"client_id": "client01", "redirect_uris": registration["redirect_uris"]})
        if request.url.path == "/token":
            self.oauth_requests.append(request)
            params = parse_qs(request.content.decode())
            self.token_requests.append(params)
            if params["grant_type"] == ["refresh_token"]:
                if self.refresh_wait:
                    await self.refresh_wait.wait()
                if self.reject_refresh:
                    return httpx.Response(400, json={"error": "invalid_grant", "detail": REFRESH})
                refreshed = dict(access_token="new-" + ACCESS, refresh_token="new-" + REFRESH,
                                 token_type="Bearer", expires_in="7200")
                if self.refresh_scopes is not None:
                    refreshed["scope"] = self.refresh_scopes
                return httpx.Response(200, json=refreshed)
            return httpx.Response(200, json=dict(access_token=ACCESS, refresh_token=REFRESH, token_type="bearer",
                                                 scope=self.return_scopes or " ".join(p.scopes), expires_in=7200))
        return await super().peer(request)

    async def start(self, status=200, **overrides):
        body = {"endpoint": self.profile.endpoint, "redirect_uri": REDIRECT, "scopes": list(self.profile.scopes)}
        return await self.api("POST", START, {**body, **overrides}, status=status)

    async def proof(self, **overrides):
        flow = await self.start(**overrides)
        url = urlsplit(flow["authorization_url"])
        self.assertEqual("https://" + url.netloc, self.profile.oauth_origin)
        query = parse_qs(url.query)
        self.assertEqual(query["scope"], [" ".join(self.profile.scopes)])
        self.assertEqual(query["redirect_uri"], [overrides.get("redirect_uri", REDIRECT)])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.challenge = query["code_challenge"][0]
        return dict(endpoint=self.profile.endpoint, auth_type="oauth2", code=CODE, state=query["state"][0],
                    flow_id=flow["flow_id"], iss=self.profile.issuer)

    async def register(self, connection, status=201):
        row = await self.api("POST", SERVERS, {"name": self.prefix + "_private", "connection": connection},
                             status=status)
        if status == 201:
            self.servers.append(row["id"])
        return row

    async def expire(self, server):
        record = await self.store.load_upstream(server["id"])
        bundle = security.credential(record)
        async with transaction(self.store) as db:
            await servers.save_secret(db, record, dict(bundle, refresh_at=0, expires_at=0))
        return await self.store.load_upstream(server["id"])

    @running
    async def test_cloudflare_and_bearer_on_probe_discovery_pagination_and_call(self):
        self.pages[None] = {"tools": [remote("search")], "nextCursor": "more"}
        self.pages["more"] = {"tools": [remote("web_read")]}
        with self.assertLogs("kora_mcp", "INFO") as logs:
            server = await self.register(CF_CONNECTION)
            self.assertTrue(server["credential_configured"])
            self.assertEqual((await self.activate(server))["tool_count"], 2)
            tool = await self.active_tool(server)
            reply = await self.call(tool, query="example")
            self.assertFalse(reply["result"]["isError"])
        methods = [rpc["method"] for _, rpc in self.requests]
        self.assertEqual(methods.count("initialize"), 3)
        self.assertEqual(methods.count("notifications/initialized"), 3)
        self.assertEqual(methods.count("tools/list"), 3)
        self.assertEqual(methods.count("tools/call"), 1)
        for req, rpc in self.requests:
            self.assertEqual(str(req.url), CUSTOM.endpoint)
            self.assertEqual(req.headers.get_list("CF-Access-Client-Id"), [CF_HEADERS["CF-Access-Client-Id"]])
            self.assertEqual(req.headers.get_list("CF-Access-Client-Secret"), [CF_HEADERS["CF-Access-Client-Secret"]])
            self.assertEqual(req.headers.get_list("Authorization"), ["Bearer " + ACCESS])
            self.assertNotIn("x-api-key", req.headers)
            self.assertFalse(any(value in str(rpc) for value in CF_VALUES))
        row = await self.store.load_upstream(server["id"])
        self.assertEqual(security.credential(row), {"access_token": ACCESS, "extra_headers": CF_HEADERS})
        self.assertFalse(self.oauth_requests)
        detail = await self.api("GET", path(server))
        listed = await self.api("GET", SERVERS)
        self.assertEqual(detail["extra_header_names"], list(CF_HEADERS))
        self.assertNotIn("extra_headers", detail)
        self.assertNotIn("extra_header_names", str(listed))
        for value in CF_VALUES:
            self.assertNotIn(value.encode(), row["ciphertext"])
            self.assertNotIn(value, str([server, detail, listed, reply, logs.output]))

    @running
    async def test_invalid_duplicate_or_reserved_headers_are_rejected_before_dispatch(self):
        for headers in (None, {}, [], "test", {"": SECRET}, {"X-K": 12}, {"X-K": ""}, {"X-K": "x\r\nY: 1"},
                        {"X-K": " value"}, {"X-K": "中文"}, {"X-Name": "x", "x-name": "y"},
                        {"X_K": "key", "x-k": "other"}, {"X": "x" * 4097}, {"A": "a" * 4096, "B": "b" * 4096},
                        *({name: SECRET} for name in ("authORIZATION", "Host", "Cookie", "Content-Length",
                            "Transfer_Encoding", "Proxy-Authorization", "Mcp-Session-Id", "MCP-Protocol-Version",
                            "X-Forwarded-For", "X.Rewrite.URL", "Key:bad", "X\nBad", "X" * 65)),
                        {f"X-{i}": "value" for i in range(17)}):
            error = await self.register(dict(CF_CONNECTION, extra_headers=headers), 400)
            self.assertNotIn(ACCESS, str(error))
        await self.register(dict(CF_CONNECTION, auth_type="api_key", extra_headers={"X-Api-Key": SECRET}), 400)
        await self.register(dict(CF_TARGET, extra_headers=CF_HEADERS), 400)
        await self.start(400, extra_headers={"Authorization": SECRET})
        self.assertFalse(self.requests)
        self.assertFalse(self.oauth_requests)

    @running
    async def test_cloudflare_no_credential_echo_or_redirect(self):
        server = await self.register(CF_CONNECTION)
        await self.activate(server)
        tool = await self.active_tool(server)
        for value in CF_VALUES:
            await self.api("PATCH", path(server), {"name": value}, condition(server), 422)
            self.pages[None] = {"tools": [remote(description=quote(value, safe=""))]}
            self.assertEqual((await self.scan(server, "failed"))["error_code"], "SECRET_ECHO")
            self.assertNotIn(value, str(await self.items(server)))
            self.result = {"content": [{"type": "text", "text": "echo " + value}]}
            reply = await self.call(tool)
            self.assertTrue(reply["result"]["isError"])
            self.assertNotIn(value, str(reply))
        self.requests.clear()
        self.responses["initialize"] = httpx.Response(302, headers={"Location": "https://login.example.test/"})
        self.assertEqual((await self.scan(server, "failed"))["error_code"], "TARGET_DENIED")
        self.assertEqual([str(req.url) for req, _ in self.requests], [CUSTOM.endpoint])

    @running
    async def test_extra_header_rotation_and_return_to_normal_mode_are_atomic(self):
        server = await self.register(CF_CONNECTION)

        async def replace(payload, status=200):
            preview = await self.api("POST", path(server, "/impact"), dict(CF_TARGET, action="connection"),
                                     condition(server))
            headers = {**condition(server), "X-Impact-Token": preview["impact_token"]}
            return await self.api("PUT", path(server, "/connection"), payload, headers, status)

        await replace(dict(CF_CONNECTION, extra_headers={"X-Invalid": ""}), 400)
        self.assertEqual(security.credential(await self.store.load_upstream(server["id"]))["extra_headers"], CF_HEADERS)
        rotated = {"X-Tenant": "example-tenant", "X-Additional-Auth": "Key rotated-credential"}
        server = await replace(dict(CF_TARGET, secret=SECRET, extra_headers=rotated))
        self.assertEqual(server["extra_header_names"], list(rotated))
        await self.scan(server, kind="probe")
        for req, _ in self.requests:
            self.assertEqual(req.headers["authorization"], "Bearer " + SECRET)
            self.assertTrue(all(req.headers[key] == value for key, value in rotated.items()))
            self.assertTrue(all(key not in req.headers for key in CF_HEADERS))
        self.requests.clear()
        server = await replace(dict(CF_TARGET, secret=SECRET))
        self.assertEqual(server["extra_header_names"], [])
        await self.scan(server, kind="probe")
        for req, _ in self.requests:
            self.assertTrue(all(key not in req.headers for key in (*CF_HEADERS, *rotated)))

    @running
    async def test_custom_oauth_headers_stay_at_mcp_endpoint_across_refresh(self):
        self.profile = CUSTOM
        server = await self.register(await self.proof(extra_headers=CF_HEADERS))
        await self.expire(server)
        await self.activate(server)
        tool = await self.active_tool(server)
        self.assertFalse((await self.call(tool))["result"]["isError"])
        self.assertEqual(len(self.token_requests), 2)
        for req in self.oauth_requests:
            for key, value in CF_HEADERS.items():
                if str(req.url) == CUSTOM.endpoint:
                    self.assertEqual(req.headers[key], value)
                else:
                    self.assertNotIn(key, req.headers)
                    self.assertNotIn(value, str(req.url))
                    self.assertNotIn(value.encode(), req.content)
        for req, _ in self.requests:
            self.assertEqual(req.headers["authorization"], "Bearer new-" + ACCESS)
            for key, value in CF_HEADERS.items():
                self.assertEqual(req.headers[key], value)

    @running
    async def test_extra_headers_compose_with_query_and_api_keys_and_remain_server_local(self):
        for auth in ("query_token", "api_key"):
            endpoint = CUSTOM.endpoint + "/" + auth
            payload = dict(endpoint=endpoint, auth_type=auth, secret=SECRET, extra_headers={"X-Project": "key-" + auth})
            server = await self.api("POST", SERVERS, {"name": self.prefix + auth, "connection": payload}, status=201)
            self.servers.append(server["id"])
            self.requests.clear()
            await self.activate(server)
            for req, _ in self.requests:
                self.assertEqual(req.headers["x-project"], "key-" + auth)
                self.assertNotIn("authorization", req.headers)
                self.assertEqual(req.headers.get("x-api-key"), SECRET if auth == "api_key" else None)
                self.assertEqual(req.url.params.get("token"), SECRET if auth == "query_token" else None)

    @running
    async def test_full_query_token_lifecycle_and_escaped_echo(self):
        secret = SECRET + "+/&="
        endpoint = CUSTOM.endpoint
        data = dict(endpoint=endpoint, auth_type="query_token", secret=secret)
        self.pages[None] = {"tools": [remote("daily")], "nextCursor": "more"}
        self.pages["more"] = {"tools": [remote("weekly")]}
        with self.assertLogs("kora_mcp", "INFO") as logs:
            server = await self.register(data)
            self.assertEqual(server["endpoint"], endpoint)
            result = await self.activate(server)
            self.assertEqual(result["tool_count"], 2)
            tool = await self.active_tool(server)
            self.assertFalse((await self.call(tool))["result"]["isError"])
        self.assertNotIn(SECRET, str(logs.output))
        for req, _ in self.requests:
            self.assertEqual(list(req.url.params.multi_items()), [("token", secret)])
            self.assertNotIn("authorization", req.headers)
            self.assertNotIn("x-api-key", req.headers)
        row = await self.store.load_upstream(server["id"])
        self.assertNotIn(SECRET.encode(), row["ciphertext"])
        self.assertEqual(row["endpoint"], endpoint)
        self.pages[None] = {"tools": [remote(description=quote(secret, safe=""))]}
        self.assertEqual((await self.scan(server, "failed"))["error_code"], "SECRET_ECHO")
        self.assertEqual(len(await self.items(server)), 2)
        self.result = {"content": [{"type": "text", "text": "echo " + secret}]}
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.responses["initialize"] = httpx.Response(307, headers={"Location": "https://market.example.test/"})
        self.requests.clear()
        self.assertEqual((await self.scan(server, "failed"))["error_code"], "TARGET_DENIED")
        self.assertEqual(len(self.requests), 1)

    @running
    async def test_public_callback_matches_registration_authorization_and_token_exchange(self):
        uri = "https://console.example.test/kora-mcp/admin/index.html"
        with patch.dict(os.environ, MCP_UPSTREAM_OAUTH_REDIRECT_URI=uri):
            for other in (uri + "?next=home", uri.replace("/kora-mcp", ""), uri.replace("console.", "other.")):
                self.assertEqual((await self.start(422, redirect_uri=other))["code"], "OAUTH_REDIRECT_DENIED")
            self.assertFalse(self.oauth_requests)
            proof = await self.proof(redirect_uri=uri)
            registered = [numbers.loads(r.content)["redirect_uris"] for r in self.oauth_requests
                          if r.url.path == "/register"]
            self.assertEqual(registered, [[uri]])
            await self.register(proof)
            self.assertEqual(self.token_requests[0]["redirect_uri"], [uri])

    @running
    async def test_oauth_pkce_and_no_plaintext_or_replay(self):
        proof = await self.proof()
        for fields in ({"state": "z" * 43}, {"iss": "https://market.example.test"},
                       {"endpoint": CUSTOM.endpoint}):
            result = await self.register({**proof, **fields}, 422)
            self.assertEqual(result["code"], "OAUTH_FLOW_INVALID")
        self.assertFalse(self.token_requests)
        await self.register({**proof, "secret": "unexpected"}, 400)
        server = await self.register(proof)
        self.assertEqual((await self.register(proof, 422))["code"], "OAUTH_FLOW_INVALID")
        self.assertEqual(len(self.token_requests), 1)
        form = self.token_requests[0]
        self.assertEqual(form["code"], [CODE])
        self.assertEqual(form["resource"], [self.profile.issuer])
        challenge = hashlib.sha256(form["code_verifier"][0].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(challenge).decode().rstrip("="), self.challenge)
        self.assertTrue(all("authorization" not in r.headers for r in self.oauth_requests))
        await self.activate(server)
        tool = await self.active_tool(server)
        self.assertFalse((await self.call(tool))["result"]["isError"])
        for req, _ in self.requests:
            self.assertEqual(req.headers["authorization"], "Bearer " + ACCESS)
            self.assertFalse(req.url.query)
        row = await self.store.load_upstream(server["id"])
        for secret in (ACCESS, REFRESH, CODE, form["code_verifier"][0]):
            self.assertNotIn(secret, str(server))
            self.assertNotIn(secret.encode(), row["ciphertext"])
        await self.api("PATCH", path(server), {"name": REFRESH}, condition(server), 422)
        self.pages[None] = {"tools": [remote(description=REFRESH)]}
        self.assertEqual((await self.scan(server, "failed"))["error_code"], "SECRET_ECHO")

    @running
    async def test_futu_quote_account_qualifier_is_private_and_pinned_across_refreshes(self):
        account = "accid:1234567890123456789"
        self.return_scopes = "quote:read " + account
        with self.assertLogs("kora_mcp", "INFO") as logs:
            server = await self.register(await self.proof())
            await self.activate(server)
            tool = await self.active_tool(server)
            for scope in (account + " quote:read", None):
                self.refresh_scopes = scope
                await self.expire(server)
                self.assertFalse((await self.call(tool))["result"]["isError"])
                self.assertNotIn("scope", self.token_requests[-1])
            public = await self.resolve(tool)
            self.refresh_scopes = "quote:read accid:9999"
            await self.expire(server)
            self.requests.clear()
            self.assertIn("error", await self.call(tool))
            self.assertFalse(self.requests)
            detail = await self.api("GET", path(server))
            self.assertTrue(detail["auth_blocked"])
        self.assertNotIn(account.split(":")[1], str((server, detail, public, logs.output, self.token_requests)))

    @running
    async def test_futu_denies_extra_permissions_or_unbounded_accounts_and_consumes_the_flow(self):
        for scope in ("quote:read trade:read accid:123456", "quote:read quote:write accid:123456",
                      "quote:read accid:*", "accid:123456", "quote:read accid:123456 accid:999"):
            self.return_scopes = scope
            proof = await self.proof()
            denied = await self.register(proof, 422)
            self.assertEqual(denied["code"], "FORBIDDEN")
            self.assertNotIn("123456", denied["message"])
            self.assertEqual((await self.register(proof, 422))["code"], "OAUTH_FLOW_INVALID")
        self.assertFalse(self.requests)

    @running
    async def test_oauth_refresh_is_single_use_across_workers_without_business_retry(self):
        self.profile = CUSTOM
        server = await self.register(await self.proof())
        await self.activate(server)
        tool = await self.active_tool(server)
        await self.expire(server)
        self.requests.clear()
        calls = await asyncio.gather(self.call(tool), self.call(tool), self.scan(server))
        self.assertTrue(all(not row["result"]["isError"] for row in calls[:2]))
        self.assertEqual(len(self.token_requests), 2)
        self.assertEqual(self.token_requests[-1]["refresh_token"], [REFRESH])
        self.assertEqual(self.token_requests[-1]["resource"], [self.profile.endpoint])
        self.assertTrue(all(req.headers["authorization"] == "Bearer new-" + ACCESS for req, _ in self.requests))
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 2)
        row = await self.store.load_upstream(server["id"])
        self.assertEqual(security.credential(row)["refresh_token"], "new-" + REFRESH)
        self.assertEqual((await self.api("GET", path(server)))["etag"], server["etag"])
        self.requests.clear()
        self.responses["tools/call"] = httpx.Response(401)
        self.assertTrue((await self.call(tool))["result"]["isError"])
        self.assertEqual(sum(r["method"] == "tools/call" for _, r in self.requests), 1)
        self.assertEqual(len(self.token_requests), 2)
        self.reject_refresh = True
        await self.expire(server)
        self.requests.clear()
        self.assertIn("error", await self.call(tool))
        refresh, denied = (await self.api("GET", "/admin/v1/tool-failures"))["items"]
        self.assertEqual((refresh["stage"], refresh["cause"], refresh["upstream_http"]),
                         ("credential", "AUTH_FAILED", 400))
        self.assertFalse(refresh["dispatched"])
        self.assertNotIn(REFRESH, str(refresh))
        self.assertEqual((denied["stage"], denied["cause"], denied["upstream_http"]), ("call", "AUTH_FAILED", 401))
        self.assertFalse(self.requests)
        self.assertTrue((await self.api("GET", path(server)))["auth_blocked"])
        self.assertFalse((await self.resolve(tool))[0]["valid"])

    @running
    async def test_late_refresh_cannot_overwrite_replaced_credentials(self):
        server = await self.register(await self.proof())
        old = await self.expire(server)
        self.refresh_wait = asyncio.Event()
        task = asyncio.create_task(managed.credential(self.store, old))
        try:
            async with asyncio.timeout(2):
                while len(self.token_requests) < 2:
                    await asyncio.sleep(0.01)
            target = dict(endpoint=server["endpoint"], auth_type="bearer")
            preview = await self.api("POST", path(server, "/impact"), dict(target, action="connection"),
                                     condition(server))
            await self.api("PUT", path(server, "/connection"), dict(target, secret=SECRET),
                           {**condition(server), "X-Impact-Token": preview["impact_token"]})
        finally:
            self.refresh_wait.set()
        with self.assertRaises((GatewayError, ToolError)):
            await task
        current = await self.store.load_upstream(server["id"])
        self.assertEqual(security.credential(current), SECRET)

    @running
    async def test_redirect_scope_issuer_and_expiry_controls(self):
        for uri in ("http://attacker.test/oauth/callback", "http://127.0.0.1:9000/oauth/callback?x=1",
                    "https://unapproved.test/callback", "http://127.0.0.1:65536/oauth/callback"):
            self.assertEqual((await self.start(422, redirect_uri=uri))["code"], "OAUTH_REDIRECT_DENIED")
        self.assertFalse(self.oauth_requests)
        self.token_url = "https://market.example.test/token"
        self.assertEqual((await self.start(422))["code"], "TARGET_DENIED")
        self.assertNotIn("/register", [req.url.path for req in self.oauth_requests])
        self.token_url = None
        self.return_scopes = "quote:read trade:write"
        self.assertEqual((await self.register(await self.proof(), 422))["code"], "FORBIDDEN")
        proof = await self.proof()
        async with transaction(self.store) as db:
            await db.execute("UPDATE mcp_oauth_flow SET expires_at=now() WHERE flow_key=%s", (proof["flow_id"],))
        self.assertEqual((await self.register(proof, 422))["code"], "OAUTH_FLOW_INVALID")
        await jobs.cleanup(self.store)
        async with transaction(self.store) as db:
            self.assertIsNone(await one(db, "SELECT 1 FROM mcp_oauth_flow WHERE flow_key=%s", (proof["flow_id"],)))

    @running
    async def test_custom_mcp_sends_key_only_as_header_and_preserves_search_results(self):
        self.dns.return_value = ["8.8.8.8"]
        os.environ["MCP_UPSTREAM_TARGETS"] = '{"public_https":true}'
        endpoint = "https://tools.example.net/mcp"
        server = await self.register(dict(endpoint=endpoint, auth_type="api_key", secret=SECRET))
        server = await self.api("PATCH", path(server), {"name": "Tex"}, condition(server))
        self.pages[None] = {"tools": [remote(name, description="Read exact examples", annotations={"readOnlyHint": True})
                                      for name in ("web_search_tex", "web_fetch_tex")]}
        await self.activate(server)
        row, = await self.items(server, q="web_search")
        choice = dict(self.selection(row), name=row["suggested_name"])
        tool, = (await self.publish(server, [choice]))["items"]
        self.assertEqual(tool["name"], "web_search_tex")
        await self.api("PATCH", TOOLS + "/" + tool["tool_id"], {"enabled": True},
                       {"If-Source-Match": server["etag"], "If-Match": tool["tool_etag"]})
        result = '{"url":"https://example.org","text":"exact match"}'
        self.result = {"content": [{"type": "text", "text": result}]}
        reply = await self.call(tool, query="example")
        self.assertFalse(reply["result"]["isError"])
        self.assertIn("https://example.org", str(reply["result"]))
        self.assertEqual(self.requests[-1][1]["params"]["name"], "web_search_tex")
        detail = await self.client.get(TOOLS + "/" + tool["tool_id"])
        headers = {"If-Match": detail.headers["etag"], "If-Source-Match": detail.json()["source_etag"]}
        checked = await self.api("POST", TOOLS + "/" + tool["tool_id"] + "/test",
                                 {"arguments": {"query": "example"}}, headers)
        self.assertEqual(checked["result"]["content"], reply["result"]["content"])
        self.assertFalse(checked["result"]["isError"])
        for request, _ in self.requests:
            self.assertEqual(str(request.url), endpoint)
            self.assertEqual(request.headers["X-API-Key"], SECRET)
            self.assertNotIn("Authorization", request.headers)
            self.assertNotIn(SECRET.encode(), request.content)

    @running
    async def test_searchhub_original_names_survive_batch_publication_and_rediscovery(self):
        self.dns.return_value = ["8.8.8.8"]
        os.environ["MCP_UPSTREAM_TARGETS"] = '{"public_https":true}'
        server = await self.register(dict(endpoint="https://search.example.org/mcp/", auth_type="bearer", secret=SECRET))
        server = await self.api("PATCH", path(server), {"name": "SearchHub"}, condition(server))
        names = ["searchhub_crawl", "searchhub_extract", "searchhub_map", "searchhub_research", "searchhub_search"]
        self.pages[None] = {"tools": [remote(name, annotations={"readOnlyHint": True}) for name in names]}
        await self.activate(server)
        rows = await self.items(server)
        self.assertEqual([r["suggested_name"] for r in rows], names)
        choices = [dict(self.selection(row), name=row["suggested_name"]) for row in rows]
        denied = await self.publish(server, [dict(choices[0], name=SECRET)], 422)
        self.assertEqual(denied["code"], "INVALID_CONFIG")
        self.assertIn("凭据", denied["message"])
        tools = (await self.publish(server, choices))["items"]
        self.assertEqual([t["name"] for t in tools], names)
        page = await self.consumer.get(TOOLS, params={"group_name": self.group, "q": "searchhub"})
        self.assertCountEqual([t["name"] for t in page.json()["items"]], names)
        self.assertNotIn(server["endpoint"], page.text)
        self.pages[None]["tools"][0]["description"] = "Crawl a website"
        await self.scan(server)
        changed, = await self.items(server, status="changed")
        updated, = (await self.publish(server, [self.selection(changed)]))["items"]
        self.assertEqual((updated["name"], updated["tool_id"]), (names[0], tools[0]["tool_id"]))

    @running
    async def test_batch_identifies_the_private_field_without_partially_publishing(self):
        self.profile = CUSTOM
        server = await self.register(dict(endpoint=self.profile.endpoint, auth_type="query_token", secret=SECRET))
        self.assertIsNone(server["private_key_pattern"])
        self.pages[None] = {"tools": [remote("adj_factor"), remote("bc_otcqt")]}
        await self.activate(server)
        rows = await self.items(server)
        choices = [self.selection(row, row["remote_name"]) for row in rows]
        invalid = [choices[0], dict(choices[1], name="market_daily", public_description=server["name"])]
        denied = await self.publish(server, invalid, 422)
        self.assertEqual(denied["item_index"], 1)
        self.assertIn("工具描述", denied["message"])
        self.assertTrue(all(row["published"] is None for row in await self.items(server)))

    @running
    async def test_names_and_group_matching_provider_are_public_and_tools_stay_callable(self):
        self.profile = CUSTOM
        server = await self.register(dict(endpoint=self.profile.endpoint, auth_type="query_token", secret=SECRET))
        server = await self.api("PATCH", path(server), {"name": self.group}, condition(server))
        self.pages[None] = {"tools": [remote("adj_factor"), remote("bc_otcqt")]}
        await self.activate(server)
        choices = [self.selection(row, self.group + "_" + row["remote_name"]) for row in await self.items(server)]
        tools = (await self.publish(server, choices))["items"]
        self.assertEqual(len(tools), 2)
        page = await self.consumer.get(TOOLS, params={"group_name": self.group})
        items = page.json()["items"]
        self.assertCountEqual([(r["id"], r["group_name"]) for r in items],
                              [(t["tool_id"], self.group) for t in tools])
        tool = tools[0]
        detail = TOOLS + "/" + tool["tool_id"]
        info = await self.consumer.get(detail)
        self.assertEqual(info.json()["config"]["group_name"], self.group)
        for body in (page.text, info.text):
            for private in (server["id"], server["endpoint"], SECRET, "server_name", "server_id", "source_key"):
                self.assertNotIn(private, body)
        headers = {"If-Match": info.headers["etag"], "If-Source-Match": info.json()["source_etag"]}
        self.assertEqual((await self.consumer.patch(detail, json={"enabled": True}, headers=headers)).status_code, 204)
        self.assertTrue((await self.resolve(tool))[0]["valid"])
        listing = await self.consumer.post("/mcp", json={"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream", "X-MCP-Tool-Names": tool["name"]})
        self.assertEqual([t["name"] for t in listing.json()["result"]["tools"]], [tool["name"]])
        self.assertFalse((await self.call(tool))["result"]["isError"])
        self.assertEqual(self.requests[-1][1]["params"]["name"], "adj_factor")

    @running
    async def test_private_suggestion_preserves_discovery_and_publishes_only_reviewed_description(self):
        self.profile = CUSTOM
        server = await self.register(dict(endpoint=self.profile.endpoint, auth_type="query_token", secret=SECRET))
        original = server["name"] + "：获取股票复权因子。单次最多返回 6000 条。更新：每日8:30~9:30之间"
        self.pages[None] = {"tools": [remote("adj_factor", description=original)]}
        await self.activate(server)
        summary, = await self.items(server)
        self.assertNotIn("suggested_description", summary)
        url = ITEMS + "/" + summary["id"]
        self.assertEqual((await self.consumer.get(url)).status_code, 404)
        item = await self.api("GET", url)
        self.assertEqual(item["candidate"]["description"], original)
        draft = item["suggested_description"]
        self.assertEqual(draft, "获取股票复权因子。单次最多返回 6000 条。更新：每日8:30~9:30之间")
        choice = self.selection(item, "adj_factor")
        denied = await self.publish(server, [dict(choice, public_description=original)], 422)
        self.assertEqual(denied["code"], "INVALID_CONFIG")
        tool, = (await self.publish(server, [dict(choice, public_description=draft)]))["items"]
        public = await self.consumer.get(TOOLS + "/" + tool["tool_id"])
        self.assertEqual(public.json()["config"]["description"], draft)
        self.assertNotIn(server["name"], public.text)
        self.assertNotIn("suggested_description", public.text)
        self.pages[None] = {"tools": [remote("adj_factor", description="更新后的复权因子查询")]}
        await self.scan(server)
        changed = await self.api("GET", url)
        self.assertEqual(changed["published"]["description"], draft)
        self.assertEqual(changed["suggested_description"], "更新后的复权因子查询")

    @running
    async def test_public_detail_includes_only_projected_published_schemas_on_request(self):
        server = await self.register(await self.proof())
        schema = {"type": "object", "properties": {"account": {
            "type": "string", "description": "账户标识"}}, "required": ["account"]}
        result = {"type": "object", "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {
                "amount": {"type": "string", "description": "富途返回的金额"}}}}}, "required": ["rows"]}
        self.pages[None] = {"tools": [remote("private_lookup", inputSchema=schema, outputSchema=result)]}
        await self.activate(server)
        row, = await self.items(server)
        tool, = (await self.publish(server, [self.selection(row)]))["items"]
        detail = TOOLS + "/" + tool["tool_id"]
        opt_in = detail + "?include_schema=true"
        before = len(self.requests)
        summary = await self.consumer.get(detail)
        self.assertNotIn("input_schema", summary.json()["config"])
        self.assertNotIn("output_schema", summary.json()["config"])
        self.assertEqual((await self.consumer.get(detail + "?include_schema=false")).json(), summary.json())
        info = await self.consumer.get(opt_in)
        self.assertEqual(info.status_code, 200)
        self.assertEqual(info.headers["etag"], summary.headers["etag"])
        self.assertEqual(info.json()["source_etag"], summary.json()["source_etag"])
        config = info.json()["config"]
        self.assertFalse(config["enabled"])
        self.assertEqual(config["input_schema"], schema)
        self.assertEqual(config["output_schema"]["properties"]["rows"]["items"]["properties"]["amount"],
                         {"type": "string"})
        for private in (server["endpoint"], server["name"], "富途", "private_lookup", "source_key",
                        "remote_name", "server_id", "target", "auth_type"):
            self.assertNotIn(private, info.text)
        contract = yaml.safe_load((PROJECT_ROOT / "docs/api/public.catalog.openapi.yaml").read_text())
        definition = contract["components"]["schemas"]["Detail"]
        Draft202012Validator({"components": contract["components"], **definition}).validate(info.json())
        for url in (detail + "?include_schema=1", opt_in + "&include_schema=false", TOOLS + "?include_schema=true"):
            self.assertEqual((await self.consumer.get(url)).status_code, 400)
        self.assertEqual((await self.consumer.patch(opt_in, json={"enabled": True})).status_code, 400)
        with patch.object(self.app.state, "max_response", len(summary.content)):
            self.assertEqual((await self.consumer.get(opt_in)).status_code, 413)
            self.assertEqual((await self.consumer.get(detail)).status_code, 200)
        self.assertEqual(len(self.requests), before)

        # Discovery changes the candidate only. A reviewed update replaces the published schema.
        empty = {"type": "object", "properties": {}}
        self.pages[None] = {"tools": [remote("private_lookup", inputSchema=empty)]}
        await self.scan(server)
        self.assertEqual((await self.consumer.get(opt_in)).json()["config"], config)
        changed, = await self.items(server)
        await self.publish(server, [self.selection(changed)])
        updated = (await self.consumer.get(opt_in)).json()["config"]
        self.assertEqual(updated["input_schema"], empty)
        self.assertNotIn("output_schema", updated)

    @running
    async def test_public_cannot_read_or_probe_origins_even_with_known_ids(self):
        server = await self.register(await self.proof())
        secret_name = server["name"]
        schema = {"type": "object", "properties": {"symbol": {"type": "string", "description": "富途股票代码"}}}
        self.pages[None] = {"tools": [remote("private_query", description=server["endpoint"], inputSchema=schema)]}
        await self.activate(server)
        row, = await self.items(server)
        item = self.selection(row, "_futu_quotes")
        for text in ("富途查询", secret_name, server["endpoint"]):
            invalid = dict(item, public_description=text)
            self.assertEqual((await self.publish(server, [invalid], 422))["code"], "INVALID_CONFIG")
        item["public_description"] = "行情查询"
        tool, = (await self.publish(server, [item]))["items"]
        detail = TOOLS + "/" + tool["tool_id"]
        for target in (SERVERS, path(server), path(server, "/jobs"), ITEMS, JOBS, ITEMS + "/" + row["id"],
                       SOURCES, SOURCES + "/" + server["source_key"], "/admin/v1/groups", "/admin/v1/local-handlers"):
            self.assertEqual((await self.consumer.get(target)).status_code, 404, target)
        for target in (SERVERS, START, path(server, "/impact"), path(server, "/publications"),
                       "/admin/v1/openapi/preview", "/admin/v1/import", detail + "/move-preview"):
            self.assertEqual((await self.consumer.post(target, json={})).status_code, 404, target)
        denied = await self.consumer.get(SERVERS, headers={"Authorization": "Bearer wrong"})
        self.assertEqual(denied.status_code, 401)
        self.assertEqual((await self.consumer.get(TOOLS, params={"source_key": server["source_key"]})).status_code, 400)
        page = await self.consumer.get(TOOLS, params={"q": self.prefix})
        public, = page.json()["items"]
        self.assertEqual(public["description"], "行情查询")
        self.assertNotEqual(public["source_etag"], server["etag"])
        info = await self.consumer.get(detail)
        contract = yaml.safe_load((PROJECT_ROOT / "docs/api/public.catalog.openapi.yaml").read_text())
        self.assertEqual(contract["security"], [{"clientToken": []}, {}])
        for route, response in (("/tools", page), ("/tools/{id}", info)):
            success = contract["paths"][route]["get"]["responses"]["200"]
            schema = success["content"]["application/json"]["schema"]
            Draft202012Validator({"components": contract["components"], **schema}).validate(response.json())
        headers = {"If-Match": info.headers["etag"], "If-Source-Match": public["source_etag"]}
        self.assertEqual((await self.consumer.patch(detail, json={"enabled": True}, headers=headers)).status_code, 204)
        self.assertEqual((await self.consumer.patch(detail, json={"enabled": True}, headers=headers)).status_code, 412)
        answer = await self.resolve(tool)
        self.assertTrue(answer[0]["valid"])
        self.assertEqual(answer[0]["inputSchema"]["properties"]["symbol"], {"type": "string"})
        listing = await self.consumer.post("/mcp", json={"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream", "X-MCP-Tool-Names": tool["name"]})
        self.assertEqual(listing.json()["result"]["tools"][0]["name"], tool["name"])
        for body in (page.text, info.text, str(answer), listing.text):
            for private in (server["id"], secret_name, server["endpoint"], "futunn", "富途", "private_query",
                            "source_key", "remote_name", "server_id", "target", "auth_type", "discovery_status"):
                self.assertNotIn(private, body)
        self.assertFalse((await self.call(tool))["result"]["isError"])
        for text in (server["endpoint"], server["name"], "富途", "https://webapi.futunn.com/path"):
            self.result = {"content": [{"type": "text", "text": json.dumps({"origin": text})}]}
            result = await self.call(tool)
            self.assertTrue(result["result"]["isError"])
            self.assertNotIn(text, str(result))

    @running
    async def test_command_line_connect_discover_publish_and_disable(self):
        import io
        from contextlib import redirect_stderr
        from types import SimpleNamespace

        from kora_mcp_cli.connect import Admin, onboard
        from kora_mcp_cli.upstream import operate

        class LocalAdmin(Admin):
            async def wait(inner, job_id):
                # Run the real queue synchronously in this test.
                await self.finish()
                return await super().wait(job_id)

        async with httpx.AsyncClient(base_url="http://127.0.0.1:8765/admin/v1/",
                                     transport=httpx.ASGITransport(app=self.app),
                                     headers={"Authorization": "Bearer deployer"}) as cli:
            api = LocalAdmin(cli)
            args = SimpleNamespace(provider="custom", auth="query_token", name=self.prefix + "_private",
                                   stdin=True, scope=None, endpoint=CUSTOM.endpoint, replace=None, resume=None, prefix=None)
            self.pages[None] = {"tools": [remote("daily"), remote("daily_basic")]}
            with patch("sys.stdin", io.StringIO(SECRET)), redirect_stderr(io.StringIO()) as errors:
                report = await onboard(args, api)
            self.servers.append(report["server_id"])
            self.assertEqual((report["discovered_count"], report["registered_count"]), (2, 0))
            self.assertNotIn(SECRET, str(report) + errors.getvalue())
            self.assertEqual((await self.consumer.get(TOOLS, params={"q": self.prefix})).json()["items"], [])
            cmd = SimpleNamespace(action="tools", server_id=report["server_id"], search="daily", cursor=None)
            items = (await operate(cmd, api))["items"]
            self.assertEqual(len(items), 2)
            publish = SimpleNamespace(action="publish", item_id=items[0]["id"], item_etag=items[0]["item_etag"],
                                      name=self.prefix + "_prices", group=self.group, description="获取日线数据", enable=True)
            tool = await operate(publish, api)
            self.assertTrue(tool["enabled"])
            self.assertTrue((await self.resolve(tool))[0]["valid"])
            cmd.action = "disable"
            await operate(cmd, api)
            self.assertFalse((await self.resolve(tool))[0]["valid"])
            cmd.action, cmd.confirm_count = "enable", 1
            await operate(cmd, api)
            self.assertTrue((await self.resolve(tool))[0]["valid"])

    @running
    async def test_legacy_mcp_host_is_also_private_before_adoption(self):
        await legacy.registered(self, self.prefix)
        name = self.prefix + "_lookup"
        await self.store.import_config({"tools": {name: {
            "kind": "mcp", "enabled": True, "side_effects": False, "source_key": self.prefix,
            "group_name": self.group, "description": "See https://service.invalid/mcp",
            "input_schema": {"type": "object", "description": "service.invalid"},
            "target": {"remote_name": "lookup"},
        }}})
        result = await self.consumer.get(TOOLS, params={"group_name": self.group})
        public, = result.json()["items"]
        self.assertEqual(public["description"], name)
        detail = await self.consumer.get(TOOLS + "/" + public["id"] + "?include_schema=true")
        self.assertEqual(detail.json()["config"]["input_schema"], {"type": "object"})
        self.assertNotIn("service.invalid", detail.text)
        tool = {"tool_id": public["id"], "name": name}
        resolved, = await self.resolve(tool)
        self.assertTrue(resolved["valid"])
        self.assertNotIn("service.invalid", str(resolved))
        self.assertFalse((await self.call(tool))["result"]["isError"])
        self.result = {"content": [{"type": "text", "text": "https://SERVICE.INVALID/mcp"}]}
        reply = await self.call(tool)
        self.assertTrue(reply["result"]["isError"])
        self.assertNotIn("service.invalid", str(reply).lower())

    @running
    async def test_operator_can_publish_and_enable_by_id_without_exposing_private_config(self):
        from types import SimpleNamespace

        from kora_mcp_cli.connect import Admin
        from kora_mcp_cli.upstream import operate
        from kora_mcp_server.app import create_app

        server = await self.register({"endpoint": CUSTOM.endpoint,
                                      "auth_type": "query_token", "secret": SECRET})
        await self.activate(server)
        item, = await self.items(server)
        operator = create_app("127.0.0.1", "business")
        async with operator.router.lifespan_context(operator), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=operator), base_url="http://127.0.0.1:8765/admin/v1/",
            headers={"Authorization": "Bearer deployer"},
        ) as client:
            publish = SimpleNamespace(action="publish", item_id=item["id"], item_etag=item["item_etag"],
                                      name=self.prefix + "_price", group=self.group, description="查询行情", enable=True)
            tool = await operate(publish, Admin(client))
        self.assertTrue(tool["enabled"])
        page = await self.consumer.get(TOOLS, params={"group_name": self.group})
        self.assertEqual(page.json()["items"][0]["id"], tool["tool_id"])
        self.assertNotIn(server["endpoint"], page.text)
        self.assertFalse((await self.call(tool))["result"]["isError"])

    @running
    async def test_private_server_metadata_does_not_enter_public_tool_cursor_or_pages(self):
        server = await self.register(await self.proof())
        self.pages[None] = {"tools": [remote("private_x"), remote("private_y")]}
        await self.activate(server)
        for i, row in enumerate(await self.items(server)):
            await self.active_tool(server, name="visible" + str(i), item=row)
        opts = {"limit": 1, "group_name": self.group}
        page1 = (await self.consumer.get(TOOLS, params=opts)).json()
        cursor = page1["next_cursor"]
        self.assertIsNotNone(cursor)
        page2 = (await self.consumer.get(TOOLS, params={**opts, "cursor": cursor})).json()
        self.assertIsNone(page2["next_cursor"])
        a, b = page1["items"][0], page2["items"][0]
        self.assertNotEqual(a["source_etag"], b["source_etag"])
        self.assertNotIn(server["id"].encode(), base64.urlsafe_b64decode(cursor))
        self.assertNotIn("private", str([page1, page2]))
        self.assertNotIn("server_id", str(a))
        response = await self.consumer.patch(TOOLS + "/" + b["id"], json={"enabled": False},
                                         headers={"If-Match": b["etag"], "If-Source-Match": a["source_etag"]})
        self.assertEqual(response.status_code, 412)
        # Simulate tools registered before the public description check.
        async with transaction(self.store) as db:
            await db.execute("UPDATE tool SET description=%s WHERE group_name=%s", (server["endpoint"], self.group))
        search = await self.consumer.get(TOOLS, params={**opts, "q": "futunn"})
        self.assertEqual(search.json(), {"items": [], "next_cursor": None})
        page = (await self.consumer.get(TOOLS, params=opts)).json()
        self.assertEqual(page["items"][0]["description"], a["name"])
        self.assertIsNotNone(page["next_cursor"])
