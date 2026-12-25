const assert = require("node:assert/strict");
const { test } = require("node:test");
const { api, consolePage, toolPath } = require("./helpers.cjs");

const search = { type: "object", required: ["query", "objective"], properties: {
  query: { type: "string", description: "输入要搜索的关键词。" },
  objective: { type: "string", description: "说明你希望从搜索结果中获取哪些信息。" },
  numResults: { type: "number", minimum: 1, maximum: 100, default: 5, description: "返回的结果数量。" },
} };
const response = (text, isError = false) => ({ json: {
  request_id: "a718a208-cdda-4eb7-93f0-20c2483fb18c", elapsed_ms: 354,
  result: { isError, content: [{ type: "text", text }] },
} });
async function fixture(t, opts = {}) {
  const calls = [];
  const name = "article_search", path = toolPath(name);
  const config = { kind: "mcp", enabled: true, side_effects: false, group_name: "search", source_key: "search_server",
    timeout_ms: 30000, target: { remote_name: name }, description: "检索网页，返回相关页面的标题、链接和内容摘要。",
    input_schema: search, ...opts.config };
  const record = { name, server_id: "server", remote_name: name, source_etag: '"source"', ...opts.record };
  const page = await consolePage(t, (req, url) => {
    if (url === api) return { json: { items: [{ ...record, ...config }], next_cursor: null } };
    if (url === path && req.method() === "GET") return { headers: { ETag: '"tool"' }, json: { ...record, config } };
    if (url === "/admin/v1/groups/" + config.group_name && req.method() === "GET") {
      return opts.group ?? { json: { group_name: config.group_name, config: { enabled: true } } };
    }
    if (url === path + "/test" && req.method() === "POST") {
      calls.push(req);
      return opts.answer ?? response('{"text":"Python 官方文档\\nhttps://docs.python.org/"}');
    }
  });
  return { page, calls };
}
const arg = (page, name) => page.locator("#test-fields").getByLabel(name, { exact: true });

test("list opens a split editor and runs a reviewed definition exactly once", async t => {
  const { page, calls } = await fixture(t);
  await page.click(".test-action");
  await page.locator("#tool-test").waitFor();
  const left = await page.locator("#edit-body").boundingBox();
  const right = await page.locator("#tool-test").boundingBox();
  assert.ok(left.width > 300 && right.width > 300 && left.x + left.width <= right.x + 1);
  assert.equal(await page.locator("#test-fields tbody tr").count(), 3);
  assert.match(await page.innerText("#test-fields"), /搜索的关键词/);
  assert.equal(await arg(page, "numResults").getAttribute("placeholder"), "默认 5");
  await page.click("#test-run");
  assert.match(await page.innerText("#test-error"), /query.*必填/);
  assert.equal(calls.length, 0);
  await arg(page, "query").fill("Python");
  await arg(page, "objective").fill("查找官方教程");
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].headers().authorization, "Bearer temp-admin");
  assert.equal(calls[0].headers()["if-match"], '"tool"');
  assert.equal(calls[0].headers()["if-source-match"], '"source"');
  assert.deepEqual(calls[0].postDataJSON(), { arguments: { query: "Python", objective: "查找官方教程" } });
  assert.match(await page.innerText("#test-output"), /Python 官方文档\nhttps:/);
  assert.match(await page.innerText("#test-request"), /a718a208/);
  assert.match(await page.innerText("#test-elapsed"), /354 ms/);
  await page.click("#test-raw");
  assert.match(await page.innerText("#test-output"), /"text"/);
  await page.click("#test-reset");
  assert.equal(await arg(page, "query").inputValue(), "");
  assert.equal(await page.textContent("#test-output"), "");
});

test("detail preserves unsaved changes, switches to JSON and clears the panel on close", async t => {
  const { page, calls } = await fixture(t);
  await page.click("tbody .name");
  assert.ok(await page.isHidden("#tool-test"));
  const group = page.locator('#edit-body [aria-label="所属分组"]');
  await group.fill("unsaved");
  await page.click("#test-toggle");
  await page.click("#test-json-mode");
  await page.fill("#test-json", '{"query":"demo","objective":"see docs","numResults":1}');
  await page.click("#test-table-mode");
  assert.equal(await arg(page, "query").inputValue(), "demo");
  await page.click("#test-hide");
  assert.equal(await group.inputValue(), "unsaved");
  await page.click("#test-toggle");
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  assert.deepEqual(calls[0].postDataJSON(), { arguments: { query: "demo", objective: "see docs", numResults: 1 } });
  await page.click("#editor [data-close]");
  await page.click(".test-action");
  await page.locator("#tool-test").waitFor();
  assert.equal(await arg(page, "query").inputValue(), "");
  assert.equal(await page.textContent("#test-output"), "");
  assert.equal(calls.length, 1);
});

