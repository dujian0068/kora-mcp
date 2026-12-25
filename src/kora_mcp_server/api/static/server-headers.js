import { $, button, element } from "./admin-ui.js";

// Fast feedback in the form. The gateway independently checks every field.
const reserved = new Set([
  "accept", "accept-encoding", "authorization", "connection", "cookie", "expect", "forwarded",
  "host", "http2-settings", "keep-alive", "last-event-id", "origin", "range", "referer", "set-cookie",
  "te", "trailer", "transfer-encoding", "upgrade", "user-agent", "via", "cf-connecting-ip",
  "true-client-ip", "x-real-ip", "x-forwarded", "x-http-method", "x-http-method-override", "x-method-override",
]);

export function headerEditor(onEdit) {
  const mode = $("#connect-mode"), normal = $("#mode-normal"), extra = $("#mode-headers");
  const panel = $("#connect-headers"), rows = $("#header-rows"), add = $("#add-header");
  const warning = $("#headers-warning");
  let previous = [];

  function append(key = "") {
    const row = element("div", undefined, "header-row");
    function field(title, type, placeholder) {
      const label = element("label", title);
      const input = element("input", undefined, "header-" + title.toLowerCase());
      Object.assign(input, { type, required: true, autocomplete: "off", spellcheck: false, placeholder });
      label.append(input);
      row.append(label);
      return input;
    }
    const name = field("Key", "text", "例如 X-Client-Id");
    const value = field("Value", "password", "输入请求头的值");
    name.value = key;
    name.oninput = () => { value.value = ""; };
    row.append(button("删除", () => {
      value.value = "";
      row.remove();
      add.disabled = false;
      if (!rows.childElementCount) append().focus();
      onEdit();
    }));
    rows.append(row);
    add.disabled = rows.childElementCount >= 16;
    return name;
  }

  function clearValues() {
    for (const field of rows.querySelectorAll(".header-value")) field.value = "";
  }

  function render() {
    clearValues();
    rows.replaceChildren();
    panel.hidden = !extra.checked || mode.hidden;
    if (!panel.hidden) {
      for (const key of previous?.length ? previous : [""]) append(key);
    }
    const removingHeaders = panel.hidden && previous?.length;
    warning.hidden = mode.hidden || (previous !== null && !removingHeaders);
    warning.textContent = previous === null ? "原凭据无法读取。请核对连接模式，重新填写全部凭据。"
      : "切换为普通模式并保存后，会移除这台服务器原有的附加请求头。";
  }

  function reset(visible, names = []) {
    mode.hidden = !visible;
    previous = names;
    normal.checked = !visible || !names?.length;
    extra.checked = !normal.checked;
    render();
  }

  function read(auth) {
    if (panel.hidden) return undefined;
    const pairs = [], names = new Set();
    let size = 0;
    for (const row of rows.children) {
      const key = row.querySelector(".header-key").value.trim();
      const value = row.querySelector(".header-value").value;
      const normalized = key.toLowerCase().replace(/[_.]/g, "-");
      const at = "第 " + (pairs.length + 1) + " 行";
      if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(key)) throw Error(at + "的 Key 格式不正确，请填写请求头名称。");
      if (names.has(normalized)) throw Error(at + "的 Key 重复，请检查大小写和分隔符。");
      if (reserved.has(normalized) || /^(content|mcp|proxy|sec|x-forwarded|x-original|x-rewrite)-/.test(normalized)
          || (auth === "api_key" && normalized === "x-api-key")) {
        throw Error(at + "的 Key 是保留请求头。请在认证方式中配置主凭据。");
      }
      if (!/^[ -~]{1,4096}$/.test(value) || value !== value.trim()) {
        throw Error(at + "的 Value 限 1 至 4096 个可见 ASCII 字符，首尾不能有空格。");
      }
      size += key.length + value.length + 4;
      if (size > 8192) throw Error("附加请求头总长度不能超过 8192 字节。");
      names.add(normalized);
      pairs.push([key, value]);
    }
    return Object.fromEntries(pairs);
  }

  mode.onchange = () => { render(); onEdit(); };
  rows.oninput = onEdit;
  add.onclick = () => append().focus();
  return { reset, clearValues, read };
}
