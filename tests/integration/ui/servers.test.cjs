const assert = require("node:assert/strict");
const { test } = require("node:test");
const { join } = require("node:path");
const { consolePage, api, toolId } = require("./helpers.cjs");

const root = "/admin/v1/";
const uuid = n => "7b27611a-11f3-4672-bbdc-00000000000" + n;
const sid = uuid(1), iid = uuid(2), tid = uuid(3), itemTag = '"' + uuid(4) + '"';
const origin = "http://127.0.0.1", callback = origin + "/oauth/callback", state = "s".repeat(43);
const publicBase = "https://console.example.test/kora-mcp";
const profiles = {
  futu: { name: "富途", endpoint: "https://mcp.futunn.com/mcp", oauth_origin: "https://webapi.futunn.com",
    auth_type: "oauth2", scopes: ["quote:read"] },
};
const custom = { name: "MarketFeed", endpoint: "https://feed.example.test/mcp/", auth_type: "query_token" };
const oauthFlow = redirectUri => ({ flow_id: uuid(5), authorization_url: profiles.futu.oauth_origin + "/confirm?" +
  new URLSearchParams({ state, redirect_uri: redirectUri, scope: "quote:read", code_challenge_method: "S256" }) });
const flow = oauthFlow(callback);
const button = (page, scope, name) => page.locator(scope).getByRole("button", { name, exact: true });
const ok = items => ({ json: { items, next_cursor: null } });
const summary = ({ candidate, ...row }) => ({ ...row, read_only_hint: candidate?.read_only_hint ?? null });

async function fixture(t, opts = {}) {
  const history = [];
  const redirectUri = opts.redirectUri ?? callback;
  const tag = '"' + uuid(6) + '"';
  const server = { id: sid, ...(opts.futu ? profiles.futu : custom), etag: tag, enabled: true, credential_configured: true,
    private_key_pattern: opts.keyPattern || null,
    timeout_ms: opts.timeout ?? 30000, prefix: "", auto_discover: false, interval_seconds: opts.interval ?? 600,
    health: "healthy", last_checked_at: null, last_discovered_at: null, discovered_count: 1, registered_count: 0 };
  const item = { server_id: sid, id: iid, remote_name: "daily", suggested_name: "daily", status: "new",
    item_etag: itemTag, source_etag: tag, published: null, blocked_reason: null,
    suggested_description: "日线 <img src=x onerror=alert(1)>",
    candidate: { description: "日线 <img src=x onerror=alert(1)>", input_schema: { type: "object" },
      output_schema: null, read_only_hint: opts.hint ?? true } };
  const entries = [item];
  if (opts.batch) entries.push({ ...item, id: uuid(9), remote_name: "adj_factor", suggested_name: "adj_factor",
    suggested_description: "获取股票复权因子，单次最多返回 6000 条。",
    candidate: { ...item.candidate, description: "MarketFeed：获取股票复权因子，单次最多返回 6000 条。" } });
  let created = !!opts.created;
  const page = await consolePage(t, (req, path, params) => {
    const route = path.slice(root.length), method = req.method();
    const value = req.postData() ? req.postDataJSON() : null;
    history.push({ route, method, value, headers: req.headers(), url: req.url() });
    if (path === api) return ok([]);
    if (route === "mcp-profiles") return { json: { profiles, redirect_uri: redirectUri } };
    if (route === "mcp-oauth/start") return { json: opts.flow || oauthFlow(redirectUri) };
    if (route === "mcp-servers" && method === "GET") {
      if (params.get("cursor")) return ok([{ ...server, name: "第二页" }]);
      if (params.get("q")) return ok([]);
      return { json: { items: created ? [server] : [], next_cursor: opts.paged ? "page2" : null } };
    }
    if (route === "mcp-servers" && method === "POST") {
      if (opts.scopeDenied) return { status: 422, json: { code: "FORBIDDEN",
        message: "富途返回了额外权限或无法识别的账户范围，网关已拒绝该令牌。", request_id: uuid(9) } };
      created = true;
      Object.assign(server, { name: value.name, enabled: false, endpoint: value.connection.endpoint,
        auth_type: value.connection.auth_type, extra_header_names: Object.keys(value.connection.extra_headers || {}) });
      return { status: 201, json: server };
    }
    const base = "mcp-servers/" + sid;
    if (route === base) {
      if (method === "PATCH") Object.assign(server, value);
      return { json: server };
    }
    if (route === base + "/jobs") return { status: 202, json: { id: uuid(value.kind === "probe" ? 7 : 8) } };
    if (route === base + "/impact") return { json: { affected_count: server.registered_count, items: [],
      impact_token: "proof", next_cursor: null } };
    if (route === base + "/enabled") {
      server.enabled = value.enabled;
      return { json: { id: sid, enabled: server.enabled, job_id: value.enabled ? uuid(8) : null } };
    }
    if (route === base + "/connection") return { json: server };
    const job = { server_id: sid, id: uuid(7), kind: "probe", status: opts.jobError ? "failed" : "succeeded",
      error_code: opts.jobError || null, trigger_kind: "manual" };
    if (route === "mcp-jobs/" + uuid(7)) {
      if (opts.jobError === "AUTH_FAILED") {
        Object.assign(server, { auth_blocked: true, health: "auth_failed", last_error_code: opts.jobError });
      }
      return { json: job };
    }
    if (route === "mcp-jobs/" + uuid(8)) return { json: { ...job, id: uuid(8), tool_count: 1, kind: "discover" } };
    if (route === "mcp-jobs") return ok([job]);
    if (route === "mcp-items" && opts.futu) {
      if (params.get("category") === "futu_market") {
        const names = ["quote_cur_kline", "quote_history_kline", "quote_market_snapshot", "quote_stock_quote"];
        const items = names.map(remote_name => ({ ...summary(item), id: toolId(remote_name), remote_name }));
        return { json: { items, total: items.length, next_cursor: null } };
      }
      const quotes = params.get("category") === "futu_quotes";
      const items = Array.from({ length: Number(params.get("limit")) }, (_, index) => {
        const name = quotes ? "quote_history_kline" : "account_funds";
        const remote_name = index ? name + "_" + index : name;
        return { ...summary(item), remote_name, id: toolId(remote_name) };
      });
      return { json: { items, total: quotes ? 132 : 170, next_cursor: params.has("cursor") ? "p3" : "p2" } };
    }
    if (route === "mcp-items") return opts.offline ? { status: 503, json: { message: "暂时离线" } } : ok(entries.map(summary));
    const detail = entries.find(entry => route === "mcp-items/" + entry.id);
    if (detail) {
      if (opts.stale) return { json: { ...detail, item_etag: '"different"' } };
      return { json: detail };
    }
    if (route === "groups") return ok((opts.groups || ["market"]).map(group_name => ({ group_name, config: { enabled: true } })));
    if (method === "GET" && route === "groups/market") {
      return { json: { group_name: "market", config: { enabled: !opts.groupDisabled } } };
    }
    if (method === "PUT" && ["groups/quotes", "groups/MARKETFEED_data"].includes(route)) {
      return { status: 201, json: { group_name: route.split("/")[1], config: value } };
    }
    if (route === base + "/publications") {
      const items = value.items.map(entry => {
        const row = entries.find(record => record.id === entry.item_id);
        row.status = "current";
        row.published = { ...(row.published || { name: entry.name, group_name: entry.group_name, enabled: false,
          tool_id: row.id === iid ? tid : uuid(0) }), tool_etag: tag, description: entry.public_description };
        return { item_id: row.id, ...row.published };
      });
      server.registered_count = entries.filter(row => row.published).length;
      return { json: { source_etag: tag, items } };
    }
    if (opts.testing && route === "tools/" + tid && method === "GET") {
      return { headers: { ETag: opts.staleTool ? '"changed"' : tag }, json: {
        name: item.published.name, id: tid, server_id: sid, remote_name: item.remote_name, source_etag: tag,
        config: { kind: "mcp", group_name: "market", source_key: "server", enabled: true, side_effects: false,
          timeout_ms: 10000, target: { remote_name: item.remote_name }, description: "查询行情",
          input_schema: { type: "object", properties: { symbol: { type: "string" } } } },
      } };
    }
    if (opts.testing && route === "tools/" + tid + "/test" && method === "POST") {
      return { json: { request_id: "demo", elapsed_ms: 12,
        result: { isError: false, content: [{ type: "text", text: '{"price":"22.222"}' }] } } };
    }
    if (route === "tools/" + tid) {
      if (opts.switchError) return { status: 412, json: { code: "PRECONDITION_FAILED" } };
      item.published.enabled = true;
      return { status: 204, headers: { ETag: tag } };
    }
  }, opts.gatewayBase);
  await page.click("nav [data-resource=servers]");
  await page.locator("#server-page").waitFor();
  t.after(() => {
    assert.ok(history.every(row => row.headers.authorization === "Bearer temp-admin"));
    assert.ok(history.every(row => !row.url.includes("private-test") && !row.url.includes("code=")));
  });
  return { page, history, tag, item, entries, server };
}

