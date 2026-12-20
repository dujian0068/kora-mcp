const assert = require("node:assert/strict");
const { test } = require("node:test");
const { api, sources, consolePage, toolId, toolPath } = require("./helpers.cjs");

const specPath = "/admin/v1/openapi/preview";
const json = '{"openapi":"3.1.0","paths":{"/orders":{"get":{"x-limit":9007199254740993}}}}';
const yaml = "openapi: 3.1.0\npaths:\n  /orders:\n    get: {}";
const available = [
  { source_key: "orders_api", etag: '"orders-v1"', config: { kind: "http", endpoint_ref: "env:ORDERS_URL" } },
  { source_key: "inventory_db", etag: '"db-v1"', config: { kind: "database", endpoint_ref: "env:INVENTORY_DSN" } },
];

async function sourcesPage(t, dispatch) {
  const page = await consolePage(t, (request, path, params) => {
    if (path === api && request.method() === "GET") return { json: { items: [], next_cursor: null } };
    if (path === sources) return { json: { items: available, next_cursor: null } };
    return dispatch(request, path, params);
  });
  await page.click("nav [data-resource=sources]");
  await page.getByText("orders_api", { exact: true }).waitFor();
  return page;
}

async function openSpec(page, document) {
  await page.getByRole("button", { name: "导入 OpenAPI" }).click();
  await page.fill("#spec-group", "orders");
  if (document === json) {
    await page.setInputFiles("#spec-file", {
      name: "orders.json", mimeType: "application/json", buffer: Buffer.from(document),
    });
  } else {
    await page.fill("#spec", document);
  }
  await page.click("#spec-browse");
}

function operation(name, group_name = "orders", status = "new", path = "/orders") {
  return {
    name, method: "GET", path, status, changes: [],
    config: {
      kind: "http", source_key: "orders_api", group_name,
      enabled: false, side_effects: false, description: "查询订单",
      target: { method: "GET", path, headers: { "X-Locale": "lang" } },
      input_schema: { type: "object", properties: { order_id: { type: "integer", minimum: 0 } } },
    },
  };
}

function preview(items, more = {}) {
  return { json: { items, issues: [], source_etag: '"orders-v1"', next_cursor: null, ...more } };
}

test("OpenAPI selects one operation, rechecks renamed conflicts and keeps original integer tokens", async t => {
  const received = [], writes = [];
  const page = await sourcesPage(t, (request, path) => {
    if (path === specPath) {
      received.push(request);
      const selected = request.postDataJSON().operations?.[0];
      const items = selected ? [operation(selected.name, selected.group_name)] : [
        operation("lookup", "orders", "conflict"), operation("ignored", "orders", "new", "/ignored"),
      ];
      const data = preview(items, { issues: [{ path: "/paths/notes", message: "不支持的操作" }] }).json;
      return { contentType: "application/json", body: JSON.stringify(data).replace('"minimum":0', '"minimum":9007199254740993') };
    }
    if (path === api && request.method() === "POST") {
      writes.push(request);
      const body = request.postDataJSON();
      return { status: 201, json: { id: toolId(body.name), ...body } };
    }
  });
  await openSpec(page, json);
  await page.getByText("/paths/notes 不支持的操作").waitFor();
  const conflict = page.locator("#operations article").filter({ hasText: "名称冲突" });
  await conflict.getByRole("button", { name: "选择" }).click();
  assert.equal(await page.isDisabled("#operation-confirm"), true);
  await page.fill("#operation-group", "public");
  await page.click("#operation-confirm");
  await page.locator("#operation .error").filter({ hasText: "冲突" }).waitFor();
  await page.fill("#operation-name", "order_list");
  await page.click("#operation-confirm");
  await page.getByRole("button", { name: "确认登记" }).waitFor();
  assert.equal(received.length, 2);
  assert.equal(received[0].postDataJSON().group_name, "orders");
  assert.deepEqual(received[1].postDataJSON().operations,
    [{ method: "GET", path: "/orders", group_name: "public", name: "order_list" }]);
  for (const request of received) {
    assert.match(request.postData(), /9007199254740993/);
    assert.equal(request.headers()["if-source-match"], '"orders-v1"');
  }
  assert.match(await page.innerText("#operation-config"), /9007199254740993/);
  assert.equal(writes.length, 0);
  await page.click("#operation-confirm");
  await conflict.getByText("已保存为 order_list").waitFor();
  assert.equal(writes.length, 1);
  const [write] = writes;
  assert.equal(new URL(write.url()).pathname, api);
  assert.equal(write.postDataJSON().name, "order_list");
  assert.equal(write.headers()["if-none-match"], undefined);
  assert.equal(write.headers()["if-source-match"], '"orders-v1"');
  assert.equal(write.postDataJSON().config.enabled, false);
  assert.equal(write.postDataJSON().config.group_name, "public");
  assert.match(write.postData(), /9007199254740993/);
  assert.equal(await page.locator("#operations button").count(), 1);
});

