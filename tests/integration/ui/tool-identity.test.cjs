const { test } = require("node:test");
const assert = require("node:assert/strict");
const { api, consolePage } = require("./helpers.cjs");

async function managedEditor(t, name, schemas, settings = {}) {
  const id = "a683180d-1961-45cb-80a8-520d0c1ca621";
  const server_id = "54d9bccb-7160-4485-9af4-e9a097fe0484";
  const config = { kind: "mcp", group_name: "market", description: "查询", enabled: true, timeout_ms: 3000,
    side_effects: false, target: { remote_name: name }, source_key: "managed", ...schemas };
  const writes = [];
  const page = await consolePage(t, (req, path) => {
    if (path === api) return { json: { items: [{ id, name, server_id, remote_name: name, ...config,
      etag: '"tool"', source_etag: '"source"' }], next_cursor: null } };
    if (path === api + "/" + id) {
      if (req.method() === "PUT") writes.push(req.postDataJSON());
      return { headers: { ETag: '"tool"' }, json: { id, name, server_id, source_etag: '"source"', config, ...settings } };
    }
  });
  await page.click("tbody .name");
  await page.locator("#editor").waitFor();
  return { page, writes, config };
}

test("managed tool can use a longer individual timeout and keep it through the JSON view", async t => {
  const { page, config, writes } = await managedEditor(t, "slow_search", {
    timeout_ms: 30000, input_schema: { type: "object" },
  }, { server_timeout_ms: 30000, inherit_timeout: true });
  const follow = page.getByLabel("跟随服务器超时", { exact: true });
  const input = page.getByLabel("超时时间", { exact: true });
  assert.equal(await follow.isChecked(), true);
  assert.equal(await input.isEditable(), false);
  assert.equal(await input.inputValue(), "30000");
  await follow.uncheck();
  await input.fill("60000");
  await follow.check();
  assert.equal(await input.inputValue(), "30000");
  await follow.uncheck();
  assert.equal(await input.inputValue(), "60000");
  await page.click("#mode-json");
  assert.equal(JSON.parse(await page.inputValue("#config")).inherit_timeout, false);
  await page.click("#mode-form");
  assert.equal(await follow.isChecked(), false);
  assert.equal(await input.inputValue(), "60000");
  await page.click("#editor button[type=submit]");
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.deepEqual(writes, [{ ...config, inherit_timeout: false, timeout_ms: 60000 }]);
});

test("a custom deadline can be reset to follow the server", async t => {
  const { page, config, writes } = await managedEditor(t, "lookup", {
    timeout_ms: 60000, input_schema: { type: "object" },
  }, { server_timeout_ms: 30000, inherit_timeout: false });
  const follow = page.getByLabel("跟随服务器超时", { exact: true });
  assert.equal(await follow.isChecked(), false);
  await follow.check();
  await page.click("#editor button[type=submit]");
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.deepEqual(writes, [{ ...config, inherit_timeout: true, timeout_ms: 30000 }]);
});

test("managed no-argument tool distinguishes an empty input from an undeclared result", async t => {
  const { page, config, writes } = await managedEditor(t, "account_authorized_trd_accs", {
    input_schema: { type: "object", properties: {} },
  });
  assert.match(await page.innerText('#editor [data-schema=input]'), /可传空对象 \{\}/);
  assert.match(await page.innerText('#editor [data-schema=output]'), /未提供返回字段定义.*仍可返回数据/);
  assert.equal(await page.locator("#editor .add-row, #editor .schema-rows").count(), 0);
  for (const name of ["远程工具名", "工具来源", "工具描述"]) {
    assert.equal(await page.getByLabel(name, { exact: true }).isEditable(), false);
  }
  await page.getByLabel("超时时间", { exact: true }).fill("5400");
  await page.click("#mode-json");
  assert.equal(await page.isEditable("#config"), false);
  assert.deepEqual(JSON.parse(await page.inputValue("#config")), { ...config, timeout_ms: 5400 });
  await page.click("#mode-form");
  await page.click("#editor button[type=submit]");
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.deepEqual(writes, [{ ...config, timeout_ms: 5400 }]);
  await page.click("#add");
  await page.click("#mode-json");
  assert.equal(await page.isEditable("#config"), true);
});

