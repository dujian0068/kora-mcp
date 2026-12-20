import { $, button, element, pageLabel } from "./admin-ui.js";

export const authLabels = {
  oauth2: "OAuth 浏览器授权", query_token: "URL Token", bearer: "Bearer Token", api_key: "API Key（X-API-Key）",
};
export const healthLabels = {
  healthy: "连接正常", unknown: "未测试", auth_failed: "认证失败", forbidden: "权限不足",
  unreachable: "无法连接", protocol_error: "协议异常",
};
const errors = {
  AUTH_FAILED: "认证失败，请检查凭据或重新授权。", FORBIDDEN: "上游拒绝访问，请检查账号权限与授权范围。",
  UNREACHABLE: "无法连接上游，请核对网络和服务状态。", TIMEOUT: "连接超时，请检查网络或调整超时时间。",
  TARGET_DENIED: "目标地址未通过检查。请核对 HTTPS 地址、DNS 解析结果与出站配置。内网服务需要单独放行。",
  TLS_FAILED: "上游证书验证失败，请检查证书和信任配置。", KEY_UNAVAILABLE: "网关凭据密钥不可用，请检查部署配置。",
  INVALID_SCHEMA: "发现的工具声明格式不受支持，请核对上游定义。",
  OAUTH_FLOW_INVALID: "授权已过期或无效，请重新发起。", ENDPOINT_CONFLICT: "该地址已接入。请在原服务器中管理连接或更新凭据。",
  JOB_BUSY: "服务器已有任务在执行，请稍后查看任务记录。", PRECONDITION_FAILED: "数据已变化，请刷新后重新核对。",
  TEST_REQUIRED: "连接测试已失效，请重新测试。", DISCOVERY_REQUIRED: "尚未完成有效发现，请重新发现工具。",
  SECRET_ECHO: "上游响应中含有凭据，已拦截。本次没有更新清单。",
};
export const explain = code => errors[code] || code;
export const displayTime = time => time ? new Date(time).toLocaleString("zh-CN", { hour12: false }) : "暂无";
export function id(value) {
  if (typeof value !== "string" || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)) {
    throw Error("记录标识无效，请重新加载。");
  }
  return value;
}
export const serverPath = server => "mcp-servers/" + id(server.id);
export function match(record) {
  if (!record.etag) throw Error("缺少服务器写入条件，请刷新。");
  return { "If-Match": record.etag };
}

export function operationError(error) {
  if (error instanceof TypeError || error.name === "TimeoutError") {
    return "未收到完整响应，请刷新核对结果后再操作。";
  }
  const prefix = Number.isInteger(error.itemIndex) ? "第 " + (error.itemIndex + 1) + " 项 · " : "";
  // A token rejected by our own scope checks is not an upstream HTTP 403.
  if (error.status === 422 && error.code === "FORBIDDEN") return prefix + error.message;
  return prefix + (errors[error.code] || error.message);
}

export function notice(panel, text = "", failed = false) {
  let node = panel.querySelector(".server-message");
  if (!node) {
    node = element("div", undefined, "server-message");
    panel.prepend(node);
  }
  node.className = "server-message" + (failed ? " error" : "");
  node.setAttribute("role", failed ? "alert" : "status");
  node.textContent = text;
  if (text) panel.scrollTop = 0;
  return node;
}

export function show(panel) {
  notice(panel);
  if (!panel.open) panel.showModal();
  panel.scrollTop = 0;
}

// Lock only the current dialog. Long waits can be abandoned without replaying a write.
export async function work(panel, task) {
  if (panel.dataset.running) return;
  panel.dataset.running = "true";
  const controller = new AbortController();
  const { signal } = controller;
  const unlock = panel.oncancel;
  const progress = (message, cancelLabel) => {
    const node = notice(panel, message);
    if (cancelLabel) node.append(button(cancelLabel, () => controller.abort(), "link"));
  };
  panel.oncancel = event => {
    event.preventDefault();
    panel.querySelector(".server-message button")?.click();
  };
  notice(panel);
  const locked = [...panel.children].filter(node => !node.matches(".server-message") && !node.inert);
  locked.forEach(node => { node.inert = true; });
  try {
    await task({ signal, progress });
  } catch (error) {
    const message = !signal.aborted ? operationError(error) : panel.id === "server-connect"
      ? "已取消授权，连接未保存。" : "已停止等待。已提交的网关任务仍可能执行，请刷新确认。";
    if (panel.open) notice(panel, message, true);
    else $("#console .error").textContent = message;
  } finally {
    locked.forEach(node => { node.inert = false; });
    delete panel.dataset.running;
    panel.oncancel = unlock;
  }
}

export function pager(container, cursors, next, load, count, total, size) {
  const prev = button("上一页", () => load(cursors.slice(0, -1)), "");
  const more = button("下一页", () => load([...cursors, next]), "");
  prev.disabled = cursors.length < 2;
  more.disabled = !next;
  const summary = Number.isSafeInteger(total) ? total + " 条" : "本页 " + count + " 项";
  container.replaceChildren(element("span", pageLabel(cursors.length, size, total) + " · " + summary), prev, more);
  container.hidden = !count && !next && cursors.length === 1 && total === undefined;
}

export function requester(api) {
  return async (path, method = "GET", body, headers = {}, signal) => {
    const { data } = await api(path, { method, signal,
      body: body === undefined ? undefined : JSON.stringify(body),
      headers: body === undefined ? headers : { "Content-Type": "application/json", ...headers },
    });
    return data;
  };
}