test("OpenAPI displays existing changes, requires move approval and invalidates stale writes", async t => {
  const writes = [], previews = [], dialogs = [];
  const page = await sourcesPage(t, (request, path) => {
    if (path === specPath) {
      previews.push(request.postDataJSON());
      return preview([{
        ...operation("orders", "orders", "existing"), id: toolId("orders"), current_group: "trial", current_enabled: true,
        etag: '"tool-v1"', changes: ["group_name", "enabled", "input_schema"],
      }]);
    }
    if (path === toolPath("orders") + "/move-preview") {
      return { json: { from_group: "trial", to_group: "orders", from_enabled: false, to_enabled: true,
        move_token: "approved", will_enable: [] } };
    }
    if (request.method() === "PUT") {
      writes.push(request);
      return { status: 412, json: { code: "PRECONDITION_FAILED", message: "工具已变更。" } };
    }
  });
  page.on("dialog", dialog => {
    dialogs.push(dialog.message());
    return dialogs.length === 1 ? dialog.dismiss() : dialog.accept();
  });
  await openSpec(page, yaml);
  await page.click("#operations button");
  assert.match(await page.innerText("#operation-note"), /input_schema.*立即停用/);
  await page.click("#operation-confirm");
  await page.locator("#operation:not([aria-busy])").waitFor();
  assert.match(dialogs[0], /trial.*orders/);
  assert.equal(writes.length, 0);
  await page.click("#operation-confirm");
  await page.locator("#operation .error").filter({ hasText: "已变更" }).waitFor();
  assert.equal(writes.length, 1);
  const headers = writes[0].headers();
  assert.equal(headers["if-match"], '"tool-v1"');
  assert.equal(headers["if-source-match"], '"orders-v1"');
  assert.equal(headers["x-move-token"], "approved");
  await page.click("#operation-confirm");
  await page.getByRole("button", { name: "确认更新并停用" }).waitFor();
  assert.equal(previews.length, 2);
  assert.equal(previews[0].document, yaml);
  assert.equal(writes.length, 1);
});

test("OpenAPI pagination is read-only and editing or bad files discard the previous preview", async t => {
  const requests = [];
  const page = await sourcesPage(t, (request, path, params) => {
    if (path !== specPath) return;
    const cursor = params.get("cursor");
    requests.push([cursor, Number(params.get("limit")), request.postData()]);
    if (cursor && Number(params.get("limit")) > 10) return { status: 413, json: { code: "CATALOG_TOO_LARGE" } };
    return cursor ? preview([operation("second")]) : preview([operation("first")], { next_cursor: "signed" });
  });
  await page.setViewportSize({ width: 390, height: 810 });
  await openSpec(page, yaml);
  await page.getByText("first").waitFor();
  await page.click("#spec-browse");
  await page.getByText("second").waitFor();
  await page.click("#spec-back");
  await page.getByText("first").waitFor();
  assert.deepEqual(requests.map(([cursor, limit]) => [cursor, limit]), [[null, 20], ["signed", 20], ["signed", 10], [null, 20]]);
  assert.equal(new Set(requests.map(r => r[2])).size, 1);
  await page.click("#spec-input summary");
  await page.fill("#spec", '{"openapi":"3.1.0","openapi":"3.0.0"}');
  assert.equal(await page.locator("#operations article").count(), 0);
  await page.click("#spec-browse");
  await page.locator("#openapi .error").filter({ hasText: "重复" }).waitFor();
  await page.setInputFiles("#spec-file", { name: "bad.yaml", mimeType: "application/yaml", buffer: Buffer.from([0xff]) });
  await page.locator("#openapi .error").filter({ hasText: "UTF-8" }).waitFor();
  assert.equal(await page.inputValue("#spec"), "");
  assert.equal(requests.length, 4);
  assert.equal(await page.locator("#openapi").evaluate(node => node.scrollWidth <= node.clientWidth), true);
});

