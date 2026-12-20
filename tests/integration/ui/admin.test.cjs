const assert = require("node:assert/strict");
const { test } = require("node:test");
const { api, sources, consolePage, toolId, toolPath } = require("./helpers.cjs");

test("a legacy row can be stopped with a 204 and an updated ETag, without loading its schema", async t => {
  const row = { name: "legacy", group_name: "orders", kind: "http", enabled: true, etag: '"1"', source_etag: '"api"' };
  const writes = [];
  const page = await consolePage(t, (request, path) => {
    if (path === api) return { json: { items: [row], next_cursor: null } };
    if (path === toolPath("legacy") && request.method() === "PATCH") {
      writes.push(request);
      row.enabled = false;
      row.etag = '"2"';
      return { status: 204, headers: { ETag: row.etag } };
    }
  });
  await page.getByRole("button", { name: "停用", exact: true }).click();
  await page.locator("tbody").getByText("已停用").waitFor();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].headers()["if-match"], '"1"');
  assert.equal(writes[0].headers()["if-source-match"], '"api"');
  assert.deepEqual(writes[0].postDataJSON(), { enabled: false });
});

test("tool switch and confirmed move preserve schema integers", async t => {
  const name = "large_integer";
  let config = '{"kind":"http","source_key":"orders","enabled":false,"group_name":"stopped","input_schema":{"const":9007199254740993}}';
  let tag = 1;
  const page = await consolePage(t, (request, path) => {
    if (path === api) {
      const { kind, enabled, group_name } = JSON.parse(config);
      const item = { name, kind, enabled, group_name, etag: '"' + tag + '"', source_etag: '"orders"' };
      return { json: { items: [item], next_cursor: null } };
    }
    if (path === toolPath(name) + "/move-preview") {
      return { json: {
        from_group: "stopped", to_group: "active", from_enabled: false, to_enabled: true,
        will_enable: [name], move_token: "confirmed",
      } };
    }
    if (path === toolPath(name)) {
      if (request.method() === "PATCH") {
        const enabled = request.postDataJSON().enabled;
        config = config.replace(/"enabled":\s*(true|false)/, '"enabled":' + enabled);
        tag++;
      }
      if (request.method() === "PUT") {
        config = request.postData();
        tag++;
      }
      return {
        headers: { ETag: '"' + tag + '"' }, contentType: "application/json",
        body: '{"id":"' + toolId(name) + '","name":"' + name + '","source_etag":"\\"orders\\"","config":' + config + '}',
      };
    }
  });

  const row = page.locator("tbody tr").filter({ hasText: "large_integer" });
  const click = name => row.getByRole("button", { name, exact: true }).click();
  const dialogs = [], writes = [];
  page.on("request", req => { if (["PATCH", "PUT"].includes(req.method())) writes.push(req); });
  page.on("dialog", dialog => {
    dialogs.push(dialog.message());
    return dialogs.length === 1 ? dialog.dismiss() : dialog.accept();
  });
  await click("启用");
  await row.getByText("已启用").waitFor();
  assert.equal(writes[0].method(), "PATCH");
  assert.deepEqual(writes[0].postDataJSON(), { enabled: true });
  assert.equal(writes[0].headers()["if-match"], '"1"');
  assert.equal(writes[0].headers()["if-source-match"], '"orders"');
  await click("编辑");
  await page.click("#mode-json");
  const editor = page.locator("#config");
  await page.click("#format");
  const formatted = await editor.inputValue();
  assert.match(formatted, /9007199254740993/);
  await editor.fill(formatted.replace('"stopped"', '"active"'));
  const save = page.locator("#editor button[type=submit]");
  await save.click();
  await page.locator("#editor:not([aria-busy=true])").waitFor();
  assert.match(dialogs[0], /stopped.*active/);
  assert.match(dialogs[0], /恢复对外可见.*large_integer/);
  assert.equal(writes.length, 1);
  await save.click();
  await row.getByText("active", { exact: true }).waitFor();
  assert.equal(dialogs.length, 2);
  assert.equal(writes.length, 2);
  assert.equal(writes[1].method(), "PUT");
  assert.equal(writes[1].headers()["if-source-match"], '"orders"');
  assert.ok(writes[1].headers()["x-move-token"]);
  assert.match(writes[1].postData(), /9007199254740993/);
  await click("编辑");
  assert.match(await editor.inputValue(), /9007199254740993/);
  await page.click("#editor [data-close]");

  // Without raw numeric tokens, refuse to rewrite a rounded schema. The
  // boolean-only PATCH must still allow an emergency stop.
  await page.evaluate(() => { JSON.rawJSON = undefined; });
  await click("编辑");
  await page.locator("#console .error").filter({ hasText: "无法无损编辑" }).waitFor();
  assert.equal(writes.length, 2);
  await click("停用");
  await row.getByText("已停用").waitFor();
  assert.deepEqual(writes[2].postDataJSON(), { enabled: false });
  assert.equal(writes[2].headers()["if-match"], '"3"');
  assert.match(config, /9007199254740993/);
});