async function fillCustom(page, value) {
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", custom.name);
  await page.fill("#connect-endpoint", custom.endpoint);
  await page.selectOption("#connect-auth", custom.auth_type);
  await page.fill("#connect-secret", value);
  await page.click("#connect-submit");
}
async function publish(page, newGroup = false) {
  await page.check(".item-check");
  await page.click("#review-selected");
  await page.locator("#server-review").waitFor();
  assert.equal(await page.locator("#review-items img").count(), 0);
  assert.equal(await page.inputValue(".publish-description"), "日线 <img src=x onerror=alert(1)>");
  await page.fill(".publish-name", "market_daily");
  await page.fill(".publish-description", "查询日线行情");
  if (newGroup) {
    await page.click("#new-group");
    await page.fill("#new-group-form input", "quotes");
    await page.click("#new-group-form button[type=submit]");
    await page.waitForFunction(() => document.querySelector("#publish-group").value === "quotes");
  } else await page.selectOption("#publish-group", "market");
  await page.check("#publish-enable");
  await page.check("#confirm-read");
  await page.click("#publish-submit");
  await page.locator("#server-view .server-message").filter({ hasText: "已发布 1" }).waitFor();
}

test("custom query token is sent separately, discovery and publication keep review conditions", async t => {
  const { page, history, tag } = await fixture(t);
  await fillCustom(page, "private-test+/=");
  await page.locator(".item-check").waitFor();
  assert.equal(await page.inputValue("#connect-secret"), "");
  assert.ok(!(await page.locator("body").innerText()).includes("private-test"));
  const writes = history.filter(r => r.method !== "GET");
  assert.deepEqual(writes.map(r => r.method), ["POST","POST","POST","PATCH"]);
  assert.deepEqual(writes[0].value.connection, { endpoint: custom.endpoint, auth_type: "query_token", secret: "private-test+/=" });
  assert.equal(writes[1].value.kind, "probe");
  assert.equal(writes[3].headers["x-impact-token"], "proof");
  assert.equal(writes[3].headers["if-match"], tag);
  await publish(page, true);
  const pub = history.find(r => r.route.endsWith("/publications"));
  assert.equal(pub.headers["if-source-match"], tag);
  assert.deepEqual(pub.value.items, [{ action: "create", item_id: iid, item_etag: itemTag,
    name: "market_daily", group_name: "quotes", side_effects: false, public_description: "查询日线行情" }]);
  assert.equal(history.find(r => r.route === "groups/quotes").headers["if-none-match"], "*");
  const enabled = history.find(r => r.route === "tools/" + tid);
  assert.equal(enabled.headers["if-source-match"], tag);
  assert.equal(enabled.headers["if-match"], tag);
  assert.deepEqual(enabled.value, { enabled: true });
});

test("published server items can be tested from the list and from the tool detail", async t => {
  const opts = { created: true, testing: true, groupDisabled: true };
  const { page, history, item, tag } = await fixture(t, opts);
  item.status = "current";
  item.published = { name: "market_daily", group_name: "market", tool_id: tid, tool_etag: tag,
    enabled: true, side_effects: false, description: "查询行情" };
  await page.click(".server-row .name");
  await button(page, "#server-entries", "测试").click();
  await page.locator("#tool-test").waitFor();
  assert.equal(await page.innerText("#test-name"), "market_daily");
  assert.ok(await page.isHidden("#edit-form button[type=submit]"));
  await page.locator("#test-note").filter({ hasText: /market.*已停用/ }).waitFor();
  assert.ok(await page.isDisabled("#test-run"));
  await page.click("#edit-form [data-close]");
  opts.groupDisabled = false;
  await button(page, "#server-entries", "查看").click();
  await button(page, "#server-review", "测试").click();
  await page.locator("#test-fields").getByLabel("symbol").fill("XYZ");
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  assert.match(await page.innerText("#test-output"), /22.222/);
  const posts = history.filter(r => r.method === "POST");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].route, "tools/" + tid + "/test");
  assert.deepEqual(posts[0].value, { arguments: { symbol: "XYZ" } });
  await page.click("#edit-form [data-close]");
  opts.staleTool = true;
  await button(page, "#server-review", "测试").click();
  await page.locator("#server-review .server-message").filter({ hasText: "已变化" }).waitFor();
  assert.ok(await page.isHidden("#tool-test"));
});

test("Gateway publishes all five SearchHub tools with their original suggested names", async t => {
  const { page, history, entries, item } = await fixture(t, { created: true, keyPattern: "searchhub" });
  const names = ["searchhub_crawl", "searchhub_extract", "searchhub_map", "searchhub_research", "searchhub_search"];
  entries.splice(0, 1, ...names.map(name => ({ ...item, id: toolId(name), remote_name: name,
    suggested_name: name, suggested_description: "Read web content" })));
  await page.click(".server-row .name");
  await page.check("#items-select-all");
  await page.click("#review-selected");
  await page.locator("#server-review").waitFor();
  assert.deepEqual(await page.locator(".publish-name").evaluateAll(fields => fields.map(f => f.value)), names);
  await page.selectOption("#publish-group", "market");
  await page.check("#confirm-read");
  await page.click("#publish-submit");
  await page.locator("#server-view .server-message").filter({ hasText: "已发布 5" }).waitFor();
  const rows = history.find(r => r.route.endsWith("/publications")).value.items;
  assert.deepEqual(rows.map(r => r.name), names);
});

