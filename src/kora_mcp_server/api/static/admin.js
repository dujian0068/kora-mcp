import { parseJSON, parseObject } from "./config-json.js";
import { setupToolTest } from "./tool-test.js";
import { setupFailures } from "./failures.js";
import { setupToolFilters } from "./tool-filters.js";
import { setupForm } from "./config-form.js";
import { $, element, button, pageLabel, toolKey, validateKey, readText, sourceLabel, previewExpired } from "./admin-ui.js";
import { setupOpenAPI } from "./openapi.js";
import { setupMCPRefresh } from "./mcp-refresh.js";
import { setupServers } from "./servers.js";
import { setupCatalog, describeQuery, readQuery } from "./catalog.js";

const editor = $("#editor");
const toolTest = setupToolTest({ api, toolConditions });
setupFailures({ api, run });
const toolFilters = setupToolFilters(readPage, chosen => main(() => list("tools", firstPage(), chosen)));
const configForm = setupForm({ run, readPage });
const importer = $("#importer");
const discovery = $("#discovery");
const compareMCP = setupMCPRefresh({ run, api, save, resetDiscovery });
const openSpec = setupOpenAPI({ run, readPage, save });
const openCatalog = setupCatalog({ run, api, openEditor });
const servers = setupServers({ api, readPage, main, showPage, testPublished });

const resources = {
  tools: {
    label: "工具", key: "name",
    headings: ["工具名", "分组", "读写属性", "工具开关", "操作"],
    intro: "Agent 仅能调用已启用的只读工具。写入工具可以管理和启停。",
    help: "工具和分组均启用后，Agent 才能调用只读工具。写入工具暂不支持调用。",
    empty: "先创建分组，再新增工具。已有工具配置也可以通过 YAML 一次导入。",
  },
  groups: {
    label: "分组", key: "group_name", headings: ["分组名", "分组开关", "操作"],
    intro: "停用分组会暂停组内全部工具，并保留每个工具原有的开关状态。",
    help: "停用分组会暂停该组的所有工具。恢复分组前，请核对开关仍开启的工具、来源及副作用。",
    empty: "新增分组后即可将工具归入其中。",
  },
  sources: {
    label: "来源", key: "source_key", headings: ["来源名", "协议", "端点引用", "操作"],
    intro: "登记来源后，可导入 OpenAPI、发现 MCP 工具或浏览只读查询。",
    help: "来源决定工具连接的服务。保存后，引用该来源的工具将使用新配置。",
    empty: "可在这里新增 HTTP 或 PostgreSQL 来源。请在「MCP 服务器」中接入远程 MCP。",
  },
};

const orderInput = {
  type: "object", properties: { order_id: { type: "string" } },
  required: ["order_id"], additionalProperties: false,
};
const basicTool = { enabled: false, timeout_ms: 3000, side_effects: false };
const templates = {
  tools: [
    ["HTTP API", "query_order", {
      ...basicTool, kind: "http", description: "按订单号查询发货状态", group_name: "orders",
      source_key: "orders_api",
      input_schema: { ...orderInput, properties: { ...orderInput.properties, lang: { type: "string" } } },
      target: {
        method: "GET", path: "/orders/{order_id}", path_params: { order_id: "order_id" },
        query: { lang: "lang" }, headers: { "X-Locale": "lang" },
        response_fields: ["order_id", "status", "shipped_at"],
      },
    }],
    ["远程 MCP", "shipping_lookup", {
      ...basicTool, kind: "mcp", description: "查询订单物流", group_name: "orders",
      source_key: "shipping_mcp", input_schema: orderInput, target: { remote_name: "lookup" },
    }],
    ["PostgreSQL 只读查询", "inventory_by_sku", {
      ...basicTool, kind: "database", description: "按 SKU 查询库存", group_name: "inventory",
      source_key: "inventory_db", target: { query_id: "inventory_by_sku", params: { sku: "sku" }, max_rows: 2 },
      input_schema: {
        type: "object", properties: { sku: { type: "string" } }, required: ["sku"], additionalProperties: false,
      },
    }],
  ],
  sources: [
    ["HTTP API", "orders_api", {
      kind: "http", endpoint_ref: "env:ORDERS_URL", secret_ref: "env:ORDERS_TOKEN",
      options: { binding_mode: "shared" },
    }],
    ["PostgreSQL 只读查询", "inventory_db", {
      kind: "database", endpoint_ref: "env:INVENTORY_DSN",
    }],
  ],
};