test("database catalog shows only query metadata and creates a disabled, source-bound tool", async t => {
  const writes = [];
  let online = true;
  const page = await sourcesPage(t, (request, path) => {
    if (path === sources + "/inventory_db/catalog") {
      if (!online) return { status: 502, json: { message: "数据库不可用。" } };
      const query = {
        query_id: "inventory_by_sku", schema: "public", table: "inventory", available: true,
        columns: [
          { name: "sku", type: "text", available: true },
          { name: "store_id", type: "bigint", available: true },
          { name: "total", type: "numeric", available: true },
        ],
        filters: ["sku", "store_id"],
      };
      return { json: {
        source_etag: '"db-v1"', max_rows: 5, timeout_ms: 1500,
        queries: [query, { ...query, query_id: "disabled", available: false,
          columns: [{ name: "missing", type: null, available: false }] }],
      } };
    }
    if (path === api && request.method() === "POST") {
      writes.push(request);
      const body = request.postDataJSON();
      return { status: 201, json: { id: toolId(body.name), ...body } };
    }
  });
  await page.getByRole("button", { name: "查询目录" }).click();
  await page.getByText("查询不可用").waitFor();
  assert.equal(await page.locator("#queries button").count(), 1);
  assert.match(await page.innerText("#queries"), /public.inventory/);
  assert.match(await page.innerText("#queries"), /missing.*不可用/);
  await page.click("#queries button");
  await page.locator("#catalog .error").filter({ hasText: "分组" }).waitFor();
  await page.fill("#catalog-group", "inventory");
  await page.click("#queries button");
  assert.equal(await page.inputValue("#key"), "inventory_by_sku");
  assert.equal(writes.length, 0);
  await page.click("#editor button[type=submit]");
  await page.getByText("已保存工具 inventory_by_sku。").waitFor();
  assert.equal(writes.length, 1);
  const [write] = writes;
  assert.equal(new URL(write.url()).pathname, api);
  assert.equal(write.postDataJSON().name, "inventory_by_sku");
  assert.equal(write.headers()["if-source-match"], '"db-v1"');
  assert.equal(write.headers()["if-none-match"], undefined);
  const body = write.postDataJSON().config;
  assert.equal(body.kind, "database");
  assert.equal(body.enabled, false);
  assert.equal(body.side_effects, false);
  assert.equal(body.source_key, "inventory_db");
  assert.equal(body.timeout_ms, 1500);
  assert.deepEqual(body.input_schema.properties, { sku: { type: "string" }, store_id: { type: "integer" } });
  assert.deepEqual(body.input_schema.required, ["sku", "store_id"]);
  assert.deepEqual(body.target, { query_id: "inventory_by_sku", max_rows: 5, params: { sku: "sku", store_id: "store_id" } });
  assert.doesNotMatch(write.postData(), /env:|public\.|"schema"|total|DSN/);
  online = false;
  await page.click("#catalog-refresh");
  await page.locator("#catalog .error").filter({ hasText: "数据库不可用" }).waitFor();
  assert.equal(await page.locator("#queries button").count(), 0);
});

test("tool and source templates expose HTTP header mappings and read-only database registration", async t => {
  const page = await sourcesPage(t, () => {});
  const template = async label => {
    await page.selectOption("#preset", { label });
    return JSON.parse(await page.inputValue("#config"));
  };
  await page.click("#add");
  assert.deepEqual(await template("PostgreSQL 只读查询"), { kind: "database", endpoint_ref: "env:INVENTORY_DSN" });
  await page.click("#editor [data-close]");
  await page.click("nav [data-resource=tools]");
  await page.click("#add");
  const http = await template("HTTP API");
  assert.deepEqual(http.target.query, { lang: "lang" });
  assert.deepEqual(http.target.headers, { "X-Locale": "lang" });
  assert.equal(http.input_schema.properties.lang.type, "string");
  const db = await template("PostgreSQL 只读查询");
  assert.equal(db.source_key, "inventory_db");
  assert.equal(db.enabled, false);
  assert.equal(db.side_effects, false);
  assert.equal(db.target.query_id, "inventory_by_sku");
});