test("switch uses the displayed tool and source tags even if another editor has saved", async t => {
  const tools = [
    { name: "lookup", kind: "http", etag: '"trial"', source_etag: '"old-api"', description: "试验查询" },
    { name: "shipping", kind: "mcp", etag: '"shipping"', source_etag: '"old-mcp"' },
    { name: "unknown", kind: "local" },
    { name: "incomplete", kind: "mcp", etag: '"only-tool"' },
    { name: "calculator", kind: "local", etag: '"local"' },
  ].map(row => ({ group_name: "trial", enabled: false, ...row }));
  const patches = [];
  const page = await consolePage(t, (request, path) => {
    if (path === api) return { json: { items: tools, next_cursor: null } };
    if (request.method() === "PATCH") {
      const item = tools.find(tool => path === toolPath(tool.name));
      const headers = request.headers();
      patches.push([item.name, headers["if-match"], headers["if-source-match"]]);
      if (item.etag !== headers["if-match"] || item.source_etag !== headers["if-source-match"]) {
        return { status: 412, json: { code: "PRECONDITION_FAILED", request_id: item.name } };
      }
      item.enabled = request.postDataJSON().enabled;
      return { json: { name: item.name, config: item } };
    }
  });
  Object.assign(tools[0], { group_name: "online", description: "正式创建", etag: '"live"' });
  tools[1].source_etag = '"new-mcp"';
  const click = async name => {
    const row = page.locator("tbody tr").filter({ hasText: name });
    await row.getByRole("button", { name: "启用", exact: true }).click();
    await page.locator("#console:not([aria-busy])").waitFor();
  };
  for (const item of tools.slice(0, 4)) {
    await click(item.name);
    assert.match(await page.locator("#console .error").innerText(), /刷新列表.*核对/);
    assert.equal(item.enabled, false);
  }
  assert.deepEqual(patches, [["lookup", '"trial"', '"old-api"'], ["shipping", '"shipping"', '"old-mcp"']]);
  await page.click("#refresh");
  await page.getByText("正式创建").waitFor();
  await click("shipping");
  await click("calculator");
  assert.deepEqual(patches.slice(2), [["shipping", '"shipping"', '"new-mcp"'], ["calculator", '"local"', undefined]]);
});

test("decimal tokens that round to safe integers survive formatting or block it in older browsers", async t => {
  const page = await consolePage(t, (request, path) => {
    if (path === api && request.method() === "GET") return { json: { items: [], next_cursor: null } };
  });
  await page.click("#add");
  await page.click("#mode-json");
  const editor = page.locator("#config");
  const raw = '{"input_schema":{"minimum":1.0000000000000000001}}';
  await editor.fill(raw);
  await page.click("#format");
  assert.ok((await editor.inputValue()).includes("1.0000000000000000001"));
  await page.evaluate(() => { JSON.rawJSON = undefined; });
  const assertBlocked = async () => {
    await editor.fill(raw);
    await page.click("#format");
    await page.locator("#editor .error").filter({ hasText: "无法无损编辑" }).waitFor();
    assert.equal(await editor.inputValue(), raw);
  };
  await assertBlocked();
  await page.evaluate(() => {
    const parse = JSON.parse;
    JSON.parse = (text, reviver) => parse(text, reviver && ((key, value) => reviver(key, value)));
  });
  await assertBlocked();
  const normal = { value: 1, label: "1.0000000000000000001" };
  await editor.fill(JSON.stringify(normal));
  await page.click("#format");
  assert.equal(await editor.inputValue(), JSON.stringify(normal, null, 2));
});