let token = "";
let current = "tools";
let filters = {};
const firstPage = () => [{ cursor: null, size: Number($("#limit").value) }];
let pages = firstPage();
let nextCursor = null;
let busy = false;

function logout() {
  token = "";
  location.reload();
}

async function api(path, { method = "GET", body, headers = {}, source, signal, timeoutMs } = {}) {
  // Previews must be bound to the endpoint the operator saw in the list,
  // even when retried, paged or regenerated after a rename.
  if (source) {
    if (!source.etag) throw Error("缺少来源 ETag，请刷新来源列表并核对端点引用。");
    headers = { ...headers, "If-Source-Match": source.etag };
  }
  const timeout = AbortSignal.timeout(timeoutMs ?? (path.startsWith("import?") || path === "mcp-oauth/start" ? 70000 : 35000));
  const response = await fetch(new URL("./v1/" + path, import.meta.url), {
    method, credentials: "omit", redirect: "error", cache: "no-store",
    signal: signal ? AbortSignal.any([timeout, signal]) : timeout,
    headers: { Authorization: "Bearer " + token, ...headers }, body,
  });
  if (method === "DELETE" && response.status === 204) return;
  if (method === "PATCH" && response.status === 204 && response.headers.get("etag")) {
    return { data: null, etag: response.headers.get("etag") };
  }
  const data = await response.text().then(parseJSON).catch(() => null);
  if (source && (response.status === 412 || (response.ok && data?.source_etag !== source.etag))) {
    const error = Error("来源或查询范围已变化，请关闭窗口、刷新来源列表并核对端点引用后重新预览。"
      + (data?.request_id ? "  请求 ID " + data.request_id : ""));
    error.status = 412;
    throw error;
  }
  if (!response.ok) {
    if (response.status === 401 && $("#login").hidden) logout();
    const message = data?.message || ("请求失败，HTTP " + response.status);
    const error = Error(message + (data?.request_id ? "  请求 ID " + data.request_id : ""));
    error.status = response.status;
    error.code = data?.code;
    error.itemIndex = data?.item_index;
    throw error;
  }
  if (!data) throw Error("未收到有效的 JSON 响应。");
  return { data, etag: response.headers.get("etag") };
}

// Serialize interactions so a late response cannot populate a different view.
async function run(panel, task) {
  if (busy) return;
  busy = true;
  const problem = panel.querySelector(".error");
  problem.textContent = "";
  $("#notice").textContent = "";
  panel.inert = true;
  panel.setAttribute("aria-busy", "true");
  try {
    await task();
  } catch (error) {
    problem.textContent = error.name === "TimeoutError" || error instanceof TypeError
      ? "未收到完整响应。请检查连接，写入操作请先刷新核实结果。"
      : error.message;
  } finally {
    panel.removeAttribute("aria-busy");
    panel.inert = false;
    busy = false;
  }
}

function main(task) {
  return run($("#console"), task);
}

const pageSizes = Array.from($("#limit").options, option => Number(option.value)).reverse();

// Only read-only previews and listings are safe to retry. Keep the signed cursor,
// filters and request body unchanged when reducing a too-large page.
async function readPage(path, cursor, size, filters = {}, options = {}) {
  const query = new URLSearchParams(filters);
  if (cursor) query.set("cursor", cursor);
  for (;;) {
    query.set("limit", size);
    try {
      const { data } = await api(path + "?" + query, options);
      return { data, size };
    } catch (error) {
      const smaller = pageSizes.find(n => n < size);
      if (error.status !== 413 || error.code !== "CATALOG_TOO_LARGE" || !smaller) throw error;
      size = smaller;
    }
  }
}

function showPage(resource) {
  current = resource;
  if (current !== "tools") toolFilters.hide();
  if (resource === "servers" || location.hash === "#servers") {
    history.replaceState(null, "", location.pathname + (resource === "servers" ? "#servers" : ""));
  }
  $("#resource-list").hidden = resource === "servers";
  $("#server-page").hidden = resource !== "servers";
  $("#upload").hidden = resource === "servers";
  $("#show-failures").hidden = resource !== "tools";
  for (const tab of document.querySelectorAll("nav button")) {
    tab.setAttribute("aria-current", tab.dataset.resource === current ? "page" : "false");
  }
}

