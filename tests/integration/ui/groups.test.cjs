const assert = require("node:assert/strict");
const { test } = require("node:test");
const { api, consolePage } = require("./helpers.cjs");

const groups = "/admin/v1/groups";
const click = (page, name) => page.locator("tbody").getByRole("button", { name, exact: true }).click();
const save = page => page.click("#editor button[type=submit]");

test("group editor and shortcut display the members before submission and preserve the reviewed token", async t => {
  const group = { group_name: "orders", config: { enabled: false } };
  const members = [
    { name: "calculator", source_key: null, side_effects: false },
    { name: "create_order", source_key: "orders_api", side_effects: true },
  ];
  const previews = [], writes = [], dialogs = [];
  let token = "old";
  const page = await consolePage(t, (request, path, query) => {
    if (path === api) return { json: { items: [], next_cursor: null } };
    if (path === groups) return { json: { items: [group], next_cursor: null } };
    if (path !== groups + "/orders") return;
    if (request.method() === "GET" && query.get("impact") === "true") {
      previews.push(token);
      return { headers: { ETag: '"v1"' }, json: { ...group, impact_token: token, affected_tools: members } };
    }
    if (request.method() === "PUT") {
      const headers = request.headers();
      writes.push([headers["if-match"], headers["x-impact-token"], request.postDataJSON()]);
      if (headers["x-impact-token"] !== token) return { status: 412, json: { message: "请重新核对" } };
      group.config.enabled = true;
      return { json: group };
    }
  });
  page.on("dialog", dialog => {
    dialogs.push(dialog.message());
    return dialogs.length === 1 ? dialog.dismiss() : dialog.accept();
  });
  await page.click("nav [data-resource=groups]");
  await click(page, "编辑");
  await page.locator("#impact").waitFor();
  assert.match(await page.innerText("#impact"), /calculator.*本地.*无副作用/);
  assert.match(await page.innerText("#impact"), /create_order.*orders_api.*有副作用/);
  assert.equal(await page.isChecked("#enabled"), false);
  await page.check("#enabled");
  await save(page);
  await page.locator("#editor:not([aria-busy])").waitFor();
  assert.match(dialogs[0], /orders.*2 个.*1 个.*副作用/);
  assert.deepEqual(writes, []);
  token = "changed";
  members[1].source_key = "other_api";
  await save(page);
  await page.locator("#editor .error").filter({ hasText: "请重新核对" }).waitFor();
  assert.deepEqual(writes, [['"v1"', "old", { enabled: true }]]);
  assert.deepEqual(previews, ["old"]);
  assert.match(await page.innerText("#impact"), /orders_api/);
  await page.click("#editor [data-close]");

  await click(page, "启用");
  await page.locator("#impact").waitFor();
  assert.equal(await page.isChecked("#enabled"), true);
  assert.match(await page.innerText("#impact"), /create_order.*other_api.*有副作用/);
  assert.equal(writes.length, 1);
  await save(page);
  await page.locator("tbody").getByText("已启用", { exact: true }).waitFor();
  assert.deepEqual(previews, ["old", "changed"]);
  assert.deepEqual(writes[1], ['"v1"', "changed", { enabled: true }]);
});

test("an empty impact list is signed and neither stop action needs an impact read", async t => {
  const group = { group_name: "warehouse", config: { enabled: true } };
  const reads = [], writes = [];
  const page = await consolePage(t, (request, path, query) => {
    if (path === api) return { json: { items: [], next_cursor: null } };
    if (path === groups) return { json: { items: [group], next_cursor: null } };
    if (path !== groups + "/warehouse") return;
    if (request.method() === "GET") {
      const impact = query.get("impact") === "true";
      reads.push(impact);
      if (impact && group.config.enabled) return { status: 413, json: { code: "CATALOG_TOO_LARGE" } };
      const preview = impact ? { affected_tools: [], impact_token: "empty" } : {};
      return { headers: { ETag: '"' + reads.length + '"' }, json: { ...group, ...preview } };
    }
    if (request.method() === "PUT") {
      const headers = request.headers();
      group.config = request.postDataJSON();
      writes.push([headers["if-match"], headers["x-impact-token"], group.config.enabled]);
      return { json: group };
    }
  });
  page.on("dialog", dialog => dialog.accept());
  await page.click("nav [data-resource=groups]");
  await click(page, "停用");
  await page.locator("tbody").getByText("已停用", { exact: true }).waitFor();
  await click(page, "启用");
  await page.locator("#impact").filter({ hasText: "0 个" }).waitFor();
  await save(page);
  await page.locator("tbody").getByText("已启用", { exact: true }).waitFor();
  await click(page, "编辑");
  await page.uncheck("#enabled");
  await save(page);
  await page.locator("tbody").getByText("已停用", { exact: true }).waitFor();
  assert.deepEqual(reads, [false, true, false]);
  assert.deepEqual(writes, [['"1"', undefined, false], ['"2"', "empty", true], ['"3"', undefined, false]]);
});
