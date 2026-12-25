import { $, toolKey, validateKey } from "./admin-ui.js";
import { parseJSON, parseObject } from "./config-json.js";
import { argumentTable } from "./test-arguments.js";
import { diagnosticText } from "./failures.js";

function unavailable(record) {
  if (record.config.side_effects !== false) return "此工具未标明只读，不能在线测试。";
  if (!record.config.enabled) return "工具已停用。请启用并保存后再测试。";
  if (record.policy_changed) return "查询范围已变化，请先核对并保存配置。";
  if (record.blocked_reason) return "暂时无法调用，请检查来源和发布状态（" + record.blocked_reason + "）。";
  return "";
}

function readable(text, isError) {
  try {
    const data = parseJSON(text);
    if (typeof data === "string") return data;
    if (data && typeof data.text === "string" && Object.keys(data).length === 1) return data.text;
    if (isError && data?.message && data.code) return data.code + " · " + data.message;
    return JSON.stringify(data, null, 2);
  } catch {
    return text;
  }
}

export function setupToolTest({ api, toolConditions }) {
  const editor = $("#editor"), panel = $("#tool-test"), toggle = $("#test-toggle");
  const fields = $("#test-fields"), json = $("#test-json"), note = $("#test-note");
  const run = $("#test-run"), stop = $("#test-stop"), reset = $("#test-reset");
  const tableMode = $("#test-table-mode"), jsonMode = $("#test-json-mode");
  const error = $("#test-error"), state = $("#test-state"), elapsed = $("#test-elapsed");
  const output = $("#test-output"), copy = $("#test-copy"), raw = $("#test-raw");
  const request = $("#test-request"), empty = $("#test-empty");
  const diagnostic = $("#test-diagnostic");
  let record, table, pending, groupCheck, original, formatted;

  function availability(reason) {
    run.disabled = !!reason;
    note.classList.toggle("warning", !!reason);
    note.textContent = reason || "按已保存的配置真实调用，未保存的修改不参与测试。" +
      (record.config.kind === "local" ? "" : "可能消耗上游额度。");
  }

  async function checkGroup() {
    groupCheck?.abort();
    const blocked = unavailable(record);
    if (blocked) return availability(blocked);
    // The filter list may be stale and the editor may contain an unsaved move.
    const group = record.config.group_name;
    groupCheck = new AbortController();
    const { signal } = groupCheck;
    run.disabled = true;
    note.classList.remove("warning");
    note.textContent = "正在检查分组状态…";
    try {
      const { data } = await api("groups/" + validateKey(group), { signal });
      if (signal.aborted) return;
      if (data.group_name !== group || typeof data.config?.enabled !== "boolean") {
        throw Error("分组状态无效");
      }
      availability(data.config.enabled ? "" : "分组「" + group + "」已停用。请启用分组后重新打开测试面板。");
    } catch {
      if (!signal.aborted) availability("无法确认分组「" + group + "」的状态，请重新打开测试面板重试。");
    }
  }

  function clear() {
    original = formatted = "";
    diagnostic.hidden = true;
    diagnostic.textContent = "";
    output.textContent = error.textContent = request.textContent = elapsed.textContent = state.textContent = "";
    state.className = "";
    output.hidden = copy.hidden = raw.hidden = true;
    copy.textContent = "复制结果";
    empty.hidden = false;
    empty.textContent = "运行后在这里查看结果和耗时。";
  }

  function showJSON(advanced) {
    fields.hidden = advanced;
    json.hidden = !advanced;
    tableMode.setAttribute("aria-pressed", String(!advanced));
    jsonMode.setAttribute("aria-pressed", String(advanced));
    error.textContent = "";
  }

  function changeMode(advanced) {
    if (pending || advanced === fields.hidden) return;
    try {
      if (advanced) json.value = JSON.stringify(table.read(false), null, 2);
      else table.load(parseObject(json.value));
      showJSON(advanced);
    } catch (exc) {
      error.textContent = exc.message;
    }
  }
  tableMode.onclick = () => changeMode(false);
  jsonMode.onclick = () => changeMode(true);

  function lock(busy) {
    run.hidden = busy;
    stop.hidden = !busy;
    reset.disabled = tableMode.disabled = jsonMode.disabled = json.disabled = busy;
    fields.inert = busy;
    panel.setAttribute("aria-busy", String(busy));
  }

  function cancel() {
    if (!pending) return;
    pending.abort();
    pending = null;
    lock(false);
    clear();
    empty.textContent = "已停止等待。上游可能仍在执行，请核实后再试。";
  }

  function init() {
    clear();
    table = argumentTable(record.config.input_schema || {}, fields);
    $("#test-count").textContent = table.size;
    $("#test-name").textContent = record.name;
    json.value = "{}";
    showJSON(false);
    lock(false);
    panel.querySelector(".test-scroll").scrollTop = 0;
  }

  function hide() {
    groupCheck?.abort();
    cancel();
    panel.hidden = true;
    editor.classList.remove("testing");
    toggle.setAttribute("aria-expanded", "false");
  }
  function show() {
    if (!record) return;
    if (!table) init();
    checkGroup();
    panel.hidden = false;
    toggle.setAttribute("aria-expanded", "true");
    editor.classList.add("testing");
    const focus = !json.hidden ? json : fields.querySelector("input,select,textarea");
    (focus || (run.disabled ? $("#test-hide") : run)).focus({ preventScroll: true });
  }
  function collapse() {
    hide();
    toggle.focus();
  }
  toggle.onclick = () => panel.hidden ? show() : collapse();
  $("#test-hide").onclick = collapse;
  stop.onclick = cancel;
  reset.onclick = init;
  panel.oninput = event => {
    event.target.removeAttribute("aria-invalid");
    clear();
  };

  function display(rawMode) {
    output.textContent = rawMode ? original : formatted;
    output.scrollTop = 0;
    raw.textContent = rawMode ? "格式化" : "原始 JSON";
    raw.setAttribute("aria-pressed", String(rawMode));
    copy.textContent = "复制结果";
  }
  raw.onclick = () => display(raw.getAttribute("aria-pressed") !== "true");
  copy.onclick = async () => {
    const text = output.textContent;
    try {
      await navigator.clipboard.writeText(text);
      if (output.textContent === text) copy.textContent = "已复制";
    } catch {
      if (output.textContent === text) error.textContent = "无法访问剪贴板，请选中结果后复制。";
    }
  };

  function readArguments() {
    if (json.hidden) return table.read();
    const args = parseObject(json.value);
    for (const key of table.required) {
      if (!Object.hasOwn(args, key)) throw Error(key + " 为必填参数。");
    }
    return args;
  }

  run.onclick = async () => {
    if (!record || pending || run.disabled) return;
    clear();
    let body, headers;
    try {
      body = JSON.stringify({ arguments: readArguments() });
      headers = { ...toolConditions({ ...record, kind: record.config.kind }), "Content-Type": "application/json" };
    } catch (exc) {
      error.textContent = exc.message;
      return;
    }
    const attempt = new AbortController();
    pending = attempt;
    lock(true);
    state.textContent = "执行中…";
    empty.hidden = true;
    const start = performance.now();
    try {
      const { data } = await api("tools/" + toolKey(record.id) + "/test", {
        method: "POST", headers, body, signal: attempt.signal,
        timeoutMs: Math.max(35000, (record.config.timeout_ms || 0) + 10000),
      });
      if (pending !== attempt) return;
      const result = data.result;
      if (typeof result?.isError !== "boolean" || typeof result.content?.[0]?.text !== "string") {
        throw Error("未收到有效的测试结果。");
      }
      request.textContent = "请求 ID " + data.request_id;
      if (result.isError && data.diagnostic) {
        diagnostic.textContent = diagnosticText(data.diagnostic);
        diagnostic.hidden = false;
      }
      elapsed.textContent = data.elapsed_ms + " ms";
      original = result.content[0].text;
      formatted = readable(original, result.isError);
      display(false);
      state.textContent = result.isError ? "执行失败" : "执行成功";
      state.className = result.isError ? "test-failed" : "test-ok";
      output.hidden = copy.hidden = false;
      raw.hidden = original === formatted;
    } catch (exc) {
      if (pending !== attempt) return;
      state.textContent = "请求失败";
      state.className = "test-failed";
      elapsed.textContent = Math.round(performance.now() - start) + " ms";
      output.textContent = exc.name === "TimeoutError" || exc instanceof TypeError
        ? "未收到完整响应，请检查连接并核对上游状态。" : exc.message;
      output.hidden = false;
      if (exc.status === 409 && exc.code === "TOOL_UNAVAILABLE") checkGroup();
    } finally {
      if (pending === attempt) {
        pending = null;
        lock(false);
        $("#test-results").scrollIntoView({ block: "nearest" });
      }
    }
  };

  function attach(next, testing = false) {
    hide();
    record = next;
    table = null;
    toggle.hidden = !record;
    fields.replaceChildren();
    json.value = "";
    $("#test-name").textContent = "";
    clear();
    if (testing) show();
  }
  editor.addEventListener("close", () => { if (!editor.open) attach(null); });
  return { attach };
}