async function list(resource = current, history = pages, chosen = filters) {
  if (resource === "servers") return servers.enter();
  const limit = $("#limit");
  const { cursor, size: requested } = history.at(-1);
  const { data, size } = await readPage(resource, cursor, requested, { ...chosen, include_total: true });
  if (history.length > 1 && !data.items.length) {
    return list(resource, history.slice(0, -1), chosen);
  }
  limit.value = String(size);
  if (size < requested) {
    $("#notice").textContent += " 单页数据较大，每页已调整为 " + limit.value + " 条。";
  }
  showPage(resource);
  pages = [...history.slice(0, -1), { cursor, size }];
  filters = chosen;
  nextCursor = data.next_cursor;
  const info = resources[current];
  $("#title").textContent = info.label + "管理";
  $("#intro").textContent = info.intro;
  $("#add span").textContent = "新增" + info.label;
  if (current === "tools") toolFilters.show(filters);
  $("table").dataset.resource = current;
  $("thead tr").replaceChildren(...info.headings.map(heading => element("th", heading)));
  $("tbody").replaceChildren(...data.items.map(renderRow));
  $("#count").textContent = Number.isSafeInteger(data.total)
    ? "共 " + data.total + " 条" : "本页 " + data.items.length + " 条";
  $("#empty").hidden = data.items.length > 0;
  const filtered = Object.keys(filters).length > 0;
  $("#empty strong").textContent = filtered ? "没有匹配的工具" : "暂无" + info.label;
  $("#empty p").textContent = filtered ? "请调整筛选条件，或清空筛选。" : info.empty;
  $("#prev").disabled = pages.length === 1;
  $("#next").disabled = !nextCursor;
  const seen = pages.slice(0, -1).reduce((count, p) => count + p.size, 0);
  $("#page").textContent = pageLabel(pages.length, size, data.total, seen);
}

function renderRow(record) {
  const { headings, key } = resources[current];
  const id = record[key];
  const row = element("tr");
  function cell(...contents) {
    const td = element("td");
    td.dataset.heading = headings[row.children.length];
    td.append(...contents);
    row.append(td);
  }
  const actions = element("div", undefined, "actions");
  const open = testing => main(async () => {
    const key = current === "tools" ? toolKey(record.id) : id;
    const { data, etag } = await readItem(key, current === "groups" && !record.config.enabled);
    if (current === "tools" && (data.id !== key || data.name !== id)) {
      throw Error("工具 ID 或名称与列表不一致，请刷新列表。");
    }
    if (current === "groups" && record.config.enabled !== data.config.enabled) {
      throw Error("开关状态已改变，请刷新列表后重试。");
    }
    openEditor(current, id, data.config, etag, data, testing);
  });
  const edit = () => open(false);
  const managedSource = current === "sources" && record.server_id;
  const name = managedSource ? element("code", id) : button(id, edit, "name");
  if (current === "tools") {
    cell(name, element("p", record.description));
    row.cells[0].append(element("small", record.id));
    if (record.server_id) {
      row.cells[0].append(element("small", "托管 MCP · " + record.remote_name));
      if (record.blocked_reason) row.cells[0].append(element("p", "暂停调用 · " + record.blocked_reason, "warning"));
    }
    if (record.policy_changed) {
      row.firstChild.append(element("p", "查询范围待确认，工具不可用。请编辑后保存。", "warning"));
    }
    cell(element("code", record.group_name, "tag"));
    const mode = record.side_effects === false ? "只读" : record.side_effects === true ? "写入" : "未知";
    cell(element("span", mode, mode === "只读" ? "tag" : "tag warning"));
  } else {
    cell(name);
    const filter = current === "groups" ? { group_name: id } : { source_key: id };
    actions.append(button("查看工具", () => main(() => list("tools", firstPage(), filter))));
  }
  if (managedSource) {
    actions.append(button("管理服务器", () => main(() => servers.enter(record.server_id))));
    cell(element("span", "托管 MCP", "tag"));
    cell(element("code", record.server_id));
    cell(actions);
    return row;
  }
  if (current === "sources") {
    const source = record.config;
    cell(element("span", source.kind === "database" ? "PostgreSQL" : source.kind.toUpperCase(), "tag"));
    cell(element("code", source.endpoint_ref));
    if (source.kind === "mcp") actions.append(button("发现工具", () => openDiscovery(record)));
    if (source.kind === "http") actions.append(button("导入 OpenAPI", () => openSpec(record)));
    if (source.kind === "database") actions.append(button("查询目录", () => openCatalog(record)));
  } else {
    const enabled = current === "tools" ? record.enabled : record.config.enabled;
    cell(element("span", enabled ? "已启用" : "已停用", enabled ? "badge active" : "badge"));
    if (enabled || !record.policy_changed) {
      actions.append(button(enabled ? "停用" : "启用", () => main(() => toggle(id, enabled, record))));
    }
  }
  if (current === "tools") actions.append(button("测试", () => open(true), "link test-action"));
  actions.append(button("编辑", edit));
  if (current === "tools") actions.append(button("删除", () => confirmDeletion(record), "link remove-tool"));
  cell(actions);
  return row;
}