test("format and save reject duplicate JSON keys, invalid UTF-8 cancels a previous import preview", async t => {
  const imports = [];
  const page = await consolePage(t, (request, path) => {
    if (path === api && request.method() === "GET") return { json: { items: [], next_cursor: null } };
    if (path === "/admin/v1/import") {
      imports.push(request.postData());
      return { json: { created: 1, skipped: 0, updated: 0, preview_token: "test", will_enable: [], affected_tools: [] } };
    }
  });
  await page.click("#add");
  await page.click("#mode-json");
  const editor = page.locator("#config");
  for (const invalid of [
    '{"enabled":false,"enabled":true}',
    '{"schema":[{"name":"a","\\u006eame":"b"}]}',
    '{"nested":{"__proto__":1,"__proto__":2}}',
  ]) {
    await editor.fill(invalid);
    for (const action of ["#format", "#editor button[type=submit]"]) {
      await page.click(action);
      await page.locator("#editor .error").filter({ hasText: "重复" }).waitFor();
      assert.equal(await editor.inputValue(), invalid);
    }
  }
  const valid = { nodes: [{ a: "}:\"a\":1" }, { a: "{" }], a: "a" };
  await editor.fill(JSON.stringify(valid));
  await page.click("#format");
  assert.equal(await editor.inputValue(), JSON.stringify(valid, null, 2));
  await page.click("#editor [data-close]");

  await page.click("#upload");
  const file = { name: "tools.yaml", mimeType: "application/yaml" };
  const yaml = "groups:\n  trial: {enabled: true}";
  await page.setInputFiles("#file", { ...file, buffer: Buffer.from(yaml) });
  await page.click("#import");
  await page.getByRole("button", { name: "确认导入" }).waitFor();
  await page.setInputFiles("#file", { ...file, buffer: Buffer.from([0x61, 0x3a, 0x20, 0xff]) });
  await page.locator("#importer .error").filter({ hasText: "UTF-8" }).waitFor();
  assert.equal(await page.inputValue("#yaml"), "");
  assert.equal(await page.locator("#import").innerText(), "预览变更");
  await page.click("#import");
  assert.deepEqual(imports, [yaml]);
});

test("YAML preview names the actual table, columns, filters and limits before confirmation", async t => {
  const page = await consolePage(t, (request, path) => {
    if (path === api && request.method() === "GET") return { json: { items: [], next_cursor: null } };
    if (path === "/admin/v1/import") return { json: {
      created: 0, updated: 1, skipped: 0, preview_token: "test", will_enable: ["lookup"], affected_tools: [],
      schema_literals: { number: 2, string: 1 },
      database_queries: [{ source_key: "stock", tools: ["lookup"], query: {
        query_id: "inventory", schema: "public", table: "new_stock", filters: ["sku"],
        columns: ["sku", "quantity"], max_rows: 10, timeout_ms: 2000,
      } }],
    } };
  });
  await page.click("#upload");
  await page.fill("#yaml", "tools:\n  lookup: {}");
  await page.click("#import");
  await page.getByRole("button", { name: "确认导入" }).waitFor();
  const text = await page.locator("#preview").textContent();
  assert.ok(text.includes("按数字解析 2 项，按字符串保留 1 项"));
  for (const field of ["stock", "lookup", "public.new_stock", "sku、quantity", "筛选列 sku", "10 行", "2000 ms"]) {
    assert.ok(text.includes(field), text);
  }
});

const discoverPath = sources + "/upstream/discover";
const source = { source_key: "upstream", etag: '"source"', config: { kind: "mcp", endpoint_ref: "env:UPSTREAM" } };

async function discoveryPage(t, dispatch) {
  const page = await consolePage(t, (request, path, params) => {
    if (path === api && request.method() === "GET") return { json: { items: [], next_cursor: null } };
    if (path === sources) return { json: { items: [source], next_cursor: null } };
    return dispatch(request, path, params);
  });
  await page.click("nav [data-resource=sources]");
  await page.getByRole("button", { name: "发现工具" }).click();
  await page.fill("#destination", "test");
  return page;
}