test("managed compound inputs and declared open objects are not labelled as omitted schemas", async t => {
  const { page } = await managedEditor(t, "query", {
    input_schema: { type: "object", anyOf: [{ required: ["code"] }, { required: ["id"] }] },
    output_schema: { type: "object", description: "响应由查询决定" },
  });
  const input = await page.innerText('#editor [data-schema=input]');
  const output = await page.innerText('#editor [data-schema=output]');
  assert.match(input, /复合声明/);
  assert.doesNotMatch(input, /可传空对象/);
  assert.match(output, /响应由查询决定/);
  assert.match(output, /未列出具体返回字段/);
  assert.doesNotMatch(output, /未声明/);
});

test("managed schema display keeps descriptions, required fields, objects and optional outputs", async t => {
  const { page, writes } = await managedEditor(t, "account_cash_logs", {
    input_schema: { type: "object", required: ["acc_id"], properties: {
      acc_id: { type: "string", description: "账户标识" },
      limit: { type: "integer", default: 10, description: "每页条数" },
    } },
    output_schema: { type: "object", required: ["rows"], properties: {
      rows: { type: "array", description: "流水", items: { type: "object",
        properties: { amount: { type: "string", description: "金额" } } } },
    } },
  });
  const input = page.locator('#editor [data-schema=input]');
  const output = page.locator('#editor [data-schema=output]');
  assert.match(await input.innerText(), /acc_id\s+字符串\s+必填\s+账户标识/);
  assert.match(await input.innerText(), /limit\s+整数\s+选填\s+每页条数\s+默认 10/);
  assert.match(await output.innerText(), /rows\s+数组\s+必返\s+流水/);
  await output.locator("summary").click();
  assert.match(await output.innerText(), /amount.*金额/);
  assert.equal(await output.locator("button").count(), 0);
  assert.equal(writes.length, 0);
});

test("Gateway operator authenticates, searches and writes by stable UUID", async t => {
  const id = "a683180d-1961-45cb-80a8-520d0c1ca621";
  const name = "calc";
  const config = {
    kind: "local", group_name: "basic", description: "计算", enabled: true, timeout_ms: 3000,
    side_effects: false, target: { handler: "math.calculate" }, source_key: null, input_schema: { type: "object" },
  };
  const requests = [];
  const searches = [];
  const page = await consolePage(t, (req, path, query) => {
    requests.push(req);
    if (path === api) {
      searches.push(query.get("q"));
      return { json: { items: [{ id, name, ...config, etag: '"tool"' }], next_cursor: null } };
    }
    if (path === api + "/" + id) {
      if (req.method() === "PATCH") config.enabled = req.postDataJSON().enabled;
      if (req.method() === "PUT") Object.assign(config, req.postDataJSON());
      return { headers: { ETag: '"tool"' }, json: { id, name, config } };
    }
  });
  await page.locator("tbody").getByText(id).waitFor();
  assert.equal(await page.isVisible("#login"), false);
  assert.equal(await page.isVisible("#logout"), true);
  await page.fill("#search", "计算");
  await page.click("#filters button[type=submit]");
  await page.click("tbody .name");
  const field = page.locator('#visual-fields [aria-label="工具描述"]');
  await field.waitFor();
  assert.equal(await page.locator('#visual-fields [aria-label="有副作用"]').isDisabled(), true);
  await field.fill("精确计算");
  await page.click("#editor button[type=submit]");
  await page.locator("tbody").getByText("精确计算").waitFor();
  await page.getByRole("button", { name: "停用", exact: true }).click();
  await page.locator("tbody").getByText("已停用").waitFor();
  assert.deepEqual(searches, [null, "计算", "计算", "计算"]);
  assert.ok(requests.every(req => req.headers().authorization === "Bearer temp-admin"));
  const writes = requests.filter(req => req.method() !== "GET");
  assert.deepEqual(writes.map(req => req.method()), ["PUT", "PATCH"]);
  assert.ok(writes.every(req => req.headers()["if-match"] === '"tool"'));
  assert.deepEqual(writes[1].postDataJSON(), { enabled: false });
});