$("#signin").onsubmit = event => {
  event.preventDefault();
  run($("#signin"), async () => {
    token = $("#token").value.trim();
    try {
      await list(location.hash === "#servers" ? "servers" : "tools");
    } catch (error) {
      token = "";
      throw error;
    } finally {
      $("#token").value = "";
    }
    $("#login").hidden = true;
    $("#console").hidden = false;
  });
};
$("#logout").onclick = logout;
for (const tab of document.querySelectorAll("nav button")) {
  tab.onclick = () => main(() => list(tab.dataset.resource, firstPage(), {}));
}
$("#refresh").onclick = () => main(() => {
  if (current === "tools") toolFilters.reload();
  return list();
});
$("#limit").onchange = () => main(() => list(current, firstPage()).finally(() => {
  $("#limit").value = String(pages.at(-1).size);
}));
$("#prev").onclick = () => main(() => list(current, pages.slice(0, -1)));
$("#next").onclick = () => main(() => list(current, [...pages, { cursor: nextCursor, size: pages.at(-1).size }]));
for (const close of document.querySelectorAll("[data-close]")) {
  close.onclick = () => close.closest("dialog").close();
}
for (const dialog of document.querySelectorAll("dialog")) {
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
}

async function readItem(id, groupImpact = false) {
  const preview = current === "sources" || groupImpact;
  const result = await api(current + "/" + validateKey(id) + (preview ? "?impact=true" : ""));
  if (!result.etag) throw Error("缺少 ETag，请检查网关或反向代理配置。");
  if (groupImpact && (!result.data.impact_token || !Array.isArray(result.data.affected_tools))) {
    throw Error("未收到分组影响清单或确认令牌，请刷新列表后重新核对。");
  }
  return result;
}

async function reviewedSource(config, conditions) {
  const key = validateKey(config.source_key);
  const same = key === conditions.source_key;
  let source;
  if (same) {
    if (!conditions.source_etag) throw Error("缺少来源 ETag，请重新打开工具核对来源。");
    source = { source_key: key, etag: conditions.source_etag, config: { endpoint_ref: conditions.source_endpoint_ref } };
  } else {
    const { data, etag } = await api("sources/" + key);
    if (data.server_id) throw Error("请在「MCP 服务器」中发现并发布托管工具。");
    if (!etag || data.source_key !== key || data.config.kind !== config.kind) {
      throw Error("请核对来源协议及 ETag 后重新提交。");
    }
    source = { ...data, etag };
  }
  // Never replace a previously reviewed condition on save. A new destination
  // or changed database policy requires reviewing the actual target first.
  let query;
  if (config.kind === "database") {
    const id = validateKey(config.target?.query_id);
    if (!same || conditions.database_query?.query_id !== id) query = await readQuery(api, source, id);
    else if (conditions.policy_changed) query = conditions.database_query;
  }
  if (!same || query) {
    const lines = ["请核对工具的目标来源", sourceLabel(source)];
    if (source.config.secret_ref) lines.push("凭据引用 " + source.config.secret_ref);
    if (query) lines.push(describeQuery(query));
    lines.push(config.enabled ? "确认保存并启用？" : "确认保存为停用状态？");
    if (!confirm(lines.join("\n"))) return null;
  }
  return source.etag;
}