test("OpenAPI refuses a changed endpoint on initial or renamed preview, even behind an old proxy", async t => {
  const requests = [];
  let result = { status: 412, json: { code: "PRECONDITION_FAILED" } };
  const page = await sourcesPage(t, (request, path) => {
    if (path !== specPath) return;
    requests.push(request);
    return result;
  });
  await openSpec(page, yaml);
  await page.locator("#openapi .error").filter({ hasText: "刷新来源列表" }).waitFor();
  assert.match(await page.innerText("#openapi-title"), /env:ORDERS_URL/);
  assert.equal(await page.locator("#operations article").count(), 0);

  result = preview([operation("get_order")]);
  await page.click("#spec-browse");
  await page.click("#operations button");
  assert.match(await page.innerText("#operation-path"), /env:ORDERS_URL/);
  result = preview([operation("renamed")], { source_etag: '"production"' });
  await page.fill("#operation-name", "renamed");
  await page.click("#operation-confirm");
  await page.locator("#operation .error").filter({ hasText: "刷新来源列表" }).waitFor();
  await page.fill("#operation-name", "another_name");
  assert.equal(await page.isDisabled("#operation-confirm"), true);
  assert.equal(await page.locator("#operations button").count(), 0);
  assert.equal(requests.length, 3);
  for (const request of requests) assert.equal(request.headers()["if-source-match"], '"orders-v1"');
});

test("database drafts expose exact decimals as strings and retain the catalog policy tag", async t => {
  const queries = ["numeric", "real", "double precision"].map(type => ({
    query_id: type.replace(" ", "_"), schema: "public", table: "prices", available: true,
    columns: [{ name: "price", type, available: true }], filters: ["price"],
  }));
  const reads = [], writes = [];
  const page = await sourcesPage(t, (request, path) => {
    if (path === sources + "/inventory_db/catalog") {
      reads.push(request);
      if (reads.length === 2) return { status: 412, json: { code: "PRECONDITION_FAILED" } };
      if (reads.length === 3) return { status: 413, json: {
        code: "CATALOG_TOO_LARGE", message: "请减少单个来源的查询数量或调整响应上限。",
      } };
      return { json: { queries, source_etag: '"db-v1"', max_rows: 5, timeout_ms: 1500 } };
    }
    if (path === api && request.method() === "POST") {
      writes.push(request);
      return { status: 412, json: { message: "查询已变化，请核对来源。" } };
    }
  });
  await page.getByRole("button", { name: "查询目录" }).click();
  await page.locator("#queries button").waitFor();
  assert.equal(await page.locator("#queries .warning").count(), 2);
  await page.fill("#catalog-group", "inventory");
  await page.click("#queries button");
  const draft = JSON.parse(await page.inputValue("#config"));
  assert.equal(draft.input_schema.properties.price.type, "string");
  assert.match(draft.input_schema.properties.price.description, /十进制字符串/);
  await page.click("#editor button[type=submit]");
  await page.locator("#editor .error").filter({ hasText: "已变化" }).waitFor();
  assert.equal(writes[0].headers()["if-source-match"], '"db-v1"');
  await page.click("#editor [data-close]");
  await page.click("#catalog-refresh");
  await page.locator("#catalog .error").filter({ hasText: "刷新来源列表" }).waitFor();
  assert.equal(await page.locator("#queries button").count(), 0);
  await page.click("#catalog-refresh");
  await page.locator("#catalog .error").filter({ hasText: "减少单个来源" }).waitFor();
  assert.equal(reads.length, 3);
  for (const read of reads) {
    assert.equal(read.headers()["if-source-match"], '"db-v1"');
    assert.equal(new URL(read.url()).search, "");
  }
});

