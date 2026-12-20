const { test } = require("node:test");
const assert = require("node:assert/strict");
const { api, sources, consolePage, toolId, toolPath } = require("./helpers.cjs");

const save = "#editor button[type=submit]";
const groups = "/admin/v1/groups";
const result = items => ({ json: { items, next_cursor: null } });
const field = (page, label) => page.locator('#visual-fields [aria-label="' + label + '"]');
const pick = (page, name) => page.locator(".edit-field").filter({ hasText: name }).locator("button").click();
const configured = async (page, text) => page.locator("#editor .error").filter({ hasText: text }).waitFor();
const jsonMode = async page => {
  await page.click("#mode-json");
  await page.locator("#config").waitFor();
  return JSON.parse(await page.inputValue("#config"));
};

test("local tool binding stays outside the form and editable JSON, including on group moves", async t => {
  const writes = [];
  const draft = {
    kind: "local", description: "转换日期", group_name: "time", timeout_ms: 1234, enabled: false,
    side_effects: false, target: { handler: "time.convert" }, source_key: null,
    input_schema: { type: "object", properties: { date: { type: "string", format: "date" } }, required: ["date"] },
  };
  const path = toolPath("my_tool");
  const page = await consolePage(t, (req, url, query) => {
    if (url === api) return result([{ name: "my_tool", ...draft }]);
    if (url === path && req.method() === "GET") {
      return { headers: { ETag: '"tool"' }, json: { name: "my_tool", config: draft } };
    }
    if (url === groups && !query.get("cursor")) return { json: { items: [], next_cursor: "next" } };
    if (url === groups && query.get("cursor") === "next") return result([{ group_name: "mygroup", config: { enabled: false } }]);
    if (url === path + "/move-preview") {
      writes.push(req);
      return { json: { from_group: "time", to_group: "mygroup", will_enable: [], move_token: "review" } };
    }
    if (url === path && req.method() === "PUT") {
      writes.push(req);
      return { json: { config: req.postDataJSON() } };
    }
  });
  page.on("dialog", dialog => dialog.accept());
  await page.click("tbody .name");
  await field(page, "工具描述").waitFor();
  assert.equal(await page.inputValue("#kind"), "本地工具");
  assert.equal(await page.locator("#key").isEditable(), false);
  assert.equal(await page.isVisible("#presets"), false);
  assert.equal(await field(page, "处理器标识").count(), 0);
  assert.doesNotMatch(await page.innerText("#editor"), /选择处理器|time\.convert/);
  assert.match(await page.innerText(".fixed-field"), /date/);
  await pick(page, "所属分组");
  await page.click("#pick-next");
  await page.click("#choices button");
  await field(page, "启用工具").check();
  const editable = await jsonMode(page);
  for (const key of ["kind", "target", "source_key"]) assert.equal(Object.hasOwn(editable, key), false);
  for (const extra of [{ kind: "http" }, { target: { handler: "math.calculate" } }, { source_key: "other" }]) {
    await page.fill("#config", JSON.stringify({ ...editable, ...extra }));
    await page.click("#mode-form");
    await configured(page, "绑定已固定");
    await page.click(save);
    await configured(page, "绑定已固定");
    assert.equal(writes.length, 0);
  }
  await page.fill("#config", JSON.stringify({ ...editable, description: "新说明" }));
  await page.click("#mode-form");
  await field(page, "超时时间").fill("2222");
  await jsonMode(page);
  await page.click(save);
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.equal(writes.length, 2);
  for (const request of writes) {
    assert.equal(request.headers()["if-match"], '"tool"');
    assert.deepEqual(request.postDataJSON(), {
      ...draft, enabled: true, group_name: "mygroup", description: "新说明", timeout_ms: 2222,
    });
  }
  assert.equal(writes[1].headers()["x-move-token"], "review");
  await page.click("#add");
  assert.equal((await jsonMode(page)).kind, "http");
});