async function save(resource, id, body, etag, conditions = {}) {
  const config = parseObject(body);
  const extra = {};
  if (resource === "tools" && !etag && conditions.source_etag && config.source_key !== conditions.source_key) {
    throw Error("来源已变更，请从目标来源重新预览并确认。");
  }
  if (resource === "tools" && ["http", "mcp", "database"].includes(config.kind)) {
    const sourceTag = await reviewedSource(config, conditions);
    if (!sourceTag) return false;
    extra["If-Source-Match"] = sourceTag;
  }
  if (resource === "sources" && etag) {
    const names = conditions.affected_tools || [];
    if (names.length && !confirm("确认将新的来源配置应用于以上 " + names.length + " 个已启用工具？")) {
      return false;
    }
    extra["X-Impact-Token"] = conditions.impact_token;
  }
  if (resource === "groups" && etag && config.enabled && !conditions.config.enabled) {
    const members = conditions.affected_tools;
    if (!conditions.impact_token || !members) throw Error("请重新打开分组核对影响清单。");
    const effects = members.filter(item => item.side_effects).length;
    if (!confirm("确认启用分组 " + id + "？组内有 " + members.length + " 个工具开关仍开启，其中 "
      + effects + " 个声明了副作用。")) return false;
    // Even an empty preview must expire when a member is added before saving.
    extra["X-Impact-Token"] = conditions.impact_token;
  }
  if (resource === "tools" && !etag) {
    // Keep schema literals exact. The editor already validated the raw JSON.
    const payload = '{"name":' + JSON.stringify(validateKey(id)) + ',"config":' + body + '}';
    return api("tools", { method: "POST", body: payload, headers: { "Content-Type": "application/json", ...extra } });
  }
  const path = resource + "/" + (resource === "tools" ? toolKey(conditions.id) : validateKey(id));
  const headers = {
    "Content-Type": "application/json",
    ...extra, ...(etag ? { "If-Match": etag } : { "If-None-Match": "*" }),
  };
  if (resource === "tools" && etag && config.group_name !== conditions.group_name) {
    const { data } = await api(path + "/move-preview", { method: "POST", body, headers });
    const state = on => on ? "（启用）" : "（停用）";
    const move = data.from_group + state(data.from_enabled) + " → " + data.to_group + state(data.to_enabled);
    const effect = data.will_enable.length ? "\n保存后将恢复对外可见：" + data.will_enable.join("、") : "";
    if (!confirm("确认移动工具 " + id + "？\n" + move + effect)) return false;
    headers["X-Move-Token"] = data.move_token;
  }
  return api(path, { method: "PUT", body, headers });
}

async function refreshAfterWrite(message) {
  $("#notice").textContent = message;
  try {
    await list();
  } catch {
    $("#console .error").textContent = "写入成功，但列表刷新失败，请手动刷新。";
  }
}

function toolConditions(record) {
  const { kind, etag, source_etag } = record;
  if (!etag || !kind || (kind !== "local" && !source_etag)) {
    throw Error("缺少工具或来源的写入条件，请刷新列表并核对配置后再操作。");
  }
  const headers = { "If-Match": etag };
  if (source_etag) headers["If-Source-Match"] = source_etag;
  return headers;
}

function confirmDeletion(record) {
  const dialog = $("#delete-tool");
  dialog.querySelector(".error").textContent = "";
  $("#delete-name").textContent = record.name;
  $("#delete-detail").textContent = record.group_name + " · " + (record.enabled ? "已启用" : "已停用") + " · " + record.id;
  $("#delete-scope").textContent = record.server_id
    ? "仅删除网关中的工具。服务器和授权保留，上游仍提供的工具可以重新发布。"
    : "仅删除网关登记，保留分组、来源和处理器。若启动配置仍包含该工具，重启后可能重新登记。";
  dialog.querySelector("form").onsubmit = event => {
    event.preventDefault();
    run(dialog, async () => {
      await api("tools/" + toolKey(record.id), { method: "DELETE", headers: toolConditions(record) });
      dialog.close();
      await refreshAfterWrite("已删除工具 " + record.name);
    });
  };
  dialog.showModal();
}

