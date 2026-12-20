const assert = require("node:assert/strict");
const { test } = require("node:test");
const { api, consolePage } = require("./helpers.cjs");

test("admin can inspect, filter and refresh recent calls without executing a tool", async t => {
  const row = {
    time: "2026-11-30T01:02:03.400+00:00", method: "tools/call", status: 200, elapsed_ms: 91, timeout_ms: 30000,
    tool: "quote_history", stage_label: "上游工具调用", message: "请求过于频繁。", summary: "<img src=x>",
    cause: "RATE_LIMITED", failure: "UPSTREAM_ERROR", upstream_http: 429, request_id: "a006e919-unique",
  };
  let rows = [row, { ...row, tool: "query", method: "tools/test", request_id: "b002", upstream_http: 200,
    cause: "INVALID_DATE", upstream_code: 0, message: "日期错误。" }];
  const page = await consolePage(t, (req, path) => {
    if (path === api) return { json: { items: [], next_cursor: null } };
    if (path === "/admin/v1/tool-failures" && req.method() === "GET") return { json: { items: rows, limit: 200 } };
  });
  await page.click("#show-failures");
  await page.locator("#failure-list section").first().waitFor();
  const list = page.locator("#failure-list");
  assert.equal(await list.locator("img").count(), 0);
  assert.match(await list.innerText(), /上游 HTTP 429/);
  assert.match(await list.innerText(), /网关 HTTP 200/);
  assert.match(await list.innerText(), /业务码 0/);
  for (const text of ["quote_History", "a006e919", "rate_limited", "429"]) {
    await page.fill("#failure-search", text);
    assert.equal(await list.locator("section").count(), 1);
    assert.match(await list.innerText(), /quote_history/);
  }
  await page.setViewportSize({ width: 390, height: 720 });
  assert.ok(await page.locator("#failure-history").evaluate(d => d.scrollWidth <= d.clientWidth));
  await page.fill("#failure-search", "none");
  assert.match(await list.innerText(), /未找到/);
  await page.click("#failure-close");
  await page.waitForFunction(() => !document.querySelector("#failure-list").children.length);
  await page.click("#show-failures");
  await list.locator("section").first().waitFor();
  assert.equal(await page.inputValue("#failure-search"), "");
  assert.equal(await list.locator("section").count(), 2);
  rows = [];
  await page.click("#failure-refresh");
  await page.getByText("暂无失败记录。").waitFor();
});