function toolCandidate(remoteName, name = remoteName) {
  return { name, status: name === remoteName ? "new" : "conflict", config: {
    kind: "mcp", group_name: "test", source_key: "upstream", enabled: false, description: "示例工具",
    target: { remote_name: remoteName }, input_schema: { type: "object" },
  } };
}

function registeredTool() {
  const item = { ...toolCandidate("find", "lookup"), id: toolId("lookup"), status: "existing" };
  item.config.input_schema = { type: "object", required: ["shipment_id"] };
  const local = {
    ...item.config, group_name: "shipping", enabled: true, timeout_ms: 2300, side_effects: false,
    description: "本地描述", input_schema: { type: "object", required: ["id"] }, output_schema: { type: "object" },
  };
  return { item, local };
}

test("MCP refresh compares expanded exponents exactly and preserves adjacent decimal tokens", async t => {
  const { item, local } = registeredTool();
  item.config.description = local.description;
  item.config.input_schema = { type: "object", enum: ["N", "Z", true] };
  item.config.output_schema = { type: "object", const: "D" };
  local.input_schema = item.config.input_schema;
  local.output_schema = item.config.output_schema;
  const wire = (payload, remote) => ({
    contentType: "application/json",
    body: JSON.stringify(payload)
      .replace('"N"', remote ? "1.00e+23" : "100000000000000000000000")
      .replace('"Z"', remote ? "-0.00" : "0")
      .replace('"D"', remote ? "1234567890.1234567890000002" : "1234567890.1234567890000001"),
  });
  const writes = [];
  const page = await discoveryPage(t, (request, path) => {
    if (path === discoverPath) return wire({ items: [item], issues: [], next_cursor: null, source_etag: source.etag }, true);
    if (path === toolPath("lookup") && request.method() === "GET") {
      const record = { id: item.id, name: item.name, config: local, source_etag: source.etag, source_endpoint_ref: source.config.endpoint_ref };
      return { ...wire(record, false), headers: { ETag: '"1"' } };
    }
    if (path === toolPath("lookup") && request.method() === "PUT") {
      writes.push(request.postData());
      return { json: { name: item.name } };
    }
  });
  await page.fill("#aliases", '{"find":"lookup"}');
  await page.click("#browse");
  await page.getByRole("button", { name: "核对更新" }).click();
  const panel = page.locator("#mcp-refresh");
  await panel.getByText("输入声明一致").waitFor();
  assert.equal(await panel.getByRole("checkbox").count(), 1);
  await panel.getByLabel("更新输出声明").check();
  await panel.getByRole("button", { name: "确认更新所选项" }).click();
  await panel.waitFor({ state: "hidden" });
  assert.equal(writes.length, 1);
  assert.ok(writes[0].includes("100000000000000000000000"));
  assert.ok(writes[0].includes("1234567890.1234567890000002"));
});