async function toggle(id, enabled, record) {
  const verb = enabled ? "停用" : "启用";
  const body = JSON.stringify({ enabled: !enabled });
  if (current === "tools") {
    // Only authorize the definition and source that were in the displayed list.
    // Re-reading an ETag here could silently approve someone else's edit.
    const headers = { "Content-Type": "application/json", ...toolConditions(record) };
    try {
      await api("tools/" + toolKey(record.id), { method: "PATCH", body, headers });
    } catch (error) {
      if (error.status === 412 || error.status === 428) {
        throw Error("工具或来源可能已变更，请刷新列表并核对最新配置后再操作。" + error.message);
      }
      throw error;
    }
  } else {
    const { data, etag } = await readItem(id, !enabled);
    if (data.config.enabled !== enabled) throw Error("开关状态已改变，请刷新列表后重试。");
    if (!enabled) {
      // The editor can display the complete scrollable list, even for large groups.
      openEditor(current, id, data.config, etag, data);
      $("#enabled").checked = true;
      return;
    }
    if (!confirm("确认停用分组 " + id + "？此操作会暂停组内所有工具。")) return;
    await save(current, id, body, etag, data);
  }
  await refreshAfterWrite("已" + verb + " " + id);
}
let editing;
function applyTemplate() {
  const [_, name, config] = templates[editing.resource][$("#preset").selectedIndex];
  $("#key").value = name;
  editing.preset = $("#preset").selectedIndex;
  editing.dirty = false;
  configForm.reset(editing, config);
}

async function testPublished(item) {
  const published = item.published;
  const { data, etag } = await api("tools/" + toolKey(published.tool_id));
  if (data.id !== published.tool_id || data.name !== published.name || data.server_id !== item.server_id ||
      data.remote_name !== item.remote_name || !etag || etag !== published.tool_etag || data.source_etag !== item.source_etag) {
    throw Error("发布定义或服务器已变化，请刷新工具列表后再测试。");
  }
  openEditor("tools", data.name, data.config, etag, data, true);
}

function openEditor(resource, key = "", config, etag, conditions = {}, testing = false) {
  editing = { resource, etag, conditions: {
    ...conditions, source_key: config?.source_key, group_name: config?.group_name,
  } };
  const affected = conditions.affected_tools || [];
  $("#impact").hidden = resource !== "sources" || !affected.length;
  $("#impact").textContent = resource === "sources" && affected.length
    ? "此变更影响 " + affected.length + " 个已启用工具（含停用分组内的工具） " + affected.join("、") : "";
  if (resource === "tools" && conditions.source_endpoint_ref) {
    const summary = ["当前来源 " + config.source_key + " · " + conditions.source_endpoint_ref];
    if (conditions.policy_changed) summary.push("查询范围待确认。请核对最新配置后重新保存。");
    if (conditions.database_query) summary.push(describeQuery(conditions.database_query));
    $("#impact").textContent = summary.join("\n");
    $("#impact").hidden = false;
  }
  const group = resource === "groups";
  if (group && conditions.impact_token) {
    const lines = affected.map(item => item.name + " · " + (item.source_key ? "来源 " + item.source_key : "本地")
      + " · " + (item.side_effects ? "有副作用" : "无副作用"));
    $("#impact").textContent = ["组内开关仍开启的工具共 " + affected.length + " 个", ...lines].join("\n");
    $("#impact").scrollTop = 0;
    $("#impact").hidden = false;
  }
  const template = !config && !group;
  const info = resources[resource];
  $("#edit-title").textContent = (etag ? "编辑" : "新增") + info.label;
  $("#key-label").textContent = info.label + "名";
  let help = info.help;
  if (template) help = resource === "tools"
    ? "请选择接入类型并修改示例。本地工具随代码登记，无需在这里添加。"
    : "已填写示例。选择类型后，请核对名称和配置再保存。";
  if (config?.kind === "local") help = "本地工具由网关直接执行。可在这里调整分组、描述、超时和启停状态。";
  if (resource === "tools" && etag && config?.side_effects !== false) {
    help = "此工具可编辑和启停。Agent 只能调用明确为只读的工具。";
  }
  if (conditions.server_id) help = "可编辑分组、超时和开关。取消勾选「跟随服务器超时」后，工具按单独设置的时间执行。";
  $("#edit-help").textContent = help;
  $("#key").value = key;
  $("#key").readOnly = Boolean(etag);
  $("#enabled").checked = config?.enabled ?? false;
  $("#group-switch").hidden = !group;
  $("#presets").hidden = !template;
  if (template) {
    $("#preset-label").textContent = resource === "tools" ? "工具类型" : "来源类型";
    $("#preset").replaceChildren(...templates[resource].map(([label, , value]) => new Option(label, value.kind)));
    applyTemplate();
  } else configForm.reset(editing, config);
  editing.viewOnly = testing && current === "servers";
  $("#edit-form button[type=submit]").hidden = editing.viewOnly;
  $("#edit-form [data-close]").textContent = editing.viewOnly ? "返回" : "取消";
  if (editing.viewOnly) {
    $("#edit-title").textContent = "工具详情";
    $("#edit-help").textContent = "当前已发布的定义。需要修改时，请在工具管理中编辑。";
    $("#edit-modes").hidden = true;
    for (const input of document.querySelectorAll("#visual-fields :is(input,button,textarea,select)")) input.disabled = true;
  }
  $("#editor .error").textContent = "";
  editor.showModal();
  toolTest.attach(resource === "tools" && etag && conditions.id ? { ...conditions, config, etag } : null, testing);
}