test("descriptions and constraints are visible on both local schemas with nested return fields", async t => {
  const config = {
    kind: "local", description: "查询", group_name: "test", timeout_ms: 1000, enabled: false, side_effects: false,
    target: { handler: "test.lookup" }, source_key: null,
    input_schema: { type: "object", properties: {
      limit: { type: "integer", minimum: 1, maximum: 5, default: 2, description: "最多返回几条" },
    } },
    output_schema: { type: "object", required: ["items"], properties: {
      items: { type: "array", description: "匹配的记录", items: {
        type: "object", properties: { id: { type: "string", description: "记录标识" } },
      } },
      cursor: { type: ["string", "null"], description: "下一页游标" },
    } },
  };
  const page = await consolePage(t, (req, path) => {
    if (path === api) return result([{ name: "lookup", ...config }]);
    if (path === toolPath("lookup")) return { headers: { ETag: '"tag"' }, json: { name: "lookup", config } };
  });
  await page.click("tbody .name");
  const input = page.locator('[data-schema="input"]');
  const output = page.locator('[data-schema="output"]');
  assert.match(await input.innerText(), /最多返回几条/);
  assert.match(await input.innerText(), /默认 2 · 最小 1 · 最大 5/);
  assert.match(await output.innerText(), /result\.isError/);
  assert.match(await output.locator(".fixed-field").first().innerText(), /必返\s+匹配的记录/);
  assert.match(await output.locator(".fixed-field").last().innerText(), /可选\s+下一页游标/);
  await output.locator("summary").click();
  assert.match(await output.innerText(), /记录标识/);
  await page.setViewportSize({ width: 375, height: 812 });
  assert.equal(await page.locator("#edit-body").evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await output.getByRole("button", { name: "编辑返回校验" }).click();
  await output.getByLabel("字段描述").first().fill("列表");
  const draft = await jsonMode(page);
  config.output_schema.properties.items.description = "列表";
  assert.deepEqual(draft.input_schema, config.input_schema);
  assert.deepEqual(draft.output_schema, config.output_schema);
});

test("manual creation offers only external tools and blocks local JSON", async t => {
  const page = await consolePage(t, (req, path) => {
    if (path === api) return result([]);
  });
  await page.click("#add");
  assert.equal(await page.inputValue("#preset"), "http");
  assert.deepEqual(await page.locator("#preset option").allTextContents(), ["HTTP API", "远程 MCP", "PostgreSQL 只读查询"]);
  await page.click("#mode-json");
  await page.fill("#config", '{"kind":"local","target":{"handler":"math.calculate"}}');
  for (const action of ["#mode-form", save]) {
    await page.click(action);
    await configured(page, "本地工具由代码登记");
    assert.ok(await page.isVisible("#config"));
  }
});

test("HTTP form edits mapping rows and response fields, validates aliases and switches modes losslessly", async t => {
  const page = await consolePage(t, (req, path) => {
    if (path === api) return result([]);
    if (path === sources) return result([
      { source_key: "wrong", config: { kind: "mcp", endpoint_ref: "env:MCP_REMOTE" } },
      { source_key: "orders", config: { kind: "http", endpoint_ref: "env:URL" } },
    ]);
  });
  await page.click("#add");
  await page.selectOption("#preset", "http");
  await pick(page, "工具来源");
  assert.equal(await page.locator("#choices button").first().isDisabled(), true);
  await page.locator("#choices button").last().click();
  await field(page, "请求路径").fill("/orders/{id}");
  await page.click("#mode-json");
  await configured(page, "一一对应");
  await field(page, "上游字段").first().fill("id");
  await field(page, "请求方法").selectOption("POST");
  await page.click(".edit-section:has(.http-rows) .add-row");
  await field(page, "参数位置").last().selectOption("body");
  await field(page, "上游字段").last().fill("language");
  await field(page, "工具入参").last().fill("lang");
  await field(page, "请求体必填").last().check();
  await field(page, "始终发送请求体").uncheck();
  await field(page, "保留的响应字段").fill("status，name");
  await field(page, "允许空响应的状态码").fill("201, 202");
  const output = page.locator('[data-schema="output"]');
  await output.locator(".add-row").click();
  await output.locator('[aria-label="字段名"]').fill("amount");
  await output.locator('[aria-label="必返"]').check();
  await output.getByLabel("字段描述").fill("订单金额");
  await page.locator('[data-schema="input"]').getByLabel("字段描述").first().fill("订单编号");
  const config = await jsonMode(page);
  assert.equal(config.input_schema.properties.order_id.description, "订单编号");
  assert.equal(config.source_key, "orders");
  assert.deepEqual(config.target, {
    method: "POST", path: "/orders/{id}", path_params: { id: "order_id" }, query: { lang: "lang" },
    headers: { "X-Locale": "lang" }, response_fields: ["status", "name"], empty_response_statuses: [201, 202],
    body: { language: "lang" }, body_required: false, required_body_fields: ["language"],
  });
  assert.deepEqual(config.output_schema, { type: "object", properties: {
    amount: { type: "string", description: "订单金额" },
  }, required: ["amount"] });
  await page.click("#mode-form");
  await page.locator(".http-rows .remove-row").last().click();
  const edited = await jsonMode(page);
  assert.deepEqual(edited.target.body, {});
  assert.equal("body_required" in edited.target, false);
  assert.equal("required_body_fields" in edited.target, false);
  assert.deepEqual(edited.output_schema, config.output_schema);
});

test("editing just the description never rewrites advanced schemas, long decimals or special property names", async t => {
  const writes = [];
  const schema = '{"type":"object","properties":{"__proto__":{"type":"number","minimum":0.12345678901234567890100},'
    + '"n":{"type":"integer","default":9007199254740993},"text":{"type":"string","description":"one\\ntwo"}},"required":["n","__proto__"]}';
  const config = '{"kind":"mcp","source_key":"qa","group_name":"test","description":"Before","enabled":false,'
    + '"side_effects":false,"timeout_ms":2000,"target":{"remote_name":"read"},"input_schema":' + schema
    + ',"output_schema":{"type":"object","$defs":{"money":{"type":"string"}},"properties":{"v":{"$ref":"#/$defs/money"}}}}';
  const page = await consolePage(t, (req, path) => {
    if (path === api) return result([{ name: "ask", group_name: "test", kind: "mcp", description: "Before" }]);
    if (path === toolPath("ask")) {
      if (req.method() === "PUT") {
        writes.push(req);
        return { json: { config: req.postDataJSON() } };
      }
      return { headers: { ETag: '"tool"' }, contentType: "application/json",
        body: '{"id":"' + toolId("ask") + '","name":"ask","config":' + config + ',"source_etag":"\\"source\\""}' };
    }
  });
  await page.click("tbody .name");
  await field(page, "工具描述").fill("After");
  await jsonMode(page);
  const text = await page.inputValue("#config");
  assert.match(text, /0\.12345678901234567890100/);
  assert.match(text, /9007199254740993/);
  await page.fill("#config", '{"kind":"local","kind":"mcp"}');
  await page.click("#mode-form");
  await configured(page, "重复");
  assert.ok(await page.isVisible("#config"));
  await page.fill("#config", text);
  await page.click("#mode-form");
  await field(page, "超时时间").fill("300001");
  await page.click(save);
  await configured(page, "300000");
  assert.equal(writes.length, 0);
  await field(page, "超时时间").fill("2000");
  await page.click(save);
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.equal(writes[0].headers()["if-match"], '"tool"');
  assert.equal(writes[0].headers()["if-source-match"], '"source"');
  assert.equal(writes[0].postData().replace(/\s/g, ""), config.replace("Before", "After"));
});

test("source form validates environment references and respects the reviewed impact token", async t => {
  const source = { source_key: "old", config: { kind: "http", endpoint_ref: "env:OLD_URL", secret_ref: "env:OLD_KEY", options: { binding_mode: "shared" } } };
  const writes = [], dialogs = [];
  const page = await consolePage(t, (req, path) => {
    if (path === api) return result([]);
    if (path === sources) return result([source]);
    if (path === sources + "/old") {
      if (req.method() === "PUT") {
        writes.push(req);
        return { json: source };
      }
      return { headers: { ETag: '"original"' }, json: { ...source, impact_token: "reviewed", affected_tools: ["lookup"] } };
    }
  });
  page.on("dialog", dialog => { dialogs.push(dialog.message()); return dialog.accept(); });
  await page.click("nav [data-resource=sources]");
  await page.click("tbody .name");
  assert.equal(await field(page, "服务地址变量").inputValue(), "OLD_URL");
  await field(page, "服务地址变量").fill("http://example.com");
  await page.click(save);
  await configured(page, "变量名");
  assert.equal(writes.length, 0);
  await field(page, "服务地址变量").fill("NEW_URL");
  await field(page, "令牌变量").fill("");
  await page.click(save);
  await page.locator("#notice").filter({ hasText: "已保存" }).waitFor();
  assert.match(dialogs[0], /1 个已启用工具/);
  assert.equal(writes[0].headers()["x-impact-token"], "reviewed");
  assert.equal(writes[0].headers()["if-match"], '"original"');
  assert.deepEqual(writes[0].postDataJSON(), { ...source.config, endpoint_ref: "env:NEW_URL", secret_ref: null });
});

test("database filters must match arguments, duplicate names fail before any write and dirty templates can be kept", async t => {
  const page = await consolePage(t, (_, path) => path === api && result([]));
  await page.setViewportSize({ width: 375, height: 745 });
  await page.click("#add");
  await page.selectOption("#preset", "database");
  await field(page, "最大行数").fill("8");
  await field(page, "工具入参").fill("code");
  await page.click(save);
  await configured(page, "筛选列");
  await field(page, "字段名").fill("code");
  await page.click('[data-schema="input"] .add-row');
  await field(page, "字段名").last().fill("code");
  await page.click(save);
  await configured(page, "重复");
  await page.locator('[data-schema="input"] .remove-row').last().click();
  page.once("dialog", dialog => dialog.dismiss());
  await page.selectOption("#preset", "mcp");
  assert.equal(await page.inputValue("#preset"), "database");
  assert.equal(await page.locator("#edit-body").evaluate(node => node.clientWidth >= node.scrollWidth), true);
  const config = await jsonMode(page);
  assert.deepEqual(config.target.params, { sku: "code" });
  assert.equal(config.target.max_rows, 8);
  assert.deepEqual(config.input_schema.required, ["code"]);
  assert.equal(config.side_effects, false);
});