test("Gateway allows provider labels in tools and groups but still rejects duplicate names", async t => {
  const { page, history } = await fixture(t, { created: true, batch: true, keyPattern: "marketfeed",
    groups: ["marketfeed", "test_MarketFeed", "market_data"] });
  await page.click(".server-row .name");
  await page.getByLabel("选择 daily").check();
  await page.getByLabel("选择 adj_factor").check();
  await page.click("#review-selected");
  await page.locator("#server-review").waitFor();
  assert.match(await page.innerText("#publish-group-note"), /展示给客户端/);
  assert.equal(await page.locator("#publish-group option:disabled").count(), 0);
  assert.equal(await page.textContent('#publish-group option[value=marketfeed]'), "marketfeed");
  await page.selectOption("#publish-group", "marketfeed");
  const draft = page.locator(".publish-description").first();
  await draft.fill("保留手动修改");
  await page.check("#confirm-read");
  await page.locator(".publish-name").first().fill("adj_factor");
  await page.click("#publish-submit");
  await page.locator("#server-review .error").filter({ hasText: "公开工具名不能重复" }).waitFor();
  assert.ok(!history.some(r => r.route.endsWith("/publications")));
  await page.locator(".publish-name").first().fill("marketfeed_daily");
  await page.click("#publish-submit");
  await page.locator("#server-view .server-message").filter({ hasText: "已发布 2" }).waitFor();
  const rows = history.find(r => r.route.endsWith("/publications")).value.items;
  assert.deepEqual(rows.map(r => r.group_name), ["marketfeed", "marketfeed"]);
  assert.deepEqual(rows.map(r => r.name), ["marketfeed_daily", "adj_factor"]);
  assert.equal(rows[0].public_description, "保留手动修改");
});

test("Gateway selects a newly created provider group without losing the draft", async t => {
  const { page, history } = await fixture(t, { created: true, keyPattern: "marketfeed" });
  await page.click(".server-row .name");
  await button(page, "#server-entries", "发布").click();
  await page.fill(".publish-description", "保留手动修改");
  await page.click("#new-group");
  await page.fill("#new-group-form input", "MARKETFEED_data");
  await page.click("#new-group-form button[type=submit]");
  await page.locator("#server-group").waitFor({ state: "hidden" });
  assert.equal(await page.inputValue("#publish-group"), "MARKETFEED_data");
  assert.equal(await page.inputValue(".publish-description"), "保留手动修改");
  assert.equal(history.find(r => r.route === "groups/MARKETFEED_data").headers["if-none-match"], "*");
  assert.ok(!history.some(r => r.route.endsWith("/publications")));
});

test("groups with a provider label remain selectable", async t => {
  const { page } = await fixture(t, { created: true, keyPattern: "marketfeed", groups: ["marketfeed"] });
  await page.click(".server-row .name");
  await button(page, "#server-entries", "发布").click();
  await page.selectOption("#publish-group", "marketfeed");
  assert.equal(await page.inputValue("#publish-group"), "marketfeed");
});

test("select all follows individual selections, skips ineligible tools and clears without publishing", async t => {
  const { page, history, item, entries } = await fixture(t, { created: true });
  const published = { name: "old", group_name: "market", side_effects: false, enabled: true };
  const add = (remote_name, props) => entries.push({ ...item, id: toolId(remote_name), remote_name, ...props });
  add("unmarked", { candidate: { ...item.candidate, read_only_hint: null } });
  add("changed", { status: "changed", blocked_reason: "UPDATE_REQUIRED", published });
  add("review", { status: "review", blocked_reason: "REVIEW_REQUIRED", published });
  add("synced", { status: "current", published });
  add("missing", { status: "missing", blocked_reason: "REMOTE_MISSING" });
  add("blocked", { blocked_reason: "SERVER_DISABLED" });
  add("write", { candidate: { ...item.candidate, read_only_hint: false } });
  add("write_update", { status: "changed", published: { ...published, side_effects: true } });
  await page.click(".server-row .name");
  const all = page.getByRole("checkbox", { name: "全选本页" });
  await all.waitFor();
  assert.equal(await all.isChecked(), false);
  assert.ok(await page.isDisabled("#review-selected"));
  await page.getByLabel("选择 daily").check();
  assert.ok(await all.evaluate(el => el.indeterminate));
  await all.click();
  assert.ok(await all.isChecked());
  assert.equal(await page.innerText("#items-selection-count"), "已选 4 项，共 4 项可选");
  assert.equal(await page.innerText("#review-selected"), "核对并发布（4）");
  assert.deepEqual(await page.locator(".item-check:checked").evaluateAll(nodes => nodes.map(n => n.ariaLabel)),
    ["选择 daily", "选择 unmarked", "选择 changed", "选择 review"]);
  assert.equal(await page.locator(".item-check:disabled").count(), 5);
  await page.getByLabel("选择 changed").uncheck();
  assert.ok(await all.evaluate(el => el.indeterminate));
  await page.click("#items-clear");
  assert.equal(await page.locator(".item-check:checked").count(), 0);
  assert.ok(await page.isHidden("#items-clear"));
  assert.ok(await page.isDisabled("#review-selected"));
  await all.check();
  await all.uncheck();
  assert.equal(await page.locator(".item-check:checked").count(), 0);
  assert.ok(history.every(r => r.method === "GET" && !r.route.startsWith("mcp-items/")));
});

test("select all is disabled with no eligible tools and hidden for empty results", async t => {
  const { page, entries } = await fixture(t, { created: true, hint: false });
  await page.click(".server-row .name");
  await page.getByText("本页暂无可选工具").waitFor();
  assert.ok(await page.isDisabled("#items-select-all"));
  assert.ok(await page.isDisabled("#review-selected"));
  entries.length = 0;
  await page.fill("#items-search", "none");
  await button(page, "#items-filters", "筛选").click();
  await page.getByText("没有匹配的工具。").waitFor();
  assert.ok(await page.isHidden("#items-selection"));
});

test("batch publication prefills one public draft per tool and submits the user's edits", async t => {
  const { page, history } = await fixture(t, { created: true, batch: true });
  await page.click(".server-row .name");
  await page.check("#items-select-all");
  assert.equal(await page.locator(".item-check:checked").count(), 2);
  await page.click("#review-selected");
  const fields = page.locator(".publish-description");
  assert.equal(await fields.nth(0).inputValue(), "日线 <img src=x onerror=alert(1)>");
  assert.equal(await fields.nth(1).inputValue(), "获取股票复权因子，单次最多返回 6000 条。");
  assert.equal(await page.locator("#review-items img").count(), 0);
  await fields.nth(0).fill("自定义日线说明");
  await page.selectOption("#publish-group", "market");
  await page.check("#confirm-read");
  await page.click("#publish-submit");
  await page.locator("#server-view .server-message").filter({ hasText: "已发布 2" }).waitFor();
  const rows = history.find(r => r.route.endsWith("/publications")).value.items;
  assert.deepEqual(rows.map(r => [r.name, r.public_description]), [
    ["daily", "自定义日线说明"], ["adj_factor", "获取股票复权因子，单次最多返回 6000 条。"],
  ]);
});