test("Tool creation posts name and exact config once with the reviewed source", async t => {
  const writes = [];
  const page = await consolePage(t, (req, path) => {
    if (path === api && req.method() === "GET") return { json: { items: [], next_cursor: null } };
    if (path === "/admin/v1/sources/orders_api") {
      return { headers: { ETag: '"source"' }, json: {
        source_key: "orders_api", config: { kind: "http", endpoint_ref: "env:ORDERS_URL" },
      } };
    }
    if (path === api && req.method() === "POST") {
      writes.push(req);
      return { status: 201, json: { ...req.postDataJSON(), id: "2f4e7139-a275-4449-9cd9-288c83d3a2f3" } };
    }
  });
  page.on("dialog", dialog => dialog.accept());
  await page.click("#add");
  await page.click("#mode-json");
  const draft = await page.inputValue("#config");
  const exact = draft.replace('"input_schema": {', '"input_schema": {"minimum":0.1234567890123456789,');
  assert.notEqual(draft, exact);
  await page.fill("#config", exact);
  await page.click("#editor button[type=submit]");
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.equal(writes.length, 1);
  const request = writes[0];
  assert.equal(request.headers()["if-source-match"], '"source"');
  assert.equal(request.headers()["if-none-match"], undefined);
  assert.equal(request.headers().authorization, "Bearer temp-admin");
  assert.equal(request.postDataJSON().name, "query_order");
  assert.deepEqual(Object.keys(request.postDataJSON()).sort(), ["config", "name"]);
  assert.ok(request.postData().includes("0.1234567890123456789"));
});

test("Gateway lists the published effect even when disabled and never infers read from a missing flag", async t => {
  const items = [
    { name: "lookup", enabled: true, side_effects: false },
    { name: "submit", enabled: false, side_effects: true },
    { name: "legacy", enabled: true },
    { name: "invalid", enabled: false, side_effects: 0 },
  ].map((row, index) => ({
    ...row, id: "a683180d-1961-45cb-80a8-520d0c1ca62" + index, kind: "http", group_name: "orders",
  }));
  const page = await consolePage(t, (req, path) => {
    if (path === api) return { json: { items, next_cursor: null } };
  });
  await page.locator("tbody .name").first().waitFor();
  const modes = page.locator('tbody [data-heading="读写属性"]');
  assert.deepEqual(await modes.allTextContents(), ["只读", "写入", "未知", "未知"]);
  assert.deepEqual(await page.locator('tbody [data-heading="工具开关"]').allTextContents(),
    ["已启用", "已停用", "已启用", "已停用"]);
  await page.setViewportSize({ width: 390, height: 844 });
  assert.equal(await modes.nth(1).isVisible(), true);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
});

test("the editor rejects an invalid ID and a mismatched detail without looking up the name", async t => {
  const id = "a683180d-1961-45cb-80a8-520d0c1ca621";
  const calls = [];
  const page = await consolePage(t, (request, path) => {
    if (path.startsWith(api)) calls.push(path);
    if (path === api) return { json: { items: [
      { name: "missing_id", id: "", enabled: true, kind: "local" },
      { name: "changed_name", id, enabled: true, kind: "local" },
    ], next_cursor: null } };
    if (path === api + "/" + id) return { headers: { ETag: '"current"' }, json: { name: "different_name", id, config: {} } };
  });
  await page.getByRole("button", { name: "missing_id", exact: true }).click();
  await page.getByText(/缺少有效的工具 ID/).waitFor();
  await page.getByRole("button", { name: "changed_name", exact: true }).click();
  await page.getByText(/工具 ID 或名称与列表不一致/).waitFor();
  assert.equal(await page.locator("#editor").isVisible(), false);
  assert.deepEqual(calls, [api, api + "/" + id]);
});