$("#add").onclick = () => current === "servers" ? servers.connect("futu") : openEditor(current);
$("#edit-body").addEventListener("input", event => {
  if (event.target !== $("#preset")) editing.dirty = true;
});
$("#preset").onchange = () => {
  if (editing.dirty && !confirm("切换类型将重新加载示例，放弃当前填写的内容。继续？")) {
    $("#preset").selectedIndex = editing.preset;
    return;
  }
  applyTemplate();
};
$("#format").onclick = () => run(editor, () => { $("#config").value = JSON.stringify(parseObject($("#config").value), null, 2); });
$("#editor form").onsubmit = event => {
  event.preventDefault();
  if (editing.viewOnly) return;
  run(editor, async () => {
    const { resource, etag } = editing;
    const id = $("#key").value.trim();
    let body;
    if (resource === "groups") {
      body = JSON.stringify({ enabled: $("#enabled").checked });
    } else {
      body = configForm.body();
    }
    const candidate = editing.conditions.candidate;
    if (candidate?.item.status === "conflict" && id === candidate.item.name) {
      throw Error("公开名称冲突，请修改工具名后再登记。");
    }
    const saved = await save(resource, id, body, etag, editing.conditions);
    if (!saved) return;
    editor.close();
    if (editing.conditions.onSaved) {
      editing.conditions.onSaved(saved.data);
    } else if (candidate) {
      $("#discovery [role=status]").textContent = "已登记工具 " + id;
      const { item, row } = candidate;
      const { name, config } = saved.data;
      if (name === id && config.kind === "mcp" && config.source_key === item.config.source_key
          && config.target.remote_name === item.config.target.remote_name) {
        row.querySelector("button").replaceWith(element("span", name === item.name ? "已登记" : "已登记为 " + name, "tag"));
      }
    } else {
      await refreshAfterWrite("已保存" + resources[resource].label + " " + id);
    }
  });
};

let pendingImport;
function resetPreview() {
  pendingImport = null;
  $("#preview").textContent = "";
  $("#importer .error").textContent = "";
  $("#import").textContent = "预览变更";
  $("#import").disabled = false;
}

$("#upload").onclick = () => {
  $("#importer form").reset();
  resetPreview();
  importer.showModal();
};
$("#file").onchange = () => run(importer, async () => {
  resetPreview();
  const file = $("#file").files[0];
  if (!file) return;
  $("#yaml").value = "";
  $("#yaml").value = await readText(file);
});
$("#yaml").oninput = resetPreview;
$("#update").onchange = resetPreview;
$("#importer form").onsubmit = event => {
  event.preventDefault();
  run(importer, async () => {
    const body = $("#yaml").value;
    const update = $("#update").checked;
    const preview = pendingImport?.body !== body || pendingImport.update !== update;
    const query = new URLSearchParams({ dry_run: preview, update });
    const headers = { "Content-Type": "application/yaml" };
    if (!preview) headers["X-Preview-Token"] = pendingImport.token;
    resetPreview();
    const { data } = await api("import?" + query, {
      method: "POST", body, headers,
    });
    const counts = "新增 " + data.created + " 项，更新 " + data.updated + " 项，跳过 " + data.skipped + " 项。";
    if (preview) {
      if (!data.preview_token) throw Error("未取得预览凭证，请重新预览。");
      pendingImport = { body, update, token: data.preview_token };
      const details = ["预计" + counts];
      for (const [name, id] of Object.entries(data.tool_ids || {})) details.push("更新 " + name + " · " + id);
      if (data.schema_literals) {
        const { number, string } = data.schema_literals;
        details.push("声明中的小数和科学计数法按数字解析 " + number + " 项，按字符串保留 " + string + " 项。");
      }
      if (data.will_enable.length) details.push("将启用 " + data.will_enable.join("、"));
      if (data.affected_tools.length) details.push("来源变更影响 " + data.affected_tools.join("、"));
      for (const review of data.database_queries || []) {
        details.push("来源 " + review.source_key + " · 工具 " + review.tools.join("、"), describeQuery(review.query));
      }
      $("#preview").textContent = details.join("\n");
      $("#import").textContent = "确认导入";
      $("#import").disabled = !data.created && !data.updated;
    } else {
      importer.close();
      if (current === "tools") toolFilters.reload();
      await refreshAfterWrite("导入完成，" + counts);
    }
  });
};