test("review separates documented return columns from a declared output and shows the published contract", async t => {
  const { page, item, tag, history } = await fixture(t, { created: true });
  item.status = "changed";
  item.blocked_reason = "UPDATE_REQUIRED";
  item.changed_paths = ["/output_schema", "/input_schema/properties/fields"];
  const note = "指定返回字段，不传则返回默认字段。\n默认字段: trade_date, name <img src=x>";
  item.candidate.input_schema = { type: "object", properties: {
    fields: { type: "array", description: note, items: { type: "string" } },
  } };
  item.published = { name: "market_daily", group_name: "market", tool_id: tid, tool_etag: tag,
    description: "旧说明", enabled: false, side_effects: false, input_schema: { type: "object" },
    output_schema: { type: "object", properties: { price: { type: "string", description: "收盘价" } } } };
  await page.click(".server-row .name");
  await button(page, "#server-entries", "核对更新").click();
  const latest = page.locator("#review-items details").filter({ hasText: "最新发现" });
  await latest.locator("summary").first().click();
  await latest.locator("[data-schema=output]").waitFor();
  assert.match(await latest.innerText(), /输入参数 1 个.*返回字段 未声明/);
  assert.equal(await latest.locator("[data-schema=output] .schema-note").textContent(), note);
  assert.equal(await latest.locator("img").count(), 0);
  const published = page.locator("#review-items details").filter({ hasText: "当前已发布" });
  await published.locator("summary").first().click();
  await published.locator("[data-schema=output] .fixed-field").waitFor();
  assert.match(await published.innerText(), /收盘价/);
  assert.ok(history.every(r => r.method === "GET"));
});

test("update keeps a published description until the latest discovered draft is explicitly chosen", async t => {
  const { page, item, tag } = await fixture(t, { created: true });
  item.status = "changed";
  item.blocked_reason = "UPDATE_REQUIRED";
  item.published = { name: "market_daily", group_name: "market", tool_id: tid, tool_etag: tag,
    description: "运营修改过的说明", enabled: false, side_effects: false };
  item.suggested_description = "每日行情，含开盘价和收盘价。";
  await page.click(".server-row .name");
  await button(page, "#server-entries", "核对更新").click();
  assert.equal(await page.inputValue(".publish-description"), item.published.description);
  await button(page, "#server-review", "使用最新发现的说明").click();
  assert.equal(await page.inputValue(".publish-description"), item.suggested_description);
});

test("a missing safe draft cannot fall back to a private description or submit an empty field", async t => {
  const { page, item, history } = await fixture(t, { created: true });
  item.candidate.description = custom.endpoint;
  item.suggested_description = null;
  await page.click(".server-row .name");
  await button(page, "#server-entries", "发布").click();
  assert.equal(await page.inputValue(".publish-description"), "");
  await page.selectOption("#publish-group", "market");
  await page.check("#confirm-read");
  await page.click("#publish-submit");
  assert.ok(await page.isVisible("#server-review"));
  assert.ok(history.every(r => r.method === "GET"));
});

test("a custom credential field rejects full URLs and configuration without exposing either", async t => {
  const { page, history } = await fixture(t);
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", custom.name);
  await page.fill("#connect-endpoint", custom.endpoint);
  await page.selectOption("#connect-auth", "query_token");
  for (const value of ["https://other.test/mcp/?token=private-test", custom.endpoint + "?token=private-test&token=x",
      '{"mcpServers":{"a":{"url":"private-test","url":"x"}}}', '{"mcpServers":{"a":{"url":"private-test',
      '{"mcpServers":{"a":{"url":"https://other.test/mcp/?token=private-test"}}}']) {
    await page.fill("#connect-secret", value);
    await page.click("#connect-submit");
    await page.locator("#server-connect .error").filter({ hasText: "请只填写访问凭据" }).waitFor();
    assert.equal(await page.inputValue("#connect-secret"), "");
    assert.ok(!(await page.locator("body").innerText()).includes("private-test"));
  }
  assert.ok(history.every(r => r.method === "GET"));
});

test("probe failure leaves a saved disabled server, permits replacing credentials, and displays job history", async t => {
  const { page, history, tag } = await fixture(t, { jobError: "AUTH_FAILED" });
  await fillCustom(page, "private-test");
  await page.locator("#server-view .error").filter({ hasText: "认证失败" }).waitFor();
  const problem = page.locator("#server-detail .problem-text");
  assert.match(await problem.innerText(), /更新凭据/);
  assert.doesNotMatch(await problem.innerText(), /停用|重新授权/);
  assert.doesNotMatch(await page.innerText("#server-view .server-message"), /停用|重新授权/);
  assert.equal(history.filter(r => r.route.endsWith("/enabled")).length, 0);
  await page.click("#jobs-tab");
  await page.locator("#server-entries").getByText("失败", { exact: true }).waitFor();
  await button(page, "#server-detail", "更新凭据").click();
  await page.click("#server-proceed");
  await page.fill("#connect-secret", "private-test-new");
  await page.click("#connect-submit");
  await page.locator("#server-view .error").filter({ hasText: "认证失败" }).waitFor();
  assert.doesNotMatch(await problem.innerText(), /停用|重新授权/);
  const put = history.find(r => r.method === "PUT");
  assert.equal(put.headers["x-impact-token"], "proof");
  assert.equal(put.headers["if-match"], tag);
  assert.equal(put.value.secret, "private-test-new");
  assert.equal(history.filter(r => r.route === "mcp-servers" && r.method === "POST").length, 1);
});

test("authentication recovery follows the current server switch, credential type and successful probe", async t => {
  for (const futu of [false, true]) {
    const { page, server } = await fixture(t, { created: true, futu });
    const action = futu ? "重新授权" : "更新凭据";
    Object.assign(server, { auth_blocked: true, health: "auth_failed", last_error_code: "AUTH_FAILED" });
    await page.click(".server-row .name");
    const problem = page.locator("#server-detail .problem-text");
    assert.match(await problem.innerText(), new RegExp("停用.*" + action));
    assert.equal(await button(page, "#server-detail", action).count(), 0);
    await button(page, "#server-detail", "停用").click();
    await page.click("#server-proceed");
    await button(page, "#server-detail", action).waitFor();
    assert.ok((await problem.innerText()).includes(action));
    assert.doesNotMatch(await problem.innerText(), futu ? /停用|更新凭据/ : /停用|重新授权/);

    // A successful probe does not clear the authentication block until a full discovery.
    Object.assign(server, { health: "healthy", last_error_code: null, verified: true });
    await button(page, "#server-detail", "刷新").click();
    await problem.filter({ hasText: /^连接测试通过。请启用/ }).waitFor();
    assert.doesNotMatch(await problem.innerText(), /停用|更新凭据|重新授权/);
  }
});

