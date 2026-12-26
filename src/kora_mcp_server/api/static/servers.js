import { $, button, element } from "./admin-ui.js";
import { authLabels, displayTime, explain, healthLabels, id, match, notice, operationError,
  pager, requester, serverPath, show, work } from "./server-ui.js";
import { setupConnection } from "./server-connect.js";
import { setupServerCatalog } from "./server-catalog.js";

function badge(server) {
  if (!server.enabled && (!server.health || server.health === "unknown")) return element("span", "已停用", "badge");
  const ok = server.health === "healthy";
  return element("span", healthLabels[server.health] || "未知", "badge " + (ok ? "active" : "warning"));
}

function connectionProblem(server, credentialAction) {
  const code = server.last_error_code;
  if (code && code !== "AUTH_FAILED" && code !== "FORBIDDEN") return explain(code);
  if (!server.auth_blocked && !code) return "";
  // A successful probe leaves the route blocked until a complete discovery.
  if (!code && server.health === "healthy") {
    return server.enabled ? "连接测试通过。请点击「重新发现」恢复工具调用。"
      : "连接测试通过。请启用服务器并等待工具发现完成。";
  }
  const reason = code === "FORBIDDEN" ? "上游拒绝访问，请核对账号权限和授权范围。" : "认证失败。";
  const next = server.enabled ? "请先停用服务器，再点击" : "请点击";
  return reason + next + "「" + credentialAction + "」。连接测试通过后，启用服务器并完成工具发现。";
}

function serverRow(row, open) {
  const card = element("div", undefined, "server-row");
  const heading = element("div");
  heading.append(button(row.name, open, "name"), element("p", authLabels[row.auth_type]));
  const state = element("div");
  state.append(badge(row), element("p", row.enabled ? "已启用" : "已停用"));
  const tools = element("div");
  tools.append(element("strong", row.registered_count + " / " + row.discovered_count), element("p", "已发布 / 已发现"));
  const checked = element("div");
  checked.append(element("span", displayTime(row.last_checked_at)), element("p", "最近检测"));
  card.append(heading, state, tools, checked, button("管理", open, ""));
  return card;
}

