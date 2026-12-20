import { $, button, element, toolKey, validateKey } from "./admin-ui.js";
import { managedSchemas, schemaCount } from "./form-rows.js";
import { displayTime, explain, id, notice, operationError, pager, serverPath, show, work } from "./server-ui.js";

const quoteTitles = new Map([
  ["quote_stock_quote", "实时报价"], ["quote_market_snapshot", "行情快照"],
  ["quote_cur_kline", "当前 K 线"], ["quote_history_kline", "历史 K 线"],
]);
const states = { new: "待发布", current: "已发布", missing: "上游已下架", changed: "有变更", review: "待复核" };
const jobs = { queued: "排队中", running: "执行中", failed: "失败", cancelled: "已取消", succeeded: "已成功" };
const blocked = {
  SERVER_DISABLED: "服务停用", AUTH_BLOCKED: "认证失效", DISCOVERY_REQUIRED: "等待完整发现",
  SIDE_EFFECTS_CONFLICT: "读写属性冲突", UPDATE_REQUIRED: "需确认变更", REVIEW_REQUIRED: "需核对",
  REMOTE_MISSING: "上游已下架",
};
function jobRow(job) {
  const row = element("div", undefined, "entry");
  const info = element("div");
  info.append(element("strong", job.kind === "probe" ? "测试连接" : "发现工具"),
    element("p", displayTime(job.created_at) + " · " + (job.trigger_kind === "manual" ? "手动" : "自动") +
      (job.duration_ms == null ? "" : " · " + job.duration_ms + " ms")));
  if (job.error_code) info.append(element("p", explain(job.error_code), "problem-text"));
  if (job.changes) {
    const c = job.changes;
    info.append(element("p", "发现 " + job.tool_count + " · 新增 " + c.new + " · 变更 " + c.changed +
      " · 下架 " + c.missing + " · 待复核 " + c.review));
  }
  row.append(info, element("span", jobs[job.status], "tag " + (job.error_code ? "warning" : "")));
  return row;
}

function declaration(item, editable, test) {
  const block = element("section", undefined, "review-item");
  const published = item.published, candidate = item.candidate;
  block.append(element("strong", item.remote_name), element("span", states[item.status], "tag"));
  if (test) block.append(test);
  if (candidate) {
    const hint = candidate.read_only_hint;
    block.append(element("p", (hint === true ? "上游标记只读" : hint === false ? "上游标记写入" : "上游未标记读写") +
      " · " + candidate.description));
  }
  if (published) block.append(element("p", "已发布为 " + published.name + " · " + published.group_name +
    (published.enabled ? " · 已启用" : " · 已停用")));
  if (item.changed_paths?.length) block.append(element("p", "变更字段 " + item.changed_paths.join("、"), "warning"));
  function parameters(label, config) {
    const details = element("details");
    details.append(element("summary", label + " · 输入参数 " + schemaCount(config.input_schema) +
      " · 返回字段 " + schemaCount(config.output_schema)));
    details.addEventListener("toggle", () => {
      if (!details.open || details.childElementCount > 1) return;
      managedSchemas(details, config);
    });
    block.append(details);
  }
  if (candidate) parameters("最新发现", candidate);
  if (published && (!candidate || item.changed_paths?.some(path => /^\/(input|output)_schema(\/|$)/.test(path)))) {
    parameters("当前已发布", published);
  }
  const raw = element("details");
  raw.append(element("summary", "查看完整 JSON"), element("pre", JSON.stringify({ candidate, published }, null, 2)));
  block.append(raw);
  if (editable) {
    if (!published) {
      const label = element("label", "公开工具名");
      const name = element("input", undefined, "publish-name");
      name.required = true;
      name.maxLength = 64;
      name.value = item.suggested_name || "";
      name.placeholder = "例如 market_daily";
      label.append(name);
      block.append(label);
    }
    const label = element("label", "公开说明");
    const description = element("textarea", undefined, "publish-description");
    description.maxLength = 8192;
    description.rows = 2;
    description.required = true;
    description.placeholder = "没有可直接使用的说明，请填写业务功能";
    description.value = published?.description || item.suggested_description || "";
    label.append(description);
    block.append(label);
    if (published && item.suggested_description && item.suggested_description !== published.description) {
      block.append(button("使用最新发现的说明", () => {
        description.value = item.suggested_description;
        description.focus();
      }));
    }
  }
  return block;
}