async function fakeLogin(page, answer, redirectUri = callback) {
  const requests = [];
  const admin = new URL("./", page.url());
  const files = {
    [new URL(redirectUri).pathname]: "oauth-callback.html",
    [admin.pathname + "oauth-callback.js"]: "oauth-callback.js",
    [admin.pathname + "admin.css"]: "admin.css",
  };
  await page.context().route("**/*", route => {
    const req = route.request(), url = new URL(req.url());
    requests.push([url.origin, url.pathname, req.headers().authorization]);
    if (url.origin === profiles.futu.oauth_origin && url.pathname === "/confirm") {
      if (url.searchParams.get("redirect_uri") !== redirectUri) return route.abort();
      return route.fulfill({ contentType: "text/html", body: '<a id="return" href="' + redirectUri + "?" +
        new URLSearchParams(answer) + '">返回网关</a>' });
    }
    const name = files[url.pathname];
    if (url.origin === admin.origin && name) {
      return route.fulfill({ path: join(__dirname, "../../../src/kora_mcp_server/api/static", name) });
    }
    return route.abort();
  });
  await page.click('[data-provider="futu"]');
  const opened = page.waitForEvent("popup");
  await page.click("#connect-submit");
  const popup = await opened;
  await popup.locator("#return").waitFor();
  assert.strictEqual(await popup.evaluate(() => window.opener === null), true);
  await popup.click("#return");
  return { popup, requests };
}

test("Futu browser OAuth sends only quote:read and passes a single same-origin callback to the private API", async t => {
  const { page, history } = await fixture(t);
  const { requests } = await fakeLogin(page, { state, code: "demo-code", iss: "https://mcp.futunn.com" });
  await page.locator("#server-view .item-check").waitFor();
  const start = history.find(r => r.route === "mcp-oauth/start");
  assert.deepEqual(start.value, { endpoint: profiles.futu.endpoint, redirect_uri: callback, scopes: ["quote:read"] });
  const saved = history.filter(r => r.route === "mcp-servers" && r.method === "POST");
  assert.equal(saved.length, 1);
  assert.deepEqual(saved[0].value.connection, { auth_type: "oauth2", endpoint: profiles.futu.endpoint,
    flow_id: flow.flow_id, code: "demo-code", state, iss: "https://mcp.futunn.com" });
  assert.ok(requests.every(r => !r[2]));
  assert.ok(!(await page.locator("body").innerText()).includes("demo-code"));
  assert.equal(await page.evaluate(() => sessionStorage.length + localStorage.length), 0);
});

for (const path of ["/admin/index.html", "/oauth/callback"]) {
  test("Futu HTTPS proxy preserves the mount prefix through " + path, async t => {
    const redirectUri = publicBase + path;
    const { page, history } = await fixture(t, { gatewayBase: publicBase, redirectUri });
    const profile = history.find(r => r.route === "mcp-profiles");
    assert.equal(profile.headers["x-mcp-admin-base"], publicBase + "/admin/");
    const { requests } = await fakeLogin(page, { state, code: "proxy-code" }, redirectUri);
    await page.locator("#server-view .item-check").waitFor();
    const start = history.find(r => r.route === "mcp-oauth/start");
    assert.equal(start.value.redirect_uri, redirectUri);
    const saved = history.filter(r => r.route === "mcp-servers" && r.method === "POST");
    assert.equal(saved.length, 1);
    assert.deepEqual(saved[0].value.connection, { auth_type: "oauth2", endpoint: profiles.futu.endpoint,
      flow_id: flow.flow_id, code: "proxy-code", state });
    assert.ok(requests.every(r => !r[2]));
    const returned = requests.filter(r => r[0] === new URL(publicBase).origin).map(r => r[1]);
    for (const file of [path, "/admin/oauth-callback.js", "/admin/admin.css"]) {
      assert.ok(returned.includes("/kora-mcp" + file), file);
    }
    assert.ok(!(await page.locator("body").innerText()).includes("proxy-code"));
  });
}

for (const redirectUri of ["https://other.example.test/kora-mcp/admin/index.html",
  "https://console.example.test/other/admin/index.html", "https://console.example.test/oauth/callback"]) {
  test("Futu HTTPS proxy rejects a callback outside the console mount: " + redirectUri, async t => {
    const { page, history } = await fixture(t, { gatewayBase: publicBase, redirectUri });
    await page.context().route("**/*", route => route.abort());
    await page.click('[data-provider="futu"]');
    await page.click("#connect-submit");
    await page.locator("#server-connect .error").filter({ hasText: /\S/ }).waitFor();
    assert.ok(history.every(r => r.method === "GET"));
    assert.ok(await page.isEnabled("#connect-submit"));
  });
}

test("a rejected Futu scope shows the gateway reason and request ID without another authorization attempt", async t => {
  const { page, history } = await fixture(t, { scopeDenied: true });
  await fakeLogin(page, { state, code: "demo-code" });
  const error = page.locator("#server-connect .error");
  await error.filter({ hasText: "网关已拒绝该令牌" }).waitFor();
  const message = await error.innerText();
  assert.ok(message.includes(uuid(9)) && !message.includes("上游拒绝访问") && !message.includes("demo-code"));
  assert.deepEqual(history.filter(r => r.method !== "GET").map(r => r.route), ["mcp-oauth/start", "mcp-servers"]);
  assert.ok(await page.isEnabled("#connect-submit"));
});

test("Futu rejects unsolicited callback state, clears the callback URL, and can cancel the wait", async t => {
  const { page, history } = await fixture(t);
  const { popup } = await fakeLogin(page, { state: "x".repeat(43), code: "wrong-code" });
  await popup.waitForURL(callback);
  assert.ok(!popup.url().includes("code"));
  await button(page, "#server-connect", "取消授权").click();
  await page.locator("#server-connect .error").filter({ hasText: "已取消授权，连接未保存" }).waitFor();
  assert.equal(history.some(r => r.route === "mcp-servers" && r.method === "POST"), false);
});

test("Futu denial does not create a server", async t => {
  const { page, history } = await fixture(t);
  await fakeLogin(page, { state, error: "access_denied" });
  await page.locator("#server-connect .error").filter({ hasText: "未获得授权" }).waitFor();
  assert.ok(history.every(r => r.method === "GET" || r.route === "mcp-oauth/start"));
});

test("blocked popup leaves the user in the connection form without starting a flow", async t => {
  const { page, history } = await fixture(t);
  await page.evaluate(() => { window.open = () => null; });
  await page.click('[data-provider="futu"]');
  await page.click("#connect-submit");
  await page.locator("#server-connect .error").filter({ hasText: "弹出窗口" }).waitFor();
  assert.ok(history.every(r => r.method === "GET"));
  assert.ok(await page.isEnabled("#connect-submit"));
});

test("server bookmark opens the private page after login and loses credentials on switching provider", async t => {
  const { page, history } = await fixture(t);
  assert.equal(new URL(page.url()).hash, "#servers");
  await page.reload();
  await page.fill("#token", "temp-admin");
  await page.click("#signin button");
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-secret", "private-test");
  await page.selectOption("#connect-provider", "futu");
  assert.equal(await page.inputValue("#connect-secret"), "");
  assert.ok(await page.isHidden("#credential-field"));
  await page.selectOption("#connect-provider", "custom");
  assert.equal(await page.inputValue("#connect-secret"), "");
  await page.fill("#connect-name", "测试服务");
  await page.fill("#connect-endpoint", "https://data.example.org/mcp");
  await page.fill("#connect-secret", "a".repeat(4097));
  await page.click("#connect-submit");
  await page.locator("#server-connect .error").filter({ hasText: "4096" }).waitFor();
  assert.equal(await page.inputValue("#connect-secret"), "");
  assert.ok(history.every(r => r.method === "GET"));
});