let discoverySource, previewPages, following;
function resetDiscovery() {
  previewPages = [];
  following = null;
  $("#results").replaceChildren();
  $("#discovery .error").textContent = "";
  $("#discovery [role=status]").textContent = "";
  $("#browse").textContent = "预览工具";
  $("#back").hidden = true;
}
function openDiscovery(source) {
  discoverySource = source;
  $("#discovery form").reset();
  $("#discover-title").textContent = "发现远程工具 · " + sourceLabel(source);
  resetDiscovery();
  discovery.showModal();
}
function candidate(item) {
  const row = element("article");
  row.dataset.name = item.name;
  const detail = element("div");
  detail.append(element("code", item.name));
  if (item.name !== item.config.target.remote_name) {
    detail.append(element("p", "上游工具 " + item.config.target.remote_name));
  }
  detail.append(element("p", item.config.description));
  row.append(detail);
  if (item.status === "existing") {
    const actions = element("div", undefined, "actions");
    actions.append(element("span", "已登记", "tag"),
      button("核对更新", () => run(discovery, () => compareMCP(discoverySource, item))));
    row.append(actions);
  } else {
    const title = item.status === "conflict" ? "改名登记" : "登记";
    row.append(button(title, () => run(discovery, () => {
      openEditor("tools", item.name, item.config, null, {
        source_etag: discoverySource.etag, source_endpoint_ref: discoverySource.config.endpoint_ref,
        candidate: { item, row },
      });
      if (item.status === "conflict") $("#edit-help").textContent = "公开名称冲突，请修改工具名后再登记。";
    })));
  }
  return row;
}

async function discover(history) {
  const body = { group_name: validateKey($("#destination").value.trim()) };
  if ($("#prefix").value.trim()) body.prefix = validateKey($("#prefix").value.trim());
  const names = $("#names").value.split(",").map(name => name.trim()).filter(Boolean);
  if (names.length) body.names = names;
  const aliases = $("#aliases").value.trim();
  if (aliases) body.public_names = parseObject(aliases);
  const { cursor, size: requested } = history.at(-1);
  const path = "sources/" + validateKey(discoverySource.source_key) + "/discover";
  const { data, size } = await readPage(path, cursor, requested, {}, {
    method: "POST", body: JSON.stringify(body), headers: { "Content-Type": "application/json" },
    source: discoverySource,
  }).catch(error => {
    if (previewExpired(error, cursor)) resetDiscovery();
    throw error;
  });
  // Back must recover the previous page's original span even if a later
  // page had to be shortened because its tool schemas were larger.
  previewPages = [...history.slice(0, -1), { cursor, size }];
  following = data.next_cursor;
  $("#back").hidden = history.length === 1;
  $("#browse").textContent = following ? "下一页" : "重新预览";
  $("#discovery [role=status]").textContent = "第 " + history.length + " 页，共 " + data.items.length + " 项"
    + (size < requested ? "。单页数据较大，每页已调整为 " + size + " 条。" : "");
  $("#results").replaceChildren(
    ...data.issues.map(issue => element("p", issue.path + " " + issue.message, "error")),
    ...data.items.map(candidate),
  );
}
$("#discovery form").oninput = resetDiscovery;
$("#back").onclick = () => run(discovery, () => discover(previewPages.slice(0, -1)));
$("#discovery form").onsubmit = event => {
  event.preventDefault();
  const first = { cursor: null, size: Math.min(20, Number($("#limit").value)) };
  run(discovery, () => discover(following ? [...previewPages, { cursor: following, size: previewPages.at(-1).size }] : [first]));
};