test("a changed database policy requires reviewing its current table and columns before a full save", async t => {
  const changes = [], dialogs = [];
  const config = {
    kind: "database", group_name: "test", source_key: "inventory_db", enabled: false,
    target: { query_id: "prices", params: { price: "price" }, max_rows: 2 },
  };
  const item = { name: "lookup", ...config, policy_changed: true, etag: '"tool"', source_etag: '"db-v2"' };
  const page = await consolePage(t, (request, path) => {
    if (path === api) return { json: { items: [item], next_cursor: null } };
    if (path === toolPath("lookup") && request.method() === "GET") {
      return { headers: { ETag: item.etag }, json: {
        name: "lookup", config, source_etag: item.source_etag, source_endpoint_ref: "env:INVENTORY_DSN",
        policy_changed: true, database_query: {
          query_id: "prices", schema: "store", table: "new_prices",
          columns: ["item_id", "price"], filters: ["price"], max_rows: 7, timeout_ms: 900,
        },
      } };
    }
    if (request.method() === "PUT") {
      changes.push(request);
      return { json: { name: "lookup", config: request.postDataJSON() } };
    }
  });
  page.on("dialog", dialog => {
    dialogs.push(dialog.message());
    return dialogs.length === 1 ? dialog.dismiss() : dialog.accept();
  });
  assert.equal(await page.getByRole("button", { name: "启用", exact: true }).count(), 0);
  await page.getByText("查询范围待确认", { exact: false }).waitFor();
  await page.click("tbody .name");
  await page.locator("#impact").waitFor();
  assert.match(await page.innerText("#impact"), /store.new_prices/);
  await page.click("#mode-json");
  await page.fill("#config", JSON.stringify({ ...config, enabled: true }));
  await page.click("#editor button[type=submit]");
  await page.locator("#editor:not([aria-busy])").waitFor();
  assert.match(dialogs[0], /store\.new_prices\n结果列 item_id、price\n筛选列 price\n部署上限 7 行.*900 ms/);
  assert.equal(changes.length, 0);
  await page.click("#editor button[type=submit]");
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.equal(changes.length, 1);
  assert.equal(changes[0].headers()["if-source-match"], '"db-v2"');
  assert.equal(changes[0].headers()["if-match"], '"tool"');
});

test("manually entered HTTP and database tools require explicit target confirmation", async t => {
  const writes = [], dialogs = [];
  const page = await sourcesPage(t, (request, path) => {
    const source = available.find(item => path === sources + "/" + item.source_key);
    if (source) return { headers: { ETag: source.etag }, json: source };
    if (path === sources + "/inventory_db/catalog") {
      return { json: { source_etag: '"db-v1"', max_rows: 10, timeout_ms: 5000, queries: [{
        query_id: "inventory_by_sku", schema: "store", table: "available", available: true,
        columns: [{ name: "sku", type: "text", available: true }], filters: ["sku"],
      }] } };
    }
    if (path === api && request.method() === "POST") {
      writes.push(request);
      const body = request.postDataJSON();
      return { status: 201, json: { id: toolId(body.name), ...body } };
    }
  });
  page.on("dialog", dialog => {
    dialogs.push(dialog.message());
    return dialog.accept();
  });
  await page.click("nav [data-resource=tools]");
  await page.getByText("新增工具", { exact: true }).waitFor();
  for (const label of ["HTTP API", "PostgreSQL 只读查询"]) {
    await page.click("#add");
    await page.selectOption("#preset", { label });
    await page.click("#editor button[type=submit]");
    await page.locator("#editor").waitFor({ state: "hidden" });
  }
  assert.match(dialogs[0], /orders_api.*env:ORDERS_URL/);
  assert.match(dialogs[1], /store\.available/);
  assert.deepEqual(writes.map(req => req.headers()["if-source-match"]), ['"orders-v1"', '"db-v1"']);
});

test("managed sources show the server ID without legacy edit or discovery controls", async t => {
  const source = { source_key: "managed", server_id: "61a87d9b-a1b2-4974-82b4-895bfc582a13",
    kind: "mcp", source_etag: '"server"' };
  const page = await consolePage(t, (request, path) => {
    if (path === "/admin/v1/mcp-servers") {
      return { json: { items: [{ id: source.server_id, name: "market", enabled: true }], next_cursor: null } };
    }
    if (path === api || path === sources) {
      return { json: { items: path === sources ? [source, ...available] : [], next_cursor: null } };
    }
  });
  await page.click("nav [data-resource=sources]");
  const row = page.locator("tr").filter({ hasText: source.server_id });
  await row.waitFor();
  assert.deepEqual(await row.locator("button").allTextContents(), ["查看工具", "管理服务器"]);
  await page.click("#add");
  assert.equal(await page.locator('#preset option[value="mcp"]').count(), 0);
});
