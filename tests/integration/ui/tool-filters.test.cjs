const { test } = require("node:test");
const assert = require("node:assert/strict");
const { api, sources, consolePage } = require("./helpers.cjs");

const groups = "/admin/v1/groups", servers = "/admin/v1/mcp-servers";
const list = (items, next_cursor = null) => ({ json: { items, next_cursor } });
const group = (group_name, enabled = true) => ({ group_name, config: { enabled } });
const managed = { source_key: "mcp_abc123", server_id: "srv", kind: "mcp" };
const tool = { name: "daily", group_name: "quotes", kind: "mcp", enabled: true };
const idle = page => page.locator("#console:not([aria-busy])").waitFor();
const labels = (page, selector) => page.locator(selector + " option").allTextContents();

test("menus use all registry pages and send source keys with the other filters", async t => {
  const queries = [], reads = [];
  const page = await consolePage(t, (req, path, params) => {
    assert.equal(req.method(), "GET");
    const cursor = params.get("cursor");
    if (path === api) {
      queries.push(Object.fromEntries(params));
      return list([tool], cursor ? null : "tools-next");
    }
    reads.push([path, cursor]);
    if (path === groups) return cursor ? list([group("quotes", false)]) : list([group("docs")], "groups-next");
    if (path === sources) {
      if (cursor && Number(params.get("limit")) > 100) return { status: 413, json: { code: "CATALOG_TOO_LARGE" } };
      return cursor ? list([managed]) : list([{ source_key: "articles", config: { kind: "http" } }], "sources-next");
    }
    if (path === servers) return cursor ? list([{ id: "srv", name: "富途", enabled: true }]) : list([], "names-next");
  });
  await page.locator("#source:not(:disabled)").waitFor();
  assert.deepEqual(await labels(page, "#group"), ["全部分组", "docs", "quotes（已停用）"]);
  assert.deepEqual((await labels(page, "#source")).sort(), ["全部来源", "articles", "富途"].sort());
  assert.deepEqual(reads.filter(([path]) => path === sources).map(x => x[1]), [null, "sources-next", "sources-next"]);
  const loaded = reads.length;
  await page.fill("#search", " 日线 ");
  for (const [id, value] of [["group", "quotes"], ["source", managed.source_key], ["tool-status", "false"]]) {
    await page.selectOption("#" + id, value);
    await idle(page);
  }
  const expected = { q: "日线", group_name: "quotes", source_key: managed.source_key,
    enabled: "false", include_total: "true", limit: "20" };
  assert.deepEqual(queries.at(-1), expected);
  await page.click("#next");
  await idle(page);
  assert.deepEqual(queries.at(-1), { ...expected, cursor: "tools-next" });
  await page.selectOption("#source", "articles");
  await idle(page);
  assert.deepEqual(queries.at(-1), { ...expected, source_key: "articles" });
  await page.click("#clear");
  await idle(page);
  assert.deepEqual(queries.at(-1), { include_total: "true", limit: "20" });
  for (const id of ["group", "source", "search", "tool-status"]) assert.equal(await page.inputValue("#" + id), "");
  assert.equal(reads.length, loaded);
});

test("view-tools links restore the selected group or managed server and refresh updates its label", async t => {
  let serverName = "Market", filter;
  const page = await consolePage(t, (req, path, params) => {
    if (path === api) {
      filter = Object.fromEntries(params);
      return list([]);
    }
    if (path === groups) return list([group("quotes")]);
    if (path === sources) return list([managed]);
    if (path === servers) return list([{ id: "srv", name: serverName, enabled: true }]);
  });
  for (const [tab, key, id, value] of [
    ["groups", "group_name", "group", "quotes"], ["sources", "source_key", "source", managed.source_key],
  ]) {
    await page.click("nav [data-resource=" + tab + "]");
    await page.getByRole("button", { name: "查看工具" }).click();
    await page.locator("#filters:not([hidden]) #" + id + ":enabled").waitFor();
    assert.equal(await page.inputValue("#" + id), value);
    assert.equal(filter[key], value);
    assert.equal(await page.inputValue(id === "group" ? "#source" : "#group"), "");
  }
  assert.equal(await page.innerText("#source option:checked"), "Market");
  serverName = "行情".repeat(60);
  await page.click("#refresh");
  await page.locator("#source[title='" + serverName + "']").waitFor();
  assert.equal(await page.inputValue("#source"), managed.source_key);
  for (const width of [360, 620, 768, 810, 1280]) {
    await page.setViewportSize({ width, height: 800 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "width " + width);
  }
});

test("filter lists fail independently and a refresh retries without losing the current group", async t => {
  let fail = true;
  const page = await consolePage(t, (req, path) => {
    if (path === api) return list([tool]);
    if (path === groups) return list([group("quotes")]);
    if (path === sources) return fail ? { status: 503, json: { message: "暂不可用" } } :
      list([{ source_key: "articles", config: { kind: "http" } }]);
  });
  await page.locator("#filter-error").filter({ hasText: "来源" }).waitFor();
  assert.equal(await page.innerText("tbody .name"), tool.name);
  await page.selectOption("#group", "quotes");
  await idle(page);
  fail = false;
  await page.click("#refresh");
  await page.locator("#source option[value=articles]").waitFor({ state: "attached" });
  assert.equal(await page.inputValue("#group"), "quotes");
  assert.ok(await page.isHidden("#filter-error"));
});