test("filter by tool status, confirm exact deletion, then return from the empty last page", async t => {
  const id = "fcb97f38-f6fb-4f06-8259-4c77cfa14952";
  const row = { id, name: "quote_market_snapshot", enabled: false, group_name: "market", server_id: "server",
    remote_name: "quote_market_snapshot", kind: "mcp", description: "快照", etag: '"tool"', source_etag: '"server"' };
  const deleted = [], queries = [];
  const page = await consolePage(t, (req, path, params) => {
    if (path === "/admin/v1/groups") return { json: { items: [
      { group_name: "market", config: { enabled: true } },
    ], next_cursor: null } };
    if (path === api && req.method() === "GET") {
      queries.push(Object.fromEntries(params));
      const last = params.has("cursor"), first = { ...row, id: undefined, name: "quote_history_kline" };
      return { json: { items: last ? (deleted.length ? [] : [row]) : [first],
        next_cursor: !last && !deleted.length ? "page-two" : null, total: deleted.length ? 20 : 21 } };
    }
    if (path === api + "/" + id && req.method() === "DELETE") {
      deleted.push(req);
      return { status: 204 };
    }
  });
  await page.selectOption("#group", "market");
  await page.locator("#console:not([aria-busy])").waitFor();
  await page.selectOption("#tool-status", "false");
  await page.locator("#console:not([aria-busy])").waitFor();
  assert.equal(queries.at(-1).enabled, "false");
  await page.click("#next");
  await page.locator("#page").getByText("第 2 页，共 2 页").waitFor();
  await page.click("tbody .remove-tool");
  assert.equal(await page.innerText("#delete-name"), row.name);
  assert.match(await page.innerText("#delete-scope"), /服务器和授权保留/);
  await page.click("#delete-tool [data-close]");
  assert.equal(deleted.length, 0);
  await page.click("tbody .remove-tool");
  await page.click("#delete-tool button[type=submit]");
  await page.locator("#page").getByText("第 1 页，共 1 页").waitFor();
  assert.equal(deleted.length, 1);
  assert.equal(deleted[0].headers()["if-match"], row.etag);
  assert.equal(deleted[0].headers()["if-source-match"], row.source_etag);
  assert.equal(deleted[0].postData(), null);
  assert.equal(queries.at(-1).enabled, "false");
  assert.equal(queries.at(-1).group_name, "market");
  assert.ok(queries.every(q => q.include_total === "true"));
  assert.equal(await page.innerText("#count"), "共 20 条");
  await page.click("#clear");
  await page.locator("#console:not([aria-busy])").waitFor();
  assert.equal(await page.inputValue("#tool-status"), "");
  assert.ok(!("enabled" in queries.at(-1)));
  for (const width of [375, 820, 1280]) {
    await page.setViewportSize({ width, height: 800 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "width " + width);
  }
});

test("stale deletion shows a conflict and never retries with a newer ETag", async t => {
  let deleted = 0;
  const page = await consolePage(t, (req, path) => {
    if (path === api) return { json: { items: [{ name: "clock", group_name: "test", description: "时钟",
      kind: "local", enabled: true, etag: '"old"' }], total: 1, next_cursor: null } };
    if (req.method() === "DELETE") {
      deleted++;
      return { status: 412, json: { message: "工具已变更，请刷新。", code: "PRECONDITION_FAILED" } };
    }
  });
  await page.click("tbody .remove-tool");
  await page.click("#delete-tool button[type=submit]");
  await page.locator("#delete-tool .error").getByText("工具已变更，请刷新。").waitFor();
  assert.equal(deleted, 1);
  assert.equal(await page.locator("tbody tr").count(), 1);
});