export function setupServerCatalog({ readPage, request, refresh, isFutu, testPublished }) {
  const view = $("#server-view"), review = $("#server-review"), group = $("#publish-group");
  const groupDialog = $("#server-group"), submit = $("#review-selected"), form = $("#publication-form");
  let server, items, filters, page, selections, jobsMode, moreGroups;
  const entries = $("#server-entries"), selectAll = $("#items-select-all"), clear = $("#items-clear");
  const selectable = () => [...entries.querySelectorAll(".item-check:enabled")];
  const selected = () => selectable().filter(node => node.checked).map(node => items[Number(node.value)]);

  function select() {
    const checks = selectable(), available = checks.length, count = checks.filter(node => node.checked).length;
    $("#items-selection").hidden = jobsMode || !items.length;
    selectAll.disabled = !available;
    selectAll.checked = available > 0 && count === available;
    selectAll.indeterminate = count > 0 && count < available;
    clear.hidden = !count;
    $("#items-selection-count").textContent = available
      ? "已选 " + count + " 项，共 " + available + " 项可选"
      : "本页暂无可选工具";
    submit.disabled = !count;
    submit.textContent = count ? "核对并发布（" + count + "）" : "核对并发布";
  }

  function selectPage(checked) {
    for (const input of selectable()) input.checked = checked;
    select();
  }
  selectAll.onchange = () => selectPage(selectAll.checked);
  clear.onclick = () => selectPage(false);

  function eligible(item) {
    return ["new", "changed", "review"].includes(item.status) &&
      [null, "UPDATE_REQUIRED", "REVIEW_REQUIRED"].includes(item.blocked_reason) &&
      !item.published?.side_effects && item.read_only_hint !== false && item.candidate?.read_only_hint !== false;
  }

  function testButton(item, dialog) {
    if (!item.published || item.status !== "current") return null;
    return button("测试", () => work(dialog, () => testPublished(item)), "link test-action");
  }

  function itemRow(item, index) {
    const row = element("div", undefined, "entry");
    const info = element("div");
    const check = element("input", undefined, "item-check");
    check.type = "checkbox";
    check.value = index;
    check.setAttribute("aria-label", "选择 " + item.remote_name);
    check.disabled = !eligible(item);
    check.onchange = select;
    info.append(element("strong", item.remote_name));
    if (isFutu(server) && quoteTitles.has(item.remote_name)) {
      info.append(element("small", quoteTitles.get(item.remote_name), "quote-title"));
    }
    if (item.published) info.append(element("p", item.published.name + " · " + item.published.group_name +
      (item.published.enabled ? " · 已启用" : " · 已停用")));
    const state = item.blocked_reason ? blocked[item.blocked_reason] || item.blocked_reason : states[item.status];
    if (item.read_only_hint === false) info.append(element("p", "上游标记为写入，仅可查看"));
    row.append(check, info, element("span", state, "tag"),
      button(check.disabled ? "查看" : item.published ? "核对更新" : "发布", () => openReview([item])));
    const test = testButton(item, view);
    if (test) row.append(test);
    return row;
  }

  async function list(history, query, tasks) {
    const path = tasks ? "mcp-jobs" : "mcp-items";
    const requested = tasks ? 10 : Number($("#items-limit").value);
    const { data, size } = await readPage(path, history.at(-1), requested,
      { server_id: id(server.id), ...query, include_total: true });
    if (!data.items.every(row => row.server_id === server.id)) throw Error("服务器不匹配，请刷新。");
    if (!tasks && size !== requested) {
      const limit = $("#items-limit");
      if (![...limit.options].some(o => o.value === String(size))) limit.add(new Option("每页 " + size + " 条", size));
      limit.value = String(size);
    }
    if (history.length > 1 && (!data.items.length || size !== requested)) return list([null], query, tasks);
    items = data.items;
    filters = query;
    page = history;
    jobsMode = tasks;
    $("#items-tab").setAttribute("aria-pressed", String(!tasks));
    $("#jobs-tab").setAttribute("aria-pressed", String(tasks));
    submit.hidden = $("#items-filters").hidden = tasks;
    $("#items-category").hidden = $("#futu-note").hidden = tasks || !isFutu(server);
    $("#items-category").value = query.category || "";
    $("#items-filter").value = query.status || "";
    $("#items-search").value = query.q || "";
    entries.replaceChildren(...items.map(tasks ? jobRow : itemRow));
    if (!items.length) entries.append(element("p", tasks ? "暂无任务记录。" :
      Object.keys(filters).length ? "没有匹配的工具。" : "暂无工具。启用服务器后可重新发现。", "server-empty"));
    entries.scrollTop = 0;
    pager($("#items-pager"), page, data.next_cursor, next => work(view, () => list(next, filters, tasks)),
      items.length, data.total, size);
    select();
  }
  const reset = tasks => {
    $("#items-filters").reset();
    return list([null], {}, tasks);
  };
  $("#items-tab").onclick = () => work(view, () => reset(false));
  $("#jobs-tab").onclick = () => work(view, () => reset(true));
  $("#items-filters").onsubmit = event => {
    event.preventDefault();
    const q = $("#items-search").value.trim(), status = $("#items-filter").value;
    const category = isFutu(server) && $("#items-category").value;
    const query = { ...(q ? { q } : {}), ...(status ? { status } : {}), ...(category ? { category } : {}) };
    work(view, () => list([null], query, false));
  };

  for (const select of [$("#items-category"), $("#items-limit")]) {
    select.onchange = () => $("#items-filters").requestSubmit();
  }

  function addGroup(name, enabled) {
    const option = new Option(name + (enabled ? "" : "（已停用）"), name);
    option.dataset.enabled = String(enabled);
    group.add(option);
  }
  group.onchange = () => {
    $("#publish-group-note").textContent = "分组名将原样展示给客户端。" + (group.selectedOptions[0]?.dataset.enabled === "false"
      ? "所选分组已停用，发布后仍不可调用。" : "未勾选时新增工具保持停用。核对更新会保留原有开关。");
  };
  async function groups(cursor) {
    const { data } = await readPage("groups", cursor, 50);
    if (!cursor) group.replaceChildren(new Option("请选择分组", ""));
    for (const record of data.items) addGroup(record.group_name, record.config.enabled);
    moreGroups = data.next_cursor;
    $("#more-groups").hidden = !moreGroups;
    group.onchange();
  }
  $("#more-groups").onclick = () => work(review, () => groups(moreGroups));
  $("#new-group").onclick = () => {
    $("#new-group-form").reset();
    show(groupDialog);
  };
  $("#new-group-form").onsubmit = event => {
    event.preventDefault();
    work(groupDialog, async () => {
      const key = validateKey($("#new-group-form input").value.trim());
      await request("groups/" + key, "PUT", { enabled: true }, { "If-None-Match": "*" });
      addGroup(key, true);
      group.value = key;
      group.onchange();
      groupDialog.close();
    });
  };

  function openReview(rows) {
    work(view, async ({ progress }) => {
      progress("正在核对工具声明…");
      const details = [];
      for (const row of rows) {
        const detail = await request("mcp-items/" + id(row.id));
        if (detail.server_id !== server.id || detail.id !== row.id || detail.item_etag !== row.item_etag ||
            detail.source_etag !== server.etag || detail.published?.tool_etag !== row.published?.tool_etag) {
          throw Error("发现项或服务器已变化，请刷新并重新选择。");
        }
        details.push(detail);
      }
      const editable = details.every(item => item.candidate && eligible(item));
      if (!editable && details.length > 1) throw Error("选中项包含写入或不可用的工具，请逐项核对。");
      selections = details;
      form.reset();
      const create = editable && details.some(item => !item.published);
      $("#review-options").hidden = group.disabled = !create;
      if (create) await groups(null);
      $("#review-title").textContent = editable ? "核对并发布 " + details.length + " 个工具" : "工具详情";
      $("#confirm-read-label").hidden = $("#confirm-read").disabled = $("#publish-submit").hidden = !editable;
      $("#review-items").replaceChildren(...details.map(item => declaration(item, editable, testButton(item, review))));
      notice(view);
      show(review);
      if (!editable && details[0].candidate?.read_only_hint === false) {
        notice(review, "上游标记为写入工具，不能按只读工具发布。", true);
      }
    });
  }
  submit.onclick = () => openReview(selected());
  form.onsubmit = event => {
    event.preventDefault();
    if ($("#publish-submit").hidden || !$("#confirm-read").checked) return;
    work(review, async ({ progress }) => {
      const names = new Set();
      const targetGroup = group.disabled ? null : validateKey(group.value);
      const choices = selections.map((item, index) => {
        const entry = $("#review-items").children[index];
        const desc = entry.querySelector(".publish-description").value.trim();
        if (!desc) throw Error("请填写公开说明。");
        const row = { item_id: id(item.id), item_etag: item.item_etag, public_description: desc };
        if (item.published) return { ...row, action: "update", tool_id: id(item.published.tool_id),
          tool_etag: item.published.tool_etag };
        const name = validateKey(entry.querySelector(".publish-name").value.trim());
        if (names.has(name)) throw Error("公开工具名不能重复。");
        names.add(name);
        return { ...row, action: "create", name, group_name: targetGroup, side_effects: false };
      });
      progress("正在发布已确认的工具…");
      const result = await request(serverPath(server) + "/publications", "POST", { items: choices },
        { "If-Source-Match": server.etag });
      // Publication commits atomically. Any later switch failures are reported
      // separately so an operator never retries a successful publication.
      const enable = $("#publish-enable").checked;
      review.close();
      await work(view, async ({ progress }) => {
        let message = "已发布 " + choices.length + " 个工具。";
        const failed = [];
        if (enable) {
          for (const choice of choices.filter(item => item.action === "create")) {
            const tool = result.items.find(item => item.item_id === choice.item_id);
            progress("正在启用 " + choice.name + "…");
            try {
              if (!tool || tool.name !== choice.name || !tool.tool_etag || result.source_etag !== server.etag) {
                throw Error("发布结果与当前服务器不一致。");
              }
              await request("tools/" + toolKey(tool.tool_id), "PATCH", { enabled: true },
                { "If-Match": tool.tool_etag, "If-Source-Match": result.source_etag });
            } catch (error) {
              failed.push(choice.name + " · " + operationError(error));
            }
          }
          message += failed.length ? "以下工具启用结果需到工具页核实：" + failed.join("，") : "新增工具已启用。";
        } else if (choices.some(c => c.action === "create")) {
          message += "新增工具保持停用，可在工具页启用。";
        }
        try { await refresh(server.id); }
        catch { message += " 刷新失败，请重新打开服务器核对。"; }
        notice(view, message, failed.length > 0);
      });
    });
  };
  function bind(next, keep = false) {
    const same = server?.id === next.id;
    server = next;
    selections = items = [];
    entries.replaceChildren();
    $("#items-pager").replaceChildren();
    select();
    if (same && keep) return;
    $("#items-category").hidden = $("#futu-note").hidden = !isFutu(server);
    page = [null];
    filters = {};
    jobsMode = false;
    $("#items-filters").reset();
    $("#items-tab").setAttribute("aria-pressed", "true");
    $("#jobs-tab").setAttribute("aria-pressed", "false");
    submit.hidden = $("#items-filters").hidden = false;
  }
  return { bind, load: () => list(page, filters, jobsMode) };
}