export function setupServers({ api, readPage, main, showPage, testPublished }) {
  const request = requester(api);
  const view = $("#server-view"), connection = $("#server-connect"), confirm = $("#server-confirm");
  const catalog = setupServerCatalog({ readPage, request, testPublished, refresh: sid => refresh(sid, true),
    isFutu: server => !!server.endpoint && server.endpoint === config.profiles.futu?.endpoint });
  const connect = setupConnection({ request, saved });
  let config, history, filters;

  async function list(cursors, query) {
    const { data, size } = await readPage("mcp-servers", cursors.at(-1), 10, { ...query, include_total: true });
    if (cursors.length > 1 && !data.items.length) return list([null], query);
    history = cursors;
    filters = query;
    const rows = $("#server-rows");
    rows.replaceChildren(...data.items.map(row => serverRow(row, () => main(() => open(row.id)))));
    if (!data.items.length) {
      const empty = element("div", undefined, "server-empty");
      if (Object.keys(query).length || cursors.length > 1) {
        empty.append(element("strong", "没有匹配的服务器"), element("p", "请清空筛选条件后重试。"));
      } else {
        empty.append(element("strong", "还没有接入服务器"), element("p", "选择上方服务开始接入。连接成功后可挑选要发布的工具。"));
      }
      rows.append(empty);
    }
    pager($("#server-pager"), cursors, data.next_cursor, next => main(() => list(next, filters)),
      data.items.length, data.total, size);
  }

  async function enter(sid) {
    const headers = location.protocol === "https:"
      ? { "X-MCP-Admin-Base": new URL("./", import.meta.url).href } : {};
    config = await request("mcp-profiles", "GET", undefined, headers);
    await list([null], {});
    $("#server-filters").reset();
    showPage("servers");
    $("#title").textContent = "MCP 服务器";
    $("#intro").textContent = "在网关管理连接与授权。客户端只能使用已发布的工具。";
    $("#add span").textContent = "新增服务器";
    if (sid) await open(sid);
  }

  function renderDetail(s) {
    const top = element("div", undefined, "server-heading");
    const title = element("h2", s.name);
    title.id = "server-title";
    top.append(title, badge(s), element("span", s.enabled ? "已启用" : "已停用", "tag"));
    const box = $("#server-detail");
    box.replaceChildren(top, element("code", s.endpoint),
      element("p", authLabels[s.auth_type] + " · " + (s.credential_configured ? "凭据已加密" : "缺少凭据") +
        " · 发现 " + s.discovered_count + " · 已发布 " + s.registered_count + " · 上次发现 " + displayTime(s.last_discovered_at)));
    if (s.extra_header_names?.length) box.append(element("p", "附加请求头 · " + s.extra_header_names.join("、")));
    const credentialAction = s.auth_type === "oauth2" ? "重新授权" : "更新凭据";
    const problem = connectionProblem(s, credentialAction);
    if (problem) box.append(element("p", problem, "problem-text"));
    if (s.active_job_id) box.append(element("p", "有任务正在执行，可查看任务记录或刷新状态。", "warning"));
    const actions = element("div", undefined, "server-buttons");
    const kind = Object.keys(config.profiles).find(k => config.profiles[k].endpoint === s.endpoint) || "custom";
    const action = (text, fn, primary = false, disabled = false) => {
      const b = button(text, fn, primary ? "primary" : "");
      b.disabled = disabled;
      actions.append(b);
    };
    const busy = !!s.active_job_id;
    action("测试连接", () => runJob(s, "probe"), false, busy);
    if (s.enabled) {
      action("重新发现", () => runJob(s, "discover"), true, busy);
      action("停用", () => impact(s, "disable"));
    } else {
      action("启用", () => impact(s, "enable"), true, busy);
      action(credentialAction, () => impact(s, "connection", kind), false, busy);
    }
    action("设置", () => connect(config, kind, s, "settings"), false, busy);
    action("刷新", () => work(view, () => refresh(s.id, true)));
    box.append(actions);
  }

  async function details(sid, keep) {
    const server = await request("mcp-servers/" + id(sid));
    if (server.id !== sid) throw Error("服务器不匹配，请刷新。");
    renderDetail(server);
    catalog.bind(server, keep);
    await catalog.load();
  }

  async function open(sid) {
    await details(sid, false);
    show(view);
  }

  async function refresh(sid, keep = false) {
    await details(sid, keep);
    await list(history, filters);
  }

  async function wait(s, kind, jobId, task) {
    const { signal, progress } = task;
    const end = Date.now() + 330000;
    const title = kind === "probe" ? "正在测试连接" : "正在发现工具";
    progress(title + "…", "停止等待");
    for (;;) {
      signal.throwIfAborted();
      const job = await request("mcp-jobs/" + id(jobId), "GET", undefined, {}, signal);
      if (job.server_id !== s.id || job.id !== jobId || job.kind !== kind) throw Error("任务与服务器不匹配，请刷新。");
      if (job.status === "succeeded") return job;
      if (job.status === "failed") throw Error(explain(job.error_code) || "任务失败，请查看任务记录。");
      if (job.status === "cancelled") throw Error("任务已取消。");
      if (Date.now() >= end) throw Error("等待超时，请在任务记录中核对处理结果。");
      await new Promise(resolve => setTimeout(resolve, 850));
    }
  }

  async function job(s, kind, task) {
    task.progress(kind === "probe" ? "正在提交连接测试…" : "正在提交发现任务…");
    const queued = await request(serverPath(s) + "/jobs", "POST", { kind }, match(s));
    return wait(s, kind, queued.id, task);
  }

  async function changeState(s, enabled, token, task) {
    const headers = match(s);
    if (enabled) {
      if (!token) throw Error("缺少影响确认凭证，请刷新。");
      headers["X-Impact-Token"] = token;
    }
    task.progress(enabled ? "正在启用服务器…" : "正在停用服务器…");
    const result = await request(serverPath(s) + "/enabled", "PATCH", { enabled }, headers);
    if (!enabled) return "已停用服务器，已发布工具的开关保持不变。";
    const scan = await wait(s, "discover", result.job_id, task);
    return "连接成功，已发现 " + scan.tool_count + " 个工具。请核对下方清单后发布。";
  }

  // Always reconcile a saved server, even after a failed probe or a dropped response.
  async function execute(s, task, action) {
    let message, failed = false;
    try { message = await action(); }
    catch (error) {
      failed = true;
      message = task.signal.aborted ? "已停止等待，请查看任务记录。" : operationError(error);
    }
    try { await refresh(s.id); }
    catch { message += " 刷新失败，请重新打开服务器核对。"; failed = true; }
    notice(view, message, failed);
  }

  function runJob(s, kind) {
    work(view, task => execute(s, task, async () => {
      const done = await job(s, kind, task);
      return kind === "probe" ? "连接测试通过。" : "已更新发现清单，共 " + done.tool_count + " 个工具。";
    }));
  }

  async function saved(s, mode) {
    connection.close();
    if (mode === "create") {
      $("#server-filters").reset();
      history = [null];
      filters = {};
    }
    renderDetail(s);
    catalog.bind(s);
    if (!view.open) show(view);
    await work(view, task => execute(s, task, async () => {
      if (mode === "settings") return "服务器设置已保存。";
      await job(s, "probe", task);
      if (mode === "replace") return "凭据已更新，连接测试通过。请核对影响后启用服务器。";
      const preview = await request(serverPath(s) + "/impact", "POST", { action: "enable" }, match(s));
      if (preview.affected_count !== 0) return "测试通过，已有工具关联。请先核对再启用。";
      return changeState(s, true, preview.impact_token, task);
    }));
  }

  function impact(s, action, kind) {
    work(view, async () => {
      const target = action === "connection" ? { action, endpoint: s.endpoint, auth_type: s.auth_type } : { action };
      const heading = { enable: "启用服务器", disable: "停用服务器", connection: "更新认证" }[action];
      $("#impact-title").textContent = heading + " · " + s.name;
      const next = action === "disable" ? "关联工具将立即暂停调用。" :
        action === "enable" ? "连接测试通过后将重新发现工具。原来开启的工具核验通过后恢复调用。" :
          "本次仅更新认证，工具 ID 和开关保持不变。";
      let token;
      async function page(cursors) {
        const preview = action === "disable" ? { items: [], affected_count: s.registered_count } :
          (await readPage(serverPath(s) + "/impact", cursors.at(-1), 10, {}, {
            method: "POST", body: JSON.stringify(target), headers: { ...match(s), "Content-Type": "application/json" },
          })).data;
        token = preview.impact_token;
        $("#impact-summary").textContent = "涉及 " + preview.affected_count + " 个已发布工具。" + next;
        $("#server-affected").replaceChildren(...preview.items.map(row =>
          element("p", row.group_name + " / " + row.name + (row.enabled ? " · 已启用" : " · 已停用"))));
        pager($("#impact-pager"), cursors, preview.next_cursor, pages => work(confirm, () => page(pages)), preview.items.length);
      }
      await page([null]);
      const proceed = $("#server-proceed");
      proceed.textContent = action === "connection" ? "继续" : heading;
      proceed.onclick = () => {
        confirm.close();
        if (action === "connection") return connect(config, kind, s, "replace", token);
        work(view, task => execute(s, task, async () => {
          if (action === "enable") await job(s, "probe", task);
          return changeState(s, action === "enable", token, task);
        }));
      };
      show(confirm);
    });
  }

  $("#server-filters").onsubmit = event => {
    event.preventDefault();
    const q = $("#server-search").value.trim(), enabled = $("#server-filter").value;
    main(() => list([null], { ...(q ? { q } : {}), ...(enabled ? { enabled } : {}) }));
  };
  $("#server-reset").onclick = () => {
    $("#server-filters").reset();
    main(() => list([null], {}));
  };
  $("#server-reload").onclick = () => main(() => list(history, filters));
  for (const card of document.querySelectorAll(".provider")) card.onclick = () => connect(config, card.dataset.provider);
  return { enter, connect: key => connect(config, key) };
}
