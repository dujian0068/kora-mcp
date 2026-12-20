import { $ } from "./admin-ui.js";
import { parseObject } from "./config-json.js";
import { authLabels, id, match, notice, serverPath, show, work } from "./server-ui.js";

const tavily = {
  name: "Tavily", endpoint: "https://mcp.tavily.com/mcp/", auth: "bearer", param: "tavilyApiKey",
  matches: /^https:\/\/mcp\.tavily\.com(?::443)?\/mcp\/?$/i,
};
const exa = {
  name: "Exa", endpoint: "https://mcp.exa.ai/mcp", auth: "api_key", param: "exaApiKey",
  matches: /^https:\/\/mcp\.exa\.ai(?::443)?\/mcp\/?$/i,
};
const searchService = address => [tavily, exa].find(service => service.matches.test(address.trim()));
// Leave room for a fully percent-encoded 4096-character credential in input events.
const linkLimit = 16384;
const placeholder = /^(?:tvly-)?your[-_](?:exa[-_])?api[-_]key$/i;

// Split pasted links locally. Each credential parameter belongs to one exact destination.
function linkedKey(raw, service) {
  if (raw.length >= linkLimit) return null;
  const parts = raw.trim().split("?");
  if (parts.length !== 2 || searchService(parts[0]) !== service ||
      !parts[1].startsWith(service.param + "=") || /[&#\s]/.test(parts[1])) return null;
  const key = new URLSearchParams(parts[1]).get(service.param);
  return key && key.length <= 4096 && /^[A-Za-z0-9._~+/-]+=*$/.test(key) ? key : null;
}

// The official one-service JSON, its URL and a bare token all select the same fixed destination.
function tushareToken(raw, endpoint) {
  try {
    if (raw.length > 65536) throw Error();
    if (raw.startsWith("{")) {
      const config = parseObject(raw);
      const entries = Object.values(config.mcpServers);
      if (Object.keys(config).length !== 1 || Array.isArray(config.mcpServers) || entries.length !== 1
          || Object.keys(entries[0]).length !== 1 || typeof entries[0].url !== "string"
          || !entries[0].url.startsWith("https://")) throw Error();
      raw = entries[0].url;
    }
    if (raw.includes("://")) {
      if (!raw.startsWith(endpoint + "?token=") || /[#&\s]/.test(raw)) throw Error();
      raw = new URL(raw).searchParams.get("token");
    }
    if (!/^[A-Za-z0-9._~+/-]+=*$/.test(raw) || raw.length > 4096) throw Error();
    return raw;
  } catch {
    // Neither the JSON parser's excerpts nor the original URL may enter the DOM.
    throw Error("请粘贴 Tushare Token、官方完整 URL 或只含一个服务的官方配置。");
  }
}

async function authorize(request, target, origin, scopes, callback, { signal, progress }) {
  if (!callback || callback !== location.origin + "/oauth/callback" || !window.BroadcastChannel) {
    throw Error("请使用本机 http://127.0.0.1:8765/admin/ 或已配置同源 HTTPS 回调的浏览器进行授权。");
  }
  // Open on the operator's click, before asynchronous authorization discovery.
  const popup = window.open("about:blank", "_blank", "popup,width=720,height=800");
  if (!popup) throw Error("浏览器拦截了授权窗口，请允许本站弹出窗口后重试。");
  popup.opener = null;
  popup.document.title = "Kora MCP · 正在发起授权";
  popup.document.body.textContent = "正在获取授权地址，请稍候…";
  let bridge, timeout;
  try {
    progress("正在获取授权地址…", "取消授权");
    const flow = await request("mcp-oauth/start", "POST",
      { endpoint: target.endpoint, scopes, redirect_uri: callback }, {}, signal);
    const url = new URL(flow.authorization_url);
    const states = url.searchParams.getAll("state");
    const state = states[0];
    if (url.protocol !== "https:" || url.origin !== origin || url.username || url.password || url.hash ||
        states.length !== 1 || !/^[A-Za-z0-9_-]{43}$/.test(state) ||
        url.searchParams.get("redirect_uri") !== callback ||
        url.searchParams.get("scope") !== scopes.join(" ") ||
        url.searchParams.get("code_challenge_method") !== "S256") {
      throw Error("授权网址与当前服务器或申请范围不一致。");
    }
    const flowId = id(flow.flow_id);
    signal.throwIfAborted();
    if (popup.closed) throw Error("授权窗口已关闭，请重新发起。");
    bridge = new BroadcastChannel("kora-oauth:" + state);
    progress("请在弹窗中完成授权。授权完成后会自动测试连接。", "取消授权");
    return await new Promise((resolve, reject) => {
      timeout = setTimeout(() => reject(Error("等待授权超时，请重试。")), 590000);
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      bridge.onmessage = event => {
        const data = event.data;
        if (event.origin !== location.origin || data?.state !== state) return;
        bridge.postMessage("received");
        if (!data.code || !/^[!-~]{1,4096}$/.test(data.code)) return reject(Error("未获得授权，连接未保存。"));
        resolve({ flow_id: flowId, state, code: data.code, ...(data.iss ? { iss: data.iss } : {}) });
      };
      popup.location.replace(url.href);
    });
  } finally {
    clearTimeout(timeout);
    bridge?.close();
    popup.close();
  }
}

export function setupConnection({ request, saved }) {
  const dialog = $("#server-connect"), form = $("#connection-form");
  const provider = $("#connect-provider"), endpoint = $("#connect-endpoint"), name = $("#connect-name");
  const auth = $("#connect-auth"), secret = $("#connect-secret"), scope = $("#connect-scope");
  const options = $("#connect-options"), auto = $("#connect-auto");
  let profiles, callback, previous, mode, impact;
  let imported, suggestedName;

  function credentialNote() {
    if (!secret.required) return;
    let hint = "";
    if (provider.value === "tushare") hint = "可直接粘贴个人中心的 MCP 配置。";
    const service = provider.value === "custom" && searchService(endpoint.value);
    if (service) {
      if (auth.value !== service.auth) {
        hint = "使用 " + service.name + " API Key 时，请将认证方式选为「" + authLabels[service.auth] + "」。";
      } else if (service === exa) {
        hint = (imported ? "已提取 Exa API Key。" : "粘贴 Exa API Key，无需加前缀。") + "网关通过 X-API-Key 发送。";
      } else {
        hint = imported ? "已提取 Tavily API Key，将通过 Bearer Token 发送。"
          : "粘贴 Tavily API Key 或官方完整链接，无需加 Bearer 前缀。";
      }
    }
    $("#connect-note").textContent = hint + "凭据加密保存在网关中，保存后无法回看。";
  }

  function changeMethod() {
    imported = null;
    const isOAuth = auth.value === "oauth2", custom = provider.value === "custom";
    const tushare = provider.value === "tushare";
    secret.value = "";
    secret.required = !isOAuth && mode !== "settings";
    $("#credential-field").hidden = !secret.required;
    $("#credential-field span").textContent = tushare ? "Tushare Token 或官方配置" : "访问凭据";
    secret.placeholder = tushare ? "粘贴 Token、URL 或配置 JSON" : "仅用于网关连接上游";
    scope.required = isOAuth && custom && mode !== "settings";
    $("#connect-scopes").hidden = !scope.required;
    if (mode === "settings") {
      $("#connect-note").textContent = "调整前缀仅影响新工具的建议名称。";
    } else if (isOAuth) {
      $("#connect-note").textContent = "请在弹窗中授权" +
        (custom ? "。" : "，仅申请 " + profiles[provider.value].scopes.join(" ") + "。") +
        "网关会按需自动续期。刷新凭据失效后，请重新授权。";
    } else {
      credentialNote();
    }
    $("#connect-submit").textContent = mode === "settings" ? "保存设置" : mode === "replace"
      ? (isOAuth ? "重新授权" : "更新并测试") : (isOAuth ? "授权并接入" : "连接并发现工具");
  }

  function suggestName(service) {
    if (!name.value.trim() || name.value === suggestedName) {
      suggestedName = service?.name || "";
      name.value = suggestedName;
    }
  }

  function importLink(field, raw) {
    if (provider.value !== "custom" || field.readOnly) return false;
    const param = raw.match(/[?&]((?:tavily|exa)ApiKey)(?:=|&|#|$)/i)?.[1];
    if (!param) return false;
    const service = param.toLowerCase() === "exaapikey" ? exa : tavily;
    const key = linkedKey(raw, service);
    if (field === endpoint) endpoint.value = "";
    secret.value = "";
    imported = null;
    if (!key || (endpoint.value && searchService(endpoint.value) !== service) ||
        (previous && auth.value !== service.auth)) {
      credentialNote();
      notice(dialog, "请使用 " + service.name + " 官方 MCP 链接，仅保留一个 " + service.param + " 参数。密钥不能用于其他服务。", true);
      return true;
    }
    if (!previous) {
      endpoint.value = service.endpoint;
      suggestName(service);
      auth.value = service.auth;
    }
    changeMethod();
    if (placeholder.test(key)) {
      notice(dialog, "链接里是示例占位符，请在「访问凭据」填写自己的 " + service.name + " API Key。", true);
      return true;
    }
    notice(dialog);
    secret.value = key;
    imported = service;
    credentialNote();
    return true;
  }

  function choose() {
    const preset = profiles[provider.value];
    suggestedName = "";
    name.value = previous?.name || preset?.name || "";
    endpoint.value = previous?.endpoint || preset?.endpoint || "";
    endpoint.readOnly = !!preset || !!previous;
    endpoint.maxLength = endpoint.readOnly ? 2048 : linkLimit;
    endpoint.placeholder = "HTTPS 服务地址，支持识别 Exa 和 Tavily";
    scope.value = "";
    const methods = previous ? [previous.auth_type] : preset ? [preset.auth_type] : ["bearer", "api_key", "query_token", "oauth2"];
    auth.replaceChildren(...methods.map(key => new Option(authLabels[key], key)));
    $("#connect-method").hidden = !!preset || !!previous;
    $("#connect-title").textContent = previous ? (mode === "settings" ? "服务器设置" : "更新认证") + " · " + previous.name
      : "接入 " + (preset?.name || "自定义 MCP");
    $("#connect-hint").textContent = mode === "settings" ? "服务器名称仅供网关管理员查看。"
      : previous ? "仅更新当前连接，已发布的工具与 ID 将保留。测试成功后请核对影响并重新启用。"
        : "测试成功后自动启用服务器并发现工具。发布前，客户端看不到这些工具。";
    changeMethod();
  }

  auto.onchange = () => {
    $("#interval-label").hidden = !auto.checked;
    $("#connect-interval").disabled = mode === "replace" || !auto.checked;
  };
  provider.onchange = choose;
  auth.onchange = changeMethod;
  for (const field of [endpoint, secret]) {
    field.onpaste = event => {
      // Intercept before the browser inserts the key into the visible address field.
      if (importLink(field, event.clipboardData?.getData("text/plain") || "")) event.preventDefault();
    };
    field.oninput = () => {
      if (importLink(field, field.value)) return;
      if (field === endpoint && !field.readOnly) {
        // Editing a destination must never carry its old key to a different host.
        secret.value = "";
        const service = searchService(endpoint.value);
        suggestName(service);
        if (service === exa) {
          endpoint.value = exa.endpoint;
          auth.value = exa.auth;
          changeMethod();
        }
      }
      if (!secret.value) imported = null;
      notice(dialog);
      credentialNote();
    };
  }
  dialog.addEventListener("close", () => { secret.value = ""; });
  options.addEventListener("invalid", () => { options.open = true; }, true);
  form.onsubmit = event => {
    event.preventDefault();
    work(dialog, async task => {
      const preset = profiles[provider.value];
      const config = {
        name: name.value.trim(), prefix: $("#connect-prefix").value.trim(),
        timeout_ms: Math.round($("#connect-timeout").valueAsNumber * 1000),
        auto_discover: auto.checked,
        interval_seconds: auto.checked ? $("#connect-interval").valueAsNumber : previous?.interval_seconds ?? 600,
      };
      const raw = secret.value.trim(), fromLink = imported;
      secret.value = "";
      imported = null;
      credentialNote();
      if (!config.name) throw Error("请填写服务器名称。");
      if (mode === "settings") {
        const result = await request(serverPath(previous), "PATCH", config, match(previous));
        return saved(result, mode, task);
      }
      let url;
      try { url = new URL(preset?.endpoint || endpoint.value.trim()); }
      catch { throw Error("请填写有效的 HTTPS 服务地址。"); }
      if (url.protocol !== "https:" || url.username || url.password || /[?#]/.test(url.href)) {
        throw Error("请填写不含凭据、查询串和片段的 HTTPS 服务地址。");
      }
      if (url.href.length > 2048) throw Error("服务地址不能超过 2048 个字符。");
      if (fromLink && (searchService(url.href) !== fromLink || auth.value !== fromLink.auth)) {
        throw Error("服务地址或认证方式已变更，请重新填写访问凭据。");
      }
      const target = { endpoint: url.href, auth_type: auth.value };
      let proof;
      if (auth.value === "oauth2") {
        const scopes = preset?.scopes || scope.value.trim().split(/\s+/);
        const known = Object.values(profiles).find(p => p.endpoint === target.endpoint);
        proof = await authorize(request, target, known?.oauth_origin || url.origin, scopes, callback, task);
      } else {
        if (!raw) throw Error("请填写访问凭据。");
        if (searchService(url.href) && placeholder.test(raw)) throw Error("请将示例占位符替换为自己的 API Key。");
        if (!preset && raw.length > 4096) throw Error("访问凭据不能超过 4096 个字符。");
        proof = { secret: provider.value === "tushare" ? tushareToken(raw, target.endpoint) : raw };
      }
      task.signal.throwIfAborted();
      task.progress("正在保存加密凭据…");
      const connection = { ...target, ...proof };
      const result = previous
        ? await request(serverPath(previous) + "/connection", "PUT", connection, { ...match(previous), "X-Impact-Token": impact })
        : await request("mcp-servers", "POST", { ...config, connection });
      await saved(result, mode, task);
    });
  };

  return function open(config, key, original = null, action = "create", token = null) {
    profiles = config.profiles;
    callback = config.redirect_uri;
    previous = original;
    mode = action;
    impact = token;
    form.reset();
    provider.value = key;
    provider.disabled = !!original;
    name.readOnly = mode === "replace";
    options.hidden = mode === "replace";
    options.open = mode === "settings";
    for (const field of options.querySelectorAll("input")) field.disabled = mode === "replace";
    if (original) {
      $("#connect-prefix").value = original.prefix;
      $("#connect-timeout").value = original.timeout_ms / 1000;
      auto.checked = original.auto_discover;
      $("#connect-interval").value = original.interval_seconds;
    }
    auto.onchange();
    choose();
    show(dialog);
  };
}