test("unrelated settings edits keep millisecond deadlines and the inactive discovery interval", async t => {
  const { page, history } = await fixture(t, { created: true, timeout: 1001, interval: 3600 });
  await page.click(".server-row .name");
  await button(page, "#server-detail", "设置").click();
  await page.fill("#connect-name", "数据中心");
  await page.click("#connect-submit");
  await page.locator("#server-view .server-message").filter({ hasText: "设置已保存" }).waitFor();
  assert.deepEqual(history.find(r => r.method === "PATCH").value, {
    name: "数据中心", timeout_ms: 1001, prefix: "", auto_discover: false, interval_seconds: 3600,
  });
});

test("failed refresh drops the previous selection and keeps the server reachable for a retry", async t => {
  const opts = { created: true };
  const { page, history } = await fixture(t, opts);
  await page.click(".server-row .name");
  await page.check(".item-check");
  opts.offline = true;
  await button(page, "#server-detail", "刷新").click();
  await page.locator("#server-view .error").filter({ hasText: "暂时离线" }).waitFor();
  assert.equal(await page.locator(".item-check").count(), 0);
  assert.ok(await page.isDisabled("#review-selected"));
  opts.offline = false;
  await button(page, "#server-detail", "刷新").click();
  await page.locator(".item-check").waitFor();
  assert.ok(!await page.isChecked(".item-check"));
  assert.ok(history.every(r => r.method === "GET"));
});

test("an unexpected authorization host is never opened", async t => {
  const { page, history } = await fixture(t, { flow: { ...flow,
    authorization_url: flow.authorization_url.replace("futunn.com", "futunn.com.invalid") } });
  const calls = [];
  await page.context().route("**/*", route => { calls.push(route.request().url()); return route.abort(); });
  await page.click('[data-provider="futu"]');
  await page.click("#connect-submit");
  await page.locator("#server-connect .error").filter({ hasText: "授权网址" }).waitFor();
  assert.deepEqual(calls, []);
  assert.ok(history.every(r => r.method === "GET" || r.route === "mcp-oauth/start"));
});

test("only Futu and custom choices are offered, with fixed Futu OAuth settings", async t => {
  const { page } = await fixture(t);
  assert.deepEqual(await page.locator(".provider").evaluateAll(nodes => nodes.map(n => n.dataset.provider)),
    ["futu", "custom"]);
  await page.click('[data-provider="futu"]');
  assert.deepEqual(await page.locator("#connect-provider option").evaluateAll(nodes => nodes.map(n => n.value)),
    ["futu", "custom"]);
  assert.equal(await page.inputValue("#connect-endpoint"), profiles.futu.endpoint);
  assert.ok(await page.locator("#connect-endpoint").evaluate(node => node.readOnly));
  assert.equal(await page.inputValue("#connect-auth"), "oauth2");
  assert.match(await page.innerText("#connect-note"), /quote:read/);
  assert.ok(await page.isHidden("#credential-field"));
});

test("no custom host selects credentials or a name on behalf of the operator", async t => {
  const { page, history } = await fixture(t);
  await page.click('[data-provider="custom"]');
  const methods = await page.locator("#connect-auth option").evaluateAll(nodes => nodes.map(n => n.value));
  assert.deepEqual(methods, ["bearer", "api_key", "query_token", "oauth2"]);
  for (const url of ["https://mcp.exa.ai/mcp", "https://mcp.tavily.com/mcp/", "https://api.tushare.pro/mcp/"]) {
    await page.fill("#connect-endpoint", url);
    assert.equal(await page.inputValue("#connect-name"), "");
    assert.equal(await page.inputValue("#connect-auth"), "bearer");
    assert.equal(await page.inputValue("#connect-endpoint"), url);
  }
  assert.ok(history.every(r => r.method === "GET"));
});

test("pasted service links containing credentials are blocked before insertion", async t => {
  const { page, history } = await fixture(t);
  await page.click('[data-provider="custom"]');
  for (const link of ["https://mcp.exa.ai/mcp?exaApiKey=private-test",
    "https://mcp.tavily.com/mcp/?tavilyApiKey=private-test", "https://feed.example.test/mcp?token=private-test",
    "https://name:private-test@feed.example.test/mcp"]) {
    await page.fill("#connect-secret", "old-key");
    assert.ok(await page.locator("#connect-endpoint").evaluate((input, link) => {
      const clipboardData = new DataTransfer();
      clipboardData.setData("text/plain", link);
      return !input.dispatchEvent(new ClipboardEvent("paste", { clipboardData, cancelable: true, bubbles: true }));
    }, link));
    assert.equal(await page.inputValue("#connect-endpoint"), "");
    assert.equal(await page.inputValue("#connect-secret"), "");
    assert.doesNotMatch(await page.innerText("#server-connect"), /private-test/);
  }
  assert.ok(history.every(r => r.method === "GET"));
});

test("query strings and fragments are never copied into a credential or sent to a server", async t => {
  const { page, history } = await fixture(t);
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", "日报");
  for (const address of [custom.endpoint + "?key=private-test", custom.endpoint + "#private-test",
    '{"mcpServers":{"feed":{"url":"https://feed.example.test/?token=private-test"}}}']) {
    await page.fill("#connect-endpoint", address);
    assert.equal(await page.inputValue("#connect-endpoint"), "");
    assert.equal(await page.inputValue("#connect-secret"), "");
    assert.match(await page.innerText("#server-connect .error"), /分别填写/);
  }
  assert.ok(history.every(r => r.method === "GET"));
});

test("changing the custom endpoint or authentication type always clears the secret", async t => {
  const { page } = await fixture(t);
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-endpoint", custom.endpoint);
  await page.fill("#connect-secret", "private-test");
  await page.fill("#connect-endpoint", "https://new.example.test/mcp");
  assert.equal(await page.inputValue("#connect-secret"), "");
  for (const auth of ["api_key", "query_token", "oauth2"]) {
    await page.fill("#connect-secret", "private-test");
    await page.selectOption("#connect-auth", auth);
    assert.equal(await page.inputValue("#connect-secret"), "");
  }
  assert.ok(await page.isVisible("#connect-scope"));
  assert.ok(await page.isHidden("#connect-secret"));
});

test("manual Bearer credentials work for an arbitrary custom service", async t => {
  const { page, history } = await fixture(t);
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", "我的检索服务");
  await page.fill("#connect-endpoint", custom.endpoint);
  await page.fill("#connect-secret", "private-test");
  await page.click("#connect-submit");
  await page.locator(".item-check").waitFor();
  const created = history.find(r => r.route === "mcp-servers" && r.method === "POST");
  assert.equal(created.value.name, "我的检索服务");
  assert.deepEqual(created.value.connection, { endpoint: custom.endpoint, auth_type: "bearer", secret: "private-test" });
  assert.equal(await page.inputValue("#connect-secret"), "");
});

const exampleHeaders = {
  "CF-Access-Client-Id": "private-test-id.access", "CF-Access-Client-Secret": "private-test-edge",
};

async function openWithHeaders(page) {
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", "WebSearch");
  await page.fill("#connect-endpoint", custom.endpoint);
  assert.ok(await page.isChecked("#mode-normal"));
  assert.ok(await page.isHidden("#connect-headers"));
  await page.check("#mode-headers");
}