test("test table submits exact numbers, enums, booleans, nested JSON and arbitrary keys", async t => {
  const props = { code: { type: "string", enum: ["daily", "weekly"] }, count: { type: "integer" },
    amount: { type: "number" }, flag: { type: "boolean" }, items: { type: "array" }, filter: { type: "object" },
    ["__proto__"]: { type: "string" } };
  const { page, calls } = await fixture(t, { config: { input_schema: { type: "object", properties: props } },
    answer: response('{"value":0.123456789012345678901}') });
  await page.click(".test-action");
  await page.locator("#tool-test").waitFor();
  await arg(page, "code").selectOption({ label: "weekly" });
  await arg(page, "count").fill("1.2");
  await page.click("#test-run");
  assert.match(await page.innerText("#test-error"), /整数/);
  await arg(page, "count").fill("9007199254740993");
  await arg(page, "amount").fill("0.123456789012345678901");
  await arg(page, "flag").selectOption("false");
  await arg(page, "items").fill('[1,2]');
  await arg(page, "filter").fill('{"a":1,"a":2}');
  await page.click("#test-run");
  assert.match(await page.innerText("#test-error"), /JSON/);
  assert.equal(calls.length, 0);
  await arg(page, "filter").fill('{"a":true}');
  await arg(page, "__proto__").fill("hello");
  await page.click("#test-json-mode");
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  assert.equal(calls[0].postData(), '{"arguments":{"code":"weekly","count":9007199254740993,"amount":0.123456789012345678901,"flag":false,"items":[1,2],"filter":{"a":true},"__proto__":"hello"}}');
  assert.match(await page.innerText("#test-output"), /0\.123456789012345678901/);
});

test("empty schemas, tool failures and stale definitions remain readable on mobile", async t => {
  const opts = { config: { input_schema: { type: "object", properties: {} } },
    answer: response('{"code":"INVALID_ARGUMENT","message":"<img src=x>"}', true) };
  opts.answer.json.diagnostic = { stage_label: "上游工具调用", message: "参数无效", summary: "<img src=x>",
    cause: "INVALID_ARGUMENT", upstream_http: 200, rpc_code: -32602, timeout_ms: 30000 };
  const { page, calls } = await fixture(t, opts);
  await page.setViewportSize({ width: 390, height: 740 });
  await page.click(".test-action");
  await page.locator("#tool-test").waitFor();
  assert.ok(await page.isHidden("#edit-body"));
  await page.click("#test-run");
  await page.locator("#test-state.test-failed").waitFor();
  assert.deepEqual(calls[0].postDataJSON(), { arguments: {} });
  assert.match(await page.innerText("#test-output"), /INVALID_ARGUMENT.*<img/);
  assert.equal(await page.locator("#test-output img").count(), 0);
  assert.match(await page.innerText("#test-diagnostic"), /上游工具调用.*参数无效/);
  assert.match(await page.innerText("#test-diagnostic"), /JSON-RPC -32602/);
  assert.equal(await page.locator("#test-diagnostic img").count(), 0);
  opts.answer = { status: 412, json: { message: "工具或来源已变更", request_id: "stale" } };
  await page.click("#test-run");
  assert.ok(await page.isHidden("#test-diagnostic"));
  await page.locator("#test-output").filter({ hasText: "已变更" }).waitFor();
  assert.equal(calls.length, 2);
  await page.click("#test-hide");
  assert.ok(await page.isVisible("#edit-body"));
});

test("disabled, write and blocked managed tools show their reason and cannot be run", async t => {
  for (const [opts, reason] of [[{ config: { enabled: false } }, /停用/],
    [{ config: { side_effects: true } }, /只读/], [{ record: { blocked_reason: "SERVER_DISABLED" } }, /来源/]]) {
    const { page, calls } = await fixture(t, opts);
    await page.click(".test-action");
    await page.locator("#tool-test").waitFor();
    assert.ok(await page.isDisabled("#test-run"));
    assert.match(await page.innerText("#test-note"), reason);
    assert.equal(calls.length, 0);
  }
});

test("list and detail check the saved group on each opening without changing the tool or draft", async t => {
  const opts = { group: { json: { group_name: "search", config: { enabled: false } } } };
  const { page, calls } = await fixture(t, opts);
  await page.click(".test-action");
  const note = page.locator("#test-note");
  await note.filter({ hasText: /search.*已停用/ }).waitFor();
  assert.ok(await page.isDisabled("#test-run"));
  assert.ok(await page.getByLabel("启用工具", { exact: true }).isChecked());
  await page.click("#test-reset");
  assert.ok(await page.isDisabled("#test-run"));
  await page.click("#editor [data-close]");

  await page.click("tbody .name");
  await page.locator('#edit-body [aria-label="所属分组"]').fill("unsaved");
  await page.click("#test-toggle");
  await note.filter({ hasText: /search.*已停用/ }).waitFor();
  assert.ok(await page.isDisabled("#test-run"));
  await arg(page, "query").fill("demo");
  await arg(page, "objective").fill("docs");
  assert.equal(calls.length, 0);
  await page.click("#test-hide");
  opts.group.json.config.enabled = true;
  await page.click("#test-toggle");
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].postDataJSON(), { arguments: { query: "demo", objective: "docs" } });
});

