// Browser regression. All HTTP requests are served from fixtures.
const assert = require("node:assert/strict");
const { after, before } = require("node:test");
const { join } = require("node:path");
const { chromium } = require("playwright-core");

const origin = "http://127.0.0.1";
const { randomUUID } = require("node:crypto");
const api = "/admin/v1/tools";
const ids = new Map();
function toolId(name) {
  if (!ids.has(name)) ids.set(name, randomUUID());
  return ids.get(name);
}
const toolPath = name => api + "/" + toolId(name);
const sources = "/admin/v1/sources";
let browser;
before(async () => { browser = await chromium.launch({ executablePath: process.env.CHROME_PATH }); });
after(async () => { await browser?.close(); });

async function consolePage(t, dispatch, gatewayBase = origin) {
  const admin = new URL(gatewayBase + "/admin/");
  const page = await browser.newPage();
  const errors = [];
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  page.setDefaultTimeout(5000);
  page.on("pageerror", e => errors.push(e.message));
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== admin.origin || !url.pathname.startsWith(admin.pathname)) return route.abort();
    // Match the proxy's public prefix and dispatch the path seen by the gateway.
    url.pathname = "/admin/" + url.pathname.slice(admin.pathname.length);
    if (url.pathname.startsWith("/admin/v1/")) {
      const response = dispatch(request, url.pathname, url.searchParams);
      if (response?.json && request.method() === "GET") {
        // Supply registry identities for shared list and detail fixtures.
        if (url.pathname === api) {
          for (const row of response.json.items || []) row.id ??= toolId(row.name);
        } else if (url.pathname.startsWith(api + "/") && response.json.name) {
          response.json.id ??= toolId(response.json.name);
        }
      }
      if (response) return route.fulfill(response);
      // Tests that don't register a filter catalog start with empty choices.
      if (request.method() === "GET" && ["/admin/v1/groups", sources].includes(url.pathname)
          && url.search === "?limit=200") {
        return route.fulfill({ json: { items: [], next_cursor: null } });
      }
      errors.push("Unexpected request " + request.method() + " " + url.pathname);
      return route.abort();
    }
    const file = url.pathname.slice("/admin/".length) || "index.html";
    if (!["admin.js", "config-json.js", "admin-ui.js", "tool-filters.js", "openapi.js", "catalog.js", "mcp-refresh.js",
      "config-form.js", "tool-test.js", "test-arguments.js", "tool-test.css", "form-fields.js", "form-rows.js", "editor.css",
      "servers.js", "server-connect.js", "server-headers.js", "server-catalog.js", "server-ui.js", "servers.css", "oauth-callback.js",
      "failures.js", "admin.css", "favicon.svg", "index.html"].includes(file)) return route.abort();
    const path = join(__dirname, "../../../src/kora_mcp_server/api/static", file);
    return route.fulfill({ path });
  });
  await page.goto(admin.href);
  await page.fill("#token", "temp-admin");
  await page.click("#signin button");
  await page.locator("#console").waitFor();
  return page;
}

module.exports = { api, sources, consolePage, toolId, toolPath };