async function fillHeader(page, key, value, index = 0) {
  await page.locator(".header-key").nth(index).fill(key);
  await page.locator(".header-value").nth(index).fill(value);
}

async function fillExample(page) {
  await page.fill("#connect-secret", "Bearer private-test-origin+/=");
  for (const [i, [key, value]] of Object.entries(exampleHeaders).entries()) {
    if (i) await page.click("#add-header");
    await fillHeader(page, key, value, i);
  }
}

test("extra header rows with Bearer auth send the Cloudflare example only in the connection body", async t => {
  const { page, history } = await fixture(t);
  await openWithHeaders(page);
  await page.fill("#connect-secret", "private-test");
  await page.click("#connect-submit");
  assert.ok(history.every(row => row.method === "GET"));
  await fillExample(page);
  assert.ok(await page.locator(".header-value").evaluateAll(nodes => nodes.length === 2 &&
    nodes.every(el => el.type === "password" && el.autocomplete === "off" && el.required)));
  await page.click("#connect-submit");
  await page.locator(".item-check").waitFor();
  const created = history.find(row => row.route === "mcp-servers" && row.method === "POST");
  assert.deepEqual(created.value.connection, { endpoint: custom.endpoint, auth_type: "bearer",
    secret: "private-test-origin+/=", extra_headers: exampleHeaders });
  assert.equal(await page.inputValue("#connect-secret"), "");
  assert.ok(await page.locator(".header-value").evaluateAll(nodes => nodes.every(el => !el.value)));
  assert.match(await page.innerText("#server-detail"), /CF-Access-Client-Id、CF-Access-Client-Secret/);
  assert.doesNotMatch(await page.innerText("#server-view"), /private-test/);
  assert.doesNotMatch(JSON.stringify(history.filter(row => row !== created)), /private-test/);
  assert.doesNotMatch(JSON.stringify(created.headers), /private-test/);
  await button(page, "#server-detail", "设置").click();
  assert.ok(await page.isHidden("#connect-mode"));
  assert.ok(await page.isHidden("#connect-headers"));
});

test("header credentials are cleared on endpoint change, method switch, key rename and cancel", async t => {
  const { page, history } = await fixture(t);
  await openWithHeaders(page);
  async function fill() {
    await page.fill("#connect-secret", "private-test");
    await fillHeader(page, "X-First", "private-test");
  }
  async function empty() {
    assert.equal(await page.inputValue("#connect-secret"), "");
    assert.equal(await page.inputValue(".header-value"), "");
  }
  await fill();
  await page.fill("#connect-endpoint", "https://other.example.test/mcp");
  await empty();
  await fill();
  await page.selectOption("#connect-auth", "api_key");
  await empty();
  await fill();
  await page.fill(".header-key", "X-Renamed");
  assert.equal(await page.inputValue(".header-value"), "");
  await fill();
  await button(page, "#server-connect", "取消").click();
  await page.waitForFunction(() => !document.querySelector(".header-value").value);
  await empty();
  await page.click('[data-provider="futu"]');
  assert.ok(await page.isHidden("#connect-mode"));
  assert.ok(await page.isHidden("#connect-headers"));
  assert.ok(history.every(row => row.method === "GET"));
});

test("removing rows and switching back to normal never sends stale header values", async t => {
  const { page, history } = await fixture(t);
  await openWithHeaders(page);
  await fillExample(page);
  await page.locator(".header-row button").first().click();
  assert.equal(await page.inputValue(".header-key"), "CF-Access-Client-Secret");
  await page.check("#mode-normal");
  assert.equal(await page.locator(".header-row").count(), 0);
  await page.click("#connect-submit");
  await page.locator(".item-check").waitFor();
  const created = history.find(row => row.route === "mcp-servers" && row.method === "POST");
  assert.equal(created.value.connection.secret, "private-test-origin+/=");
  assert.ok(!Object.hasOwn(created.value.connection, "extra_headers"));
});

test("header mode rejects duplicate, reserved and malformed keys before saving", async t => {
  const { page, history } = await fixture(t);
  await openWithHeaders(page);
  await page.fill("#connect-secret", "private-test");
  await fillHeader(page, "X-App", "private-test-first");
  await page.click("#add-header");
  for (const [key, text] of [["x-app", "重复"], ["Host", "保留"], ["Authorization", "保留"],
    ["MCP-Session-Id", "保留"], ["Content_Length", "保留"], ["invalid key", "格式"]]) {
    await fillHeader(page, key, "private-test-second", 1);
    await page.click("#connect-submit");
    await page.locator("#server-connect .error").filter({ hasText: text }).waitFor();
    assert.doesNotMatch(await page.innerText("#server-connect"), /private-test/);
  }
  assert.ok(history.every(row => row.method === "GET"));
  await fillHeader(page, "X-Tenant", "key private-test-second", 1);
  await page.click("#connect-submit");
  await page.locator(".item-check").waitFor();
  const created = history.find(row => row.route === "mcp-servers" && row.method === "POST");
  assert.deepEqual(created.value.connection.extra_headers, { "X-App": "private-test-first", "X-Tenant": "key private-test-second" });
});

test("header rotation offers the existing keys with blank values and keeps impact requests credential-free", async t => {
  const { page, history } = await fixture(t, { jobError: "AUTH_FAILED" });
  await openWithHeaders(page);
  await fillExample(page);
  await page.click("#connect-submit");
  await page.locator("#server-view .error").filter({ hasText: "认证失败" }).waitFor();
  await button(page, "#server-detail", "更新凭据").click();
  await page.click("#server-proceed");
  assert.ok(await page.isChecked("#mode-headers"));
  assert.deepEqual(await page.locator(".header-key").evaluateAll(nodes => nodes.map(n => n.value)), Object.keys(exampleHeaders));
  assert.ok(await page.locator(".header-value").evaluateAll(nodes => nodes.every(el => !el.value)));
  await page.check("#mode-normal");
  assert.match(await page.innerText("#headers-warning"), /移除/);
  await page.check("#mode-headers");
  await page.fill("#connect-secret", "private-test-origin-new");
  await page.locator(".header-value").first().fill("private-test-id-new");
  await page.locator(".header-value").last().fill("private-test-edge-new");
  await page.click("#connect-submit");
  await page.locator("#server-view .error").filter({ hasText: "认证失败" }).waitFor();
  const updated = history.find(row => row.method === "PUT");
  assert.deepEqual(updated.value, { endpoint: custom.endpoint, auth_type: "bearer", secret: "private-test-origin-new",
    extra_headers: { "CF-Access-Client-Id": "private-test-id-new", "CF-Access-Client-Secret": "private-test-edge-new" } });
  assert.doesNotMatch(JSON.stringify(history.filter(row => row.route.endsWith("/impact"))), /private-test/);
});

test("custom OAuth keeps an explicit scope and cannot use a foreign authorization origin", async t => {
  const { page, history } = await fixture(t);
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", "报表查询");
  await page.fill("#connect-endpoint", custom.endpoint);
  await page.selectOption("#connect-auth", "oauth2");
  await page.fill("#connect-scope", "reports:read");
  await page.click("#connect-submit");
  await page.locator("#server-connect .error").filter({ hasText: "授权网址" }).waitFor();
  const writes = history.filter(row => row.method !== "GET");
  assert.deepEqual(writes.map(row => row.route), ["mcp-oauth/start"]);
  assert.deepEqual(writes[0].value.scopes, ["reports:read"]);
  assert.equal(writes[0].value.endpoint, custom.endpoint);
});