test("MCP refresh compares on demand and only changes reviewed declarations with both original tags", async t => {
  const { item, local } = registeredTool();
  const writes = [];
  let config = local, reads = 0;
  const page = await discoveryPage(t, (request, path) => {
    if (path === discoverPath) return { json: { items: [item], issues: [], next_cursor: null, source_etag: source.etag } };
    if (path !== toolPath("lookup")) return;
    if (request.method() === "GET") {
      reads++;
      return { headers: { ETag: '"tool-' + writes.length + '"' }, json: {
        name: item.name, config, source_etag: source.etag, source_endpoint_ref: source.config.endpoint_ref,
      } };
    }
    if (request.method() === "PUT") {
      writes.push(request);
      config = request.postDataJSON();
      // PostgreSQL may return declarations with a different object key order.
      config.input_schema = { required: config.input_schema.required, type: "object" };
      return { json: { name: item.name, config } };
    }
  });
  await page.fill("#aliases", '{"find":"lookup"}');
  await page.click("#browse");
  const compare = page.getByRole("button", { name: "核对更新" });
  const panel = page.locator("#mcp-refresh");
  const apply = panel.getByRole("button", { name: "确认更新所选项" });
  await compare.waitFor();
  assert.equal(reads, 0);
  await compare.click();
  await panel.waitFor();
  assert.match(await panel.innerText(), /lookup[\s\S]*env:UPSTREAM.*find/);
  assert.match(await panel.innerText(), /shipping.*已启用.*2300.*无副作用/);
  for (const value of ['"id"', '"shipment_id"', "本地描述", "示例工具", "未声明"]) {
    assert.ok((await panel.innerText()).includes(value), value);
  }
  assert.equal(await apply.isDisabled(), true);
  await panel.getByLabel("更新描述").check();
  await panel.getByRole("button", { name: "关闭" }).click();
  assert.equal(writes.length, 0);
  await compare.click();
  await panel.waitFor();
  assert.equal(await apply.isDisabled(), true);
  await panel.getByLabel("更新输入声明").check();
  await panel.getByLabel("移除输出声明").check();
  await apply.click();
  await page.locator("#discovery [role=status]").filter({ hasText: "已更新工具 lookup" }).waitFor();
  assert.equal(writes.length, 1);
  const expected = { ...local, input_schema: item.config.input_schema };
  delete expected.output_schema;
  assert.deepEqual(writes[0].postDataJSON(), expected);
  assert.equal(writes[0].headers()["if-match"], '"tool-0"');
  assert.equal(writes[0].headers()["if-source-match"], source.etag);
  assert.equal(writes[0].headers()["if-none-match"], undefined);
  await compare.click();
  await panel.waitFor();
  assert.equal(await panel.getByRole("checkbox").count(), 1);
  await panel.getByLabel("更新描述").check();
  await apply.click();
  await panel.waitFor({ state: "hidden" });
  assert.equal(writes[1].headers()["if-match"], '"tool-1"');
  assert.deepEqual(writes[1].postDataJSON(), { ...expected, description: item.config.description });
  await compare.click();
  await panel.getByText(/无需更新/).waitFor();
  assert.equal(await apply.isDisabled(), true);
  assert.equal(await panel.getByRole("checkbox").count(), 0);
  assert.equal(writes.length, 2);
});

test("MCP refresh refuses changed mappings or sources and never retries a stale write", async t => {
  const { item, local } = registeredTool();
  const detail = {
    name: item.name, config: local, source_etag: source.etag, source_endpoint_ref: source.config.endpoint_ref,
  };
  const replies = [
    { ...detail, config: { ...local, target: { remote_name: "another" } } },
    { ...detail, source_etag: '"other"' }, detail, detail,
  ];
  let writes = 0, reads = 0;
  const page = await discoveryPage(t, (request, path) => {
    if (path === discoverPath) return { json: { items: [item], issues: [], next_cursor: null, source_etag: source.etag } };
    if (path !== toolPath("lookup")) return;
    if (request.method() === "GET") {
      return { headers: reads === 2 ? {} : { ETag: '"tool"' }, json: replies[reads++] };
    }
    if (request.method() === "PUT") {
      writes++;
      return { status: 412, json: { code: "PRECONDITION_FAILED", message: "工具条件已过期" } };
    }
  });
  await page.fill("#aliases", '{"find":"lookup"}');
  const compare = page.getByRole("button", { name: "核对更新" });
  for (let i = 0; i < 3; i++) {
    await page.click("#browse");
    await compare.click();
    await page.locator("#discovery .error").filter({ hasText: "重新预览" }).waitFor();
    assert.equal(await page.locator("#results article").count(), 0);
    assert.equal(writes, 0);
  }
  await page.click("#browse");
  await compare.click();
  const panel = page.locator("#mcp-refresh");
  await panel.getByLabel("更新输入声明").check();
  const submit = panel.getByRole("button", { name: "确认更新所选项" });
  await submit.click();
  await panel.locator(".error").filter({ hasText: "工具条件已过期" }).waitFor();
  assert.equal(await submit.isDisabled(), true);
  assert.equal(await panel.getByLabel("更新输入声明").isDisabled(), true);
  assert.equal(await page.locator("#results article").count(), 0);
  assert.equal(reads, 4);
  assert.equal(writes, 1);
});

