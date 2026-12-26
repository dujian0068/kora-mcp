import { $ } from "./admin-ui.js";
import { headerEditor } from "./server-headers.js";
import { authLabels, id, match, notice, serverPath, show, work } from "./server-ui.js";

async function authorize(request, target, origin, scopes, callback, { signal, progress }, extraHeaders) {
  const allowed = [new URL("../oauth/callback", import.meta.url).href];
  if (location.protocol === "https:") allowed.push(new URL("./index.html", import.meta.url).href);
  if (!allowed.includes(callback) || new URL(callback).origin !== location.origin) {
    throw Error("当前管理页的授权回调未配置或地址不匹配。请核对 MCP_UPSTREAM_OAUTH_REDIRECT_URI 和代理路径。");
  }
  if (!window.BroadcastChannel) {
    throw Error("当前浏览器不支持授权窗口通信，请使用支持 BroadcastChannel 的浏览器。");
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
      { endpoint: target.endpoint, scopes, redirect_uri: callback, extra_headers: extraHeaders }, {}, signal);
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
  const headers = headerEditor(() => notice(dialog));
  const defaultPlaceholder = secret.placeholder;
  const options = $("#connect-options"), auto = $("#connect-auto");
  let profiles, callback, previous, mode, impact;

  function clearCredentials() {
    secret.value = "";
    headers.clearValues();
  }

  function readSecret() {
    const raw = secret.value.trim();
    const value = auth.value === "bearer" ? raw.replace(/^Bearer\s+/i, "") : raw;
    if (!value) throw Error("请填写访问凭据。");
    if (value.includes("://") || /^[{\[]/.test(value)) throw Error("请只填写访问凭据，不要粘贴链接或配置。");
    if (value.length > 4096) throw Error("访问凭据不能超过 4096 个字符。");
    if (auth.value === "bearer" && (!/^[A-Za-z0-9._~+/-]+=*$/.test(value) || /^Bearer$/i.test(raw))) {
      throw Error("请检查 MCP 令牌，填写令牌本身即可。");
    }
    return value;
  }

  function changeMethod() {
    const isOAuth = auth.value === "oauth2", custom = provider.value === "custom";
    clearCredentials();
    $("#credential-field span").textContent = auth.value === "bearer" ? "MCP 令牌" : "访问凭据";
    secret.placeholder = auth.value === "bearer" ? "填写令牌，网关会自动添加 Bearer 前缀" : defaultPlaceholder;
    secret.required = !isOAuth && mode !== "settings";
    $("#credential-field").hidden = !secret.required;
    scope.required = isOAuth && custom && mode !== "settings";
    $("#connect-scopes").hidden = !scope.required;
    if (mode === "settings") {
      $("#connect-note").textContent = "调整前缀仅影响新工具的建议名称。";
    } else if (isOAuth) {
      $("#connect-note").textContent = "请在弹窗中授权" +
        (custom ? "。" : "，仅申请 " + profiles[provider.value].scopes.join(" ") + "。") +
        "网关会按需自动续期。刷新凭据失效后，请重新授权。";
    } else {
      $("#connect-note").textContent = "凭据及请求头的值会加密保存，更新凭据时需重新填写。";
    }
    $("#connect-submit").textContent = mode === "settings" ? "保存设置" : mode === "replace"
      ? (isOAuth ? "重新授权" : "更新并测试") : (isOAuth ? "授权并接入" : "连接并发现工具");
  }

  function choose() {
    const preset = profiles[provider.value];
    name.value = previous?.name || preset?.name || "";
    endpoint.value = previous?.endpoint || preset?.endpoint || "";
    endpoint.readOnly = !!preset || !!previous;
    scope.value = "";
    const methods = previous ? [previous.auth_type] : preset ? [preset.auth_type]
      : ["bearer", "api_key", "query_token", "oauth2"];
    auth.replaceChildren(...methods.map(key => new Option(authLabels[key], key)));
    $("#connect-method").hidden = !!preset || !!previous;
    $("#connect-title").textContent = previous ? (mode === "settings" ? "服务器设置" : "更新认证") + " · " + previous.name
      : "接入 " + (preset?.name || "自定义 MCP");
    $("#connect-hint").textContent = mode === "settings" ? "服务器名称仅供网关管理员查看。"
      : previous ? "仅更新当前连接，已发布的工具与 ID 将保留。测试成功后请核对影响并重新启用。"
        : "测试成功后自动启用服务器并发现工具。发布前，客户端看不到这些工具。";
    const allowHeaders = !preset || Boolean(previous?.extra_header_names?.length);
    headers.reset(mode !== "settings" && allowHeaders, previous?.extra_header_names);
    changeMethod();
  }

  auto.onchange = () => {
    $("#interval-label").hidden = !auto.checked;
    $("#connect-interval").disabled = mode === "replace" || !auto.checked;
  };
  provider.onchange = choose;
  auth.onchange = changeMethod;
  // A custom destination never inherits a previous destination's credentials.
  function rejectAddress(value) {
    if (!/[?#@]/.test(value) && !value.trimStart().startsWith("{")) return false;
    clearCredentials();
    endpoint.value = "";
    notice(dialog, "服务地址中不能包含凭据、查询串、片段或配置。请分别填写 HTTPS 地址和访问凭据。", true);
    return true;
  }
  endpoint.onpaste = event => {
    if (!endpoint.readOnly && rejectAddress(event.clipboardData?.getData("text/plain") || "")) event.preventDefault();
  };
  endpoint.oninput = () => {
    if (endpoint.readOnly) return;
    clearCredentials();
    if (!rejectAddress(endpoint.value)) notice(dialog);
  };
  secret.oninput = () => notice(dialog);
  dialog.addEventListener("close", clearCredentials);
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
      const target = { endpoint: url.href, auth_type: auth.value };
      let proof;
      const extraHeaders = headers.read(auth.value);
      if (auth.value === "oauth2") {
        clearCredentials();
        const scopes = preset?.scopes || scope.value.trim().split(/\s+/);
        const known = Object.values(profiles).find(p => p.endpoint === target.endpoint);
        proof = await authorize(request, target, known?.oauth_origin || url.origin, scopes, callback, task, extraHeaders);
      } else {
        try { proof = { secret: readSecret(), extra_headers: extraHeaders }; }
        finally { clearCredentials(); }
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