test("custom HTTPS server connection, discovery, settings and stop/start require current conditions", async t => {
  const { page, history, tag } = await fixture(t);
  await page.click('[data-provider="custom"]');
  await page.fill("#connect-name", "内部行情");
  await page.selectOption("#connect-auth", "api_key");
  await page.fill("#connect-endpoint", "https://data.example.org/mcp");
  await page.fill("#connect-secret", "private-test");
  await page.click("#connect-submit");
  await page.locator(".item-check").waitFor();
  assert.deepEqual(history.find(r => r.route === "mcp-servers" && r.method === "POST").value.connection,
    { endpoint: "https://data.example.org/mcp", auth_type: "api_key", secret: "private-test" });
  await button(page, "#server-detail", "设置").click();
  await page.fill("#connect-name", "更新后的名称");
  await page.check("#connect-auto");
  await page.fill("#connect-interval", "1200");
  await page.click("#connect-submit");
  await page.locator("#server-title").filter({ hasText: "更新后的名称" }).waitFor();
  const update = history.find(r => r.method === "PATCH" && r.route === "mcp-servers/" + sid);
  assert.equal(update.headers["if-match"], tag);
  assert.equal(update.value.interval_seconds, 1200);
  assert.ok(!("connection" in update.value));
  await button(page, "#server-detail", "重新发现").click();
  await page.locator("#server-view .server-message").filter({ hasText: "已更新发现清单" }).waitFor();
  await button(page, "#server-detail", "停用").click();
  await page.click("#server-proceed");
  await button(page, "#server-detail", "启用").click();
  await page.click("#server-proceed");
  await page.locator("#server-view .server-message").filter({ hasText: "连接成功" }).waitFor();
  assert.deepEqual(history.filter(r => r.route.endsWith("/enabled")).map(r => r.value.enabled), [true, false, true]);
});

test("publication conflicts and write hints prevent unreviewed tool changes", async t => {
  for (const opts of [{ stale: true }, { hint: false }]) {
    const { page, history } = await fixture(t, { ...opts, created: true });
    await button(page, "#server-rows", "管理").click();
    await button(page, "#server-entries", opts.hint === false ? "查看" : "发布").click();
    if (opts.stale) await page.locator("#server-view .error").filter({ hasText: "变化" }).waitFor();
    else {
      await page.locator("#server-review .error").filter({ hasText: "写入" }).waitFor();
      assert.ok(await page.isHidden("#publish-submit"));
    }
    assert.ok(history.every(r => r.method === "GET"));
  }
});

test("a tool switch failure reports the already saved publication without retrying it", async t => {
  const { page, history } = await fixture(t, { created: true, switchError: true });
  await button(page, "#server-rows", "管理").click();
  await publish(page);
  const warning = await page.innerText("#server-view .server-message");
  assert.match(warning, /已发布.*market_daily/);
  assert.equal(history.filter(r => r.route.endsWith("/publications")).length, 1);
  assert.equal(history.filter(r => r.route === "tools/" + tid).length, 1);
});

test("server filtering, signed cursor and narrow layouts preserve controls", async t => {
  const { page } = await fixture(t, { created: true, paged: true });
  await page.setViewportSize({ width: 375, height: 812 });
  await button(page, "#server-pager", "下一页").click();
  await page.locator("#server-rows").getByText("第二页").waitFor();
  await page.fill("#server-search", "no-match");
  await button(page, "#server-filters", "筛选").click();
  await page.getByText("没有匹配的服务器").waitFor();
  await page.click("#server-reset");
  await page.locator("#server-rows .name").waitFor();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await button(page, "#server-rows", "管理").click();
  await page.locator("#server-view").waitFor();
  assert.ok(await page.locator("#server-view").evaluate(el => el.scrollWidth <= el.clientWidth));
  await button(page, "#server-entries", "发布").click();
  await page.locator("#server-review").waitFor();
  assert.ok(await page.locator("#server-review").evaluate(el => el.scrollWidth <= el.clientWidth));
});

test("Futu read-only quotes are a separate server-side filter and totals follow page size", async t => {
  const { page, history } = await fixture(t, { created: true, futu: true });
  await button(page, "#server-rows", "管理").click();
  const pager = page.locator("#items-pager");
  await pager.getByText("第 1 页，共 17 页 · 170 条").waitFor();
  await page.check("#items-select-all");
  await button(page, "#items-pager", "下一页").click();
  await pager.getByText("第 2 页，共 17 页 · 170 条").waitFor();
  assert.ok(!await page.isChecked("#items-select-all"));
  assert.ok(await page.isDisabled("#review-selected"));
  await page.selectOption("#items-category", "futu_quotes");
  await pager.getByText("第 1 页，共 14 页 · 132 条").waitFor();
  await page.locator("#server-entries").getByText("quote_history_kline", { exact: true }).waitFor();
  await page.selectOption("#items-limit", "50");
  await pager.getByText("第 1 页，共 3 页 · 132 条").waitFor();
  await page.check("#items-select-all");
  assert.equal(await page.locator(".item-check:checked").count(), 50);
  await button(page, "#items-pager", "下一页").click();
  await pager.getByText("第 2 页，共 3 页 · 132 条").waitFor();
  const queries = history.filter(r => r.route === "mcp-items").map(r => new URL(r.url).searchParams);
  assert.ok(queries.every(p => p.get("include_total") === "true"));
  assert.ok(!queries[2].has("cursor"));
  assert.equal(queries.at(-1).get("cursor"), "p2");
  assert.equal(queries.at(-1).get("category"), "futu_quotes");
  assert.equal(queries.at(-1).get("limit"), "50");
  await page.setViewportSize({ width: 375, height: 812 });
  assert.ok(await page.locator("#server-view").evaluate(el => el.scrollWidth <= el.clientWidth));
  await page.selectOption("#items-category", "");
  await pager.getByText("第 1 页，共 4 页 · 170 条").waitFor();
  await page.check("#items-select-all");
  await page.selectOption("#items-category", "futu_market");
  await pager.getByText("第 1 页，共 1 页 · 4 条").waitFor();
  assert.equal(await page.locator(".item-check:checked").count(), 0);
  await page.check("#items-select-all");
  assert.equal(await page.locator(".item-check:checked").count(), 4);
  assert.ok(await page.locator("#server-view").evaluate(el => el.scrollWidth <= el.clientWidth));
  await page.locator("#server-entries").getByText("quote_stock_quote", { exact: true }).waitFor();
  await page.locator("#server-entries").getByText("实时报价", { exact: true }).waitFor();
  await page.click("#jobs-tab");
  await page.locator('#jobs-tab[aria-pressed="true"]').waitFor();
  assert.equal(await page.isVisible("#futu-note"), false);
  assert.equal(await page.isVisible("#items-selection"), false);
  assert.equal(await page.isVisible("#items-category"), false);
  assert.equal(history.filter(r => r.method !== "GET").length, 0);
});