test("an unconfirmed group keeps testing disabled and closing cancels a pending check", async t => {
  const opts = { group: { status: 503, json: { message: "不可用" } } };
  const { page, calls } = await fixture(t, opts);
  await page.click(".test-action");
  const note = page.locator("#test-note");
  await note.filter({ hasText: /无法确认.*search/ }).waitFor();
  assert.ok(await page.isDisabled("#test-run"));
  await page.click("#test-hide");
  opts.group = { json: { group_name: "other", config: { enabled: true } } };
  await page.click("#test-toggle");
  await note.filter({ hasText: /无法确认.*search/ }).waitFor();
  assert.ok(await page.isDisabled("#test-run"));
  await page.click("#test-hide");

  let release;
  const held = new Promise(resolve => { release = resolve; });
  t.after(release);
  await page.route("**/groups/search", async route => {
    await held;
    await route.fulfill({ json: { group_name: "search", config: { enabled: true } } }).catch(() => {});
  }, { times: 1 });
  const check = page.waitForRequest("**/groups/search");
  await page.click("#test-toggle");
  await check;
  assert.ok(await page.isDisabled("#test-run"));
  await page.click("#test-hide");
  opts.group = { json: { group_name: "search", config: { enabled: false } } };
  await page.click("#test-toggle");
  await note.filter({ hasText: /search.*已停用/ }).waitFor();
  release();
  await page.waitForLoadState("networkidle");
  assert.ok(await page.isDisabled("#test-run"));
  assert.equal(calls.length, 0);
});

test("a group disabled after the panel opened still blocks the submitted request", async t => {
  const opts = { config: { input_schema: { type: "object" } } };
  const { page, calls } = await fixture(t, opts);
  await page.click(".test-action");
  await page.locator("#test-run:enabled").waitFor();
  opts.group = { json: { group_name: "search", config: { enabled: false } } };
  opts.answer = { status: 409, json: { code: "TOOL_UNAVAILABLE", message: "检查分组状态", request_id: "late" } };
  await page.click("#test-run");
  await page.locator("#test-output").filter({ hasText: /检查分组状态.*late/ }).waitFor();
  await page.locator("#test-note").filter({ hasText: /search.*已停用/ }).waitFor();
  assert.ok(await page.isDisabled("#test-run"));
  assert.equal(calls.length, 1);
});

test("cancel stops waiting, prevents duplicate runs and ignores late responses", async t => {
  const { page, calls } = await fixture(t, { config: { input_schema: { type: "object" } } });
  let unblock;
  const waiting = new Promise(resolve => { unblock = resolve; });
  t.after(unblock);
  let started = 0;
  await page.route("**/tools/*/test", async route => {
    started++;
    await waiting;
    await route.fulfill(response('{"text":"late"}')).catch(() => {});
  }, { times: 1 });
  await page.click(".test-action");
  await page.locator("#test-run:enabled").waitFor();
  const first = page.waitForRequest("**/tools/*/test");
  await page.locator("#test-run").evaluate(b => { b.click(); b.click(); });
  await first;
  assert.ok(await page.isVisible("#test-stop"));
  assert.ok(await page.isDisabled("#test-reset"));
  await page.click("#test-stop");
  assert.match(await page.innerText("#test-empty"), /可能仍在执行/);
  assert.equal(started, 1);
  assert.equal(calls.length, 0);
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  unblock();
  await page.waitForLoadState("networkidle");
  assert.equal(calls.length, 1);
  assert.match(await page.innerText("#test-output"), /Python/);
});

test("JSON supports additional fields and a successful business response keeps its full payload", async t => {
  const { page, calls } = await fixture(t, {
    answer: response('{"code":"OK","message":"done","data":[1,2,3]}'),
  });
  await page.setViewportSize({ width: 390, height: 750 });
  await page.click(".test-action");
  await page.locator("#tool-test").waitFor();
  assert.ok(await page.locator("#tool-test").evaluate(node => node.scrollWidth <= node.clientWidth));
  await page.click("#test-json-mode");
  await page.fill("#test-json", '{"query":"demo","query":"dupe"}');
  await page.click("#test-run");
  assert.match(await page.innerText("#test-error"), /重复/);
  await page.fill("#test-json", '{"query":"demo"}');
  await page.click("#test-run");
  assert.match(await page.innerText("#test-error"), /objective/);
  assert.equal(calls.length, 0);
  const raw = '{"query":"demo","objective":"docs","extra":null}';
  await page.fill("#test-json", raw);
  await page.click("#test-table-mode");
  assert.ok(await page.isVisible("#test-json"));
  assert.equal(await page.inputValue("#test-json"), raw);
  await page.click("#test-run");
  await page.locator("#test-state.test-ok").waitFor();
  assert.deepEqual(calls[0].postDataJSON(), { arguments: JSON.parse(raw) });
  assert.match(await page.innerText("#test-output"), /"data"/);
});