test("conflicting public names require a rename and only the selected upstream is marked saved", async t => {
  const items = [toolCandidate("old", "same"), toolCandidate("new", "same")];
  const writes = [];
  const page = await discoveryPage(t, (request, path) => {
    if (path === discoverPath) return { json: { items, issues: [], next_cursor: null, source_etag: '"source"' } };
    if (path === api && request.method() === "POST") {
      writes.push([path, request.postDataJSON().name, request.postDataJSON().config.target.remote_name, request.headers()["if-source-match"]]);
      const body = request.postDataJSON();
      return { status: 201, json: { id: toolId(body.name), ...body } };
    }
  });
  await page.fill("#aliases", '{"old":"same","old":"other"}');
  await page.click("#browse");
  await page.locator("#discovery .error").filter({ hasText: "重复" }).waitFor();
  await page.fill("#aliases", '{"old":"same","new":"same"}');
  await page.click("#browse");
  const old = page.locator("#results article").filter({ hasText: "上游工具 old" });
  const other = page.locator("#results article").filter({ hasText: "上游工具 new" });
  await old.getByRole("button", { name: "改名登记" }).click();
  await page.click("#editor button[type=submit]");
  await page.locator("#editor .error").filter({ hasText: "冲突" }).waitFor();
  assert.deepEqual(writes, []);
  await page.fill("#key", "legacy");
  await page.click("#editor button[type=submit]");
  await old.getByText("已登记为 legacy").waitFor();
  assert.equal(await other.getByRole("button", { name: "改名登记" }).count(), 1);
  assert.deepEqual(writes, [[api, "legacy", "old", '"source"']]);
});

test("discovery shrinks only a large page and keeps the same cursor, filters and previous span", async t => {
  const requests = [];
  const page = await discoveryPage(t, (request, path, params) => {
    if (path !== discoverPath) return;
    const cursor = params.get("cursor");
    const limit = Number(params.get("limit"));
    requests.push([cursor, limit, request.postData()]);
    if (cursor && limit > 10) return { status: 413, json: { code: "CATALOG_TOO_LARGE" } };
    return { json: {
      items: [toolCandidate(cursor ? "second" : "first")], issues: [],
      next_cursor: cursor ? null : "signed", source_etag: '"source"',
    } };
  });
  await page.click("#browse");
  await page.locator("#results").getByText("first").waitFor();
  await page.click("#browse");
  await page.locator("#results").getByText("second").waitFor();
  assert.match(await page.locator("#discovery [role=status]").innerText(), /10 条/);
  await page.click("#back");
  await page.locator("#results").getByText("first").waitFor();
  assert.deepEqual(requests.map(([cursor, size]) => [cursor, size]), [
    [null, 20], ["signed", 20], ["signed", 10], [null, 20],
  ]);
  assert.equal(new Set(requests.map(row => row[2])).size, 1);
});

test("HTTP editor retains the original source tag and requires confirmation to switch endpoints", async t => {
  const config = {
    kind: "http", source_key: "orders", group_name: "trial", enabled: false,
    target: { method: "POST", path: "/orders" },
  };
  const changes = [], reads = [], dialogs = [];
  const page = await consolePage(t, (request, path) => {
    if (path === api) return { json: { items: [{ name: "submit", ...config }], next_cursor: null } };
    if (path === toolPath("submit") && request.method() === "GET") {
      return { headers: { ETag: '"tool"' }, json: {
        name: "submit", config, source_etag: '"trial"', source_endpoint_ref: "env:TRIAL",
      } };
    }
    if (path === sources + "/live") {
      reads.push(request.url());
      return { headers: { ETag: '"live"' }, json: {
        source_key: "live", config: { kind: "http", endpoint_ref: "env:LIVE", secret_ref: "env:ORDERS_TOKEN" },
      } };
    }
    if (path === toolPath("submit") && request.method() === "PUT") {
      const tag = request.headers()["if-source-match"];
      changes.push([request.headers()["if-match"], tag]);
      if (tag === '"trial"') return { status: 412, json: { message: "来源已经变更。" } };
      return { json: { name: "submit", config: request.postDataJSON() } };
    }
  });
  page.on("dialog", dialog => {
    dialogs.push(dialog.message());
    return dialogs.length === 1 ? dialog.dismiss() : dialog.accept();
  });
  await page.click("tbody .name");
  await page.locator("#impact").waitFor();
  assert.match(await page.innerText("#impact"), /orders.*env:TRIAL/);
  await page.click("#mode-json");
  await page.fill("#config", JSON.stringify({ ...config, enabled: true }));
  const save = "#editor button[type=submit]";
  await page.click(save);
  await page.locator("#editor .error").filter({ hasText: "变更" }).waitFor();
  assert.deepEqual(changes, [['"tool"', '"trial"']]);
  assert.equal(reads.length, 0);
  await page.fill("#config", JSON.stringify({ ...config, source_key: "live", enabled: true }));
  await page.click(save);
  await page.locator("#editor:not([aria-busy])").waitFor();
  assert.match(dialogs[0], /live.*env:LIVE/);
  assert.match(dialogs[0], /env:ORDERS_TOKEN/);
  assert.equal(changes.length, 1);
  await page.click(save);
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.deepEqual(changes[1], ['"tool"', '"live"']);
  assert.equal(reads.length, 2);
});

test("returning from a downsized page restores the previous list boundary and filters", async t => {
  const pages = [];
  const page = await consolePage(t, (request, path, params) => {
    if (path === "/admin/v1/groups") return { json: { items: [
      { group_name: "orders", config: { enabled: true } },
    ], next_cursor: null } };
    if (path !== api) return;
    if (!params.has("group_name")) return { json: { items: [], next_cursor: null } };
    const cursor = params.get("cursor"), size = Number(params.get("limit"));
    pages.push([cursor, size, params.get("group_name")]);
    if (cursor && size > 10) return { status: 413, json: { code: "CATALOG_TOO_LARGE" } };
    const start = Number(cursor);
    const items = Array.from({ length: size }, (_, i) => ({
      name: "T" + (start + i + 1), group_name: "orders", kind: "local", enabled: false,
    }));
    return { json: { items, next_cursor: String(start + size) } };
  });
  await page.selectOption("#group", "orders");
  for (const [action, first, last] of [[null, 1, 20], ["#next", 21, 30], ["#prev", 1, 20], ["#next", 21, 30]]) {
    if (action) await page.click(action);
    await page.locator("#console:not([aria-busy])").waitFor();
    const names = await page.locator("tbody .name").allTextContents();
    assert.equal(names[0], "T" + first);
    assert.equal(names.at(-1), "T" + last);
    assert.equal(Number(await page.inputValue("#limit")), last - first + 1);
  }
  assert.deepEqual(pages.slice(0, 4), [
    [null, 20, "orders"], ["20", 20, "orders"], ["20", 10, "orders"], [null, 20, "orders"],
  ]);
});

test("discovery clears stale candidates and cursors without losing search inputs", async t => {
  const requests = [];
  const failures = [
    { status: 409, json: { code: "PREVIEW_CHANGED", message: "上游清单变化" } },
    { status: 400, json: { code: "INVALID_REQUEST", message: "游标无效" } },
    { status: 502, json: { code: "INVALID_CURSOR", message: "上游返回了重复的分页游标" } },
    { status: 412, json: { code: "PRECONDITION_FAILED" } },
  ];
  let index = 0;
  const page = await discoveryPage(t, (request, path, params) => {
    if (path !== discoverPath) return;
    const cursor = params.get("cursor");
    requests.push([cursor, request.headers()["if-source-match"], request.postDataJSON()]);
    if (cursor) return failures[index++];
    return { json: {
      items: [toolCandidate("candidate" + index)], issues: [], next_cursor: "next", source_etag: '"source"',
    } };
  });
  await page.fill("#prefix", "cat_");
  assert.match(await page.innerText("#discover-title"), /env:UPSTREAM/);
  for (let i = 0; i < failures.length; i++) {
    await page.click("#browse");
    await page.getByText("candidate" + i).waitFor();
    await page.click("#browse");
    await page.locator("#discovery .error").waitFor();
    if (failures[i].json.message) assert.ok((await page.innerText("#discovery .error")).includes(failures[i].json.message));
    assert.equal(await page.locator("#results article").count(), 0);
    assert.equal(await page.isHidden("#back"), true);
    assert.equal(await page.innerText("#browse"), "预览工具");
    assert.equal(await page.inputValue("#prefix"), "cat_");
  }
  assert.deepEqual(requests, failures.flatMap(() => [null, "next"].map(cursor =>
    [cursor, '"source"', { group_name: "test", prefix: "cat_" }])));
});
