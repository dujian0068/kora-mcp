import { $, button, element } from "./admin-ui.js";
import { parseObject } from "./config-json.js";
import { check, field, grid, input, integer, invalid, isRecord, kinds, required, section, select, setupPicker } from "./form-fields.js";
import { managedSchemas, mappings, schemaFields } from "./form-rows.js";

function key(control) {
  const value = required(control);
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(value)) invalid(control, "名称限 1 至 64 位英文字母、数字、下划线或短横线。");
  return value;
}

function environment(control) {
  const name = required(control).replace(/^env:/, "");
  if (!/^[A-Z_][A-Z0-9_]{0,127}$/.test(name)) invalid(control, "请填写环境变量名，例如 ORDERS_URL。不要填写实际地址或密钥。");
  return "env:" + name;
}

function sourceForm(node, data) {
  const database = data.kind === "database";
  const panel = section("连接配置", database
    ? "填写只读数据库的连接变量名。查询范围由部署时配置的数据库绑定决定。"
    : "仅填写网关已配置的环境变量名。带令牌的来源需要 HTTPS 和匹配的部署绑定。");
  const address = database ? "连接串变量" : "服务地址变量";
  const endpoint = input(data.endpoint_ref?.replace(/^env:/, ""), address, database ? "INVENTORY_DSN" : "ORDERS_URL");
  const secret = input(data.secret_ref?.replace(/^env:/, ""), "令牌变量", "无需凭据时留空");
  panel.append(field(address, endpoint, null, "env:"));
  if (!database) panel.append(field("令牌变量（可选）", secret, null, "env:"));
  panel.append(element("p", "同一来源供本实例内引用它的工具共享。"));
  node.append(panel);
  return () => {
    const result = { ...data, endpoint_ref: environment(endpoint) };
    if (!database && (secret.value.trim() || Object.hasOwn(data, "secret_ref"))) {
      result.secret_ref = secret.value.trim() ? environment(secret) : null;
      if (result.secret_ref === result.endpoint_ref) invalid(secret, "服务地址和令牌需要不同的环境变量。");
    }
    return result;
  };
}

function httpFields(node, panel, target) {
  const method = select(target.method ?? "GET", "请求方法", {
    GET: "GET", POST: "POST", PUT: "PUT", PATCH: "PATCH", DELETE: "DELETE",
  });
  const path = input(target.path, "请求路径", "/orders/{order_id}");
  panel.append(grid(field("请求方法", method), field("请求路径", path)));
  const applyMappings = mappings(node, target, false, method);
  const projection = input(target.response_fields?.join(", "), "保留的响应字段", "留空返回全部字段");
  const allowed = target.empty_response_statuses;
  const statuses = input(allowed === "2XX" ? allowed : (allowed ?? [204]).join(", "), "允许空响应的状态码", "留空要求 JSON 正文");
  const output = section("HTTP 响应", "多个值用逗号分隔。状态码可填写 200–299 或 2XX。");
  output.append(grid(field("保留的响应字段", projection), field("允许空响应的状态码", statuses)));
  node.append(output);
  const split = node => node.value.trim() ? node.value.split(/[,，]/).map(s => s.trim()) : [];
  return () => {
    const result = { ...target, method: method.value, path: required(path) };
    if (!/^\/[A-Za-z0-9_./{}~-]*$/.test(result.path) || result.path.includes("//")
      || result.path.split("/").some(v => v === "." || v === "..")
      || /[{}]/.test(result.path.replace(/\{[A-Za-z0-9_.-]+\}/g, ""))) {
      invalid(path, "请填写以 / 开头的相对路径，查询参数在下方映射。");
    }
    applyMappings(result);
    const columns = split(projection);
    if (columns.some(v => !/^[A-Za-z0-9_.-]{1,128}$/.test(v))) invalid(projection, "请核对响应字段名。");
    if (columns.length) result.response_fields = columns;
    else delete result.response_fields;
    const codes = split(statuses);
    if (statuses.value.trim() === "2XX") result.empty_response_statuses = "2XX";
    else if (codes.some(v => !/^2\d\d$/.test(v)) || new Set(codes).size !== codes.length) {
      invalid(statuses, "空响应状态码应为不重复的 200–299，或只填写 2XX。");
    } else if (allowed !== undefined || codes.join() !== "204") result.empty_response_statuses = codes.map(Number);
    return result;
  };
}

function toolForm(node, data, choose, editing) {
  const { kind } = data;
  const local = kind === "local", db = kind === "database";
  const managed = kind === "mcp" && Boolean(editing.conditions.server_id);
  const target = data.target ?? {};
  const group = input(data.group_name, "所属分组", "已登记的分组");
  const timeout = input(data.timeout_ms, "超时时间", "使用网关默认值");
  timeout.inputMode = "numeric";
  const deadline = field("超时时间（毫秒）", timeout);
  const serverMs = editing.conditions.server_timeout_ms;
  let follow;
  if (managed && Number.isInteger(serverMs)) {
    follow = check(data.inherit_timeout ?? editing.conditions.inherit_timeout, "跟随服务器超时");
    const label = element("label", undefined, "check");
    label.append(follow, "跟随服务器超时（" + serverMs + " 毫秒）");
    deadline.append(label);
    let custom = timeout.value;
    function applyMode() {
      timeout.readOnly = follow.checked;
      timeout.value = follow.checked ? String(serverMs) : custom;
    }
    follow.onchange = () => {
      if (follow.checked) custom = timeout.value;
      applyMode();
    };
    applyMode();
  }
  const description = input(data.description, "工具描述", "简要描述工具的用途和调用场景", true);
  description.maxLength = 8192;
  description.readOnly = managed;
  const enabled = check(data.enabled, "启用工具");
  const effects = check(data.side_effects, "有副作用");
  effects.disabled = db || Boolean(editing.etag);
  const flags = element("div", undefined, "tool-flags");
  for (const [control, text] of [[enabled, "启用工具"], [effects, "有副作用"]]) {
    const label = element("label", undefined, "check");
    label.append(control, text);
    flags.append(label);
  }
  flags.append(element("small", editing.etag ? "发布后不能更改读写属性" : db ? "数据库仅允许只读查询" : "写入数据或触发外部操作时请勾选副作用"));
  function lookup(item, path, title) {
    const pick = item.readOnly ? null : button("选择", () => choose(path, kind, name => {
      item.value = name;
      item.dispatchEvent(new Event("input", { bubbles: true }));
    }), "choose");
    return field(title, item, pick);
  }
  node.append(grid(lookup(group, "groups", "所属分组"), deadline),
    field("工具描述", description), flags);
  const inputs = element("div");
  let source, readTarget;
  if (!local) {
    source = input(data.source_key, "工具来源", "已登记的来源名");
    source.readOnly = managed || (!editing.etag && Boolean(editing.conditions.source_etag));
    const panel = section("执行目标");
    node.append(panel);
    panel.append(lookup(source, "sources", "工具来源"));
    if (kind === "http") readTarget = httpFields(node, panel, target);
    if (kind === "mcp") {
      const remote = input(target.remote_name, "远程工具名", "上游 MCP 服务中的原名");
      remote.readOnly = managed;
      panel.append(field("远程工具名", remote));
      readTarget = () => {
        const name = required(remote);
        if (!/^\S{1,128}$/.test(name)) invalid(remote, "远程工具名最多 128 位，不能包含空格。");
        return { ...target, remote_name: name };
      };
    }
    if (db) {
      const id = input(target.query_id, "查询标识", "查询目录中的标识");
      const max = input(target.max_rows, "最大行数");
      max.inputMode = "numeric";
      panel.append(grid(field("查询标识", id), field("最大行数", max)));
      const applyMappings = mappings(node, target, true);
      readTarget = () => {
        const result = { ...target, query_id: key(id), max_rows: integer(max, 1000) };
        applyMappings(result);
        return result;
      };
    }
  }
  let readInput, readOutput;
  if (managed) {
    managedSchemas(node, data);
  } else {
    readInput = schemaFields(inputs, data.input_schema, { local, database: db });
    node.append(inputs);
    readOutput = schemaFields(node, data.output_schema, { output: true, local });
  }
  return () => {
    const result = { ...data, group_name: key(group), enabled: enabled.checked, side_effects: effects.checked };
    if (timeout.value.trim()) result.timeout_ms = integer(timeout, 300000);
    else if (data.timeout_ms != null) invalid(timeout, "请填写超时时间。");
    if (follow) result.inherit_timeout = follow.checked;
    if (managed) return result;
    required(description);
    result.description = description.value;
    if (!local) {
      result.source_key = key(source);
      result.target = readTarget();
    }
    result.input_schema = readInput();
    result.output_schema = readOutput();
    if (db) {
      const fields = Object.keys(result.input_schema.properties ?? {});
      const params = Object.values(result.target.params);
      if (new Set(params).size !== params.length || params.length !== fields.length || fields.some(f => !params.includes(f))) {
        invalid(inputs, "每个筛选列应映射到一个不同的工具入参，且与下方参数表一致。");
      }
    }
    return result;
  };
}

export function setupForm({ run, readPage }) {
  const choose = setupPicker(run, readPage);
  const editor = $("#editor"), visual = $("#visual-fields"), text = $("#config");
  const formButton = $("#mode-form"), jsonButton = $("#mode-json");
  let current, read, changed, binding;
  // The local binding stays outside the editable JSON, even across mode changes.
  function editableJSON(config) {
    const draft = { ...config };
    if (binding) for (const key of Object.keys(binding)) delete draft[key];
    return JSON.stringify(draft, null, 2);
  }
  function draftConfig() {
    const draft = parseObject(text.value);
    if (current.resource === "tools" && current.etag && draft.side_effects !== current.conditions.config.side_effects) {
      throw Error("发布后不能更改读写属性，请保留原 side_effects。");
    }
    if (binding) {
      if (Object.keys(binding).some(key => Object.hasOwn(draft, key))) {
        throw Error("本地工具绑定已固定，请移除 kind、source_key 和 target 字段。");
      }
      return { ...draft, ...binding };
    }
    if (current.resource === "tools" && draft.kind === "local") {
      throw Error("本地工具由代码登记，不能在此手动指定处理器。");
    }
    return draft;
  }
  function mode(advanced) {
    const group = current.resource === "groups";
    $("#edit-modes").hidden = group;
    formButton.setAttribute("aria-pressed", String(!advanced));
    jsonButton.setAttribute("aria-pressed", String(advanced));
    visual.hidden = advanced || group;
    $("#configuration").hidden = !advanced || group;
    $("#format").hidden = !advanced || group || text.readOnly;
    $("#presets").hidden = advanced || current.preset == null;
    $("#current-kind").hidden = advanced || group || current.preset != null;
    $("#edit-body").scrollTop = 0;
    $("#editor .error").textContent = "";
  }
  function render() {
    if (current.resource === "groups") {
      visual.replaceChildren();
      mode(false);
      return;
    }
    const data = draftConfig();
    const tool = current.resource === "tools";
    if (typeof data.kind !== "string" || !Object.hasOwn(kinds, data.kind) || (!tool && data.kind === "local")) {
      throw Error("请核对配置中的类型 kind。");
    }
    if (tool && [data.target, data.input_schema, data.output_schema].some(value => value != null && !isRecord(value))) {
      throw Error("执行目标、输入和输出声明需要填写对象。");
    }
    // Build off-screen to keep an invalid advanced draft intact if conversion fails.
    const next = document.createDocumentFragment();
    try {
      read = tool ? toolForm(next, data, choose, current) : sourceForm(next, data);
    } catch {
      throw Error("无法将该配置转为表单，请在高级 JSON 核对字段及类型。");
    }
    $("#kind").value = kinds[data.kind];
    if (current.preset != null) {
      $("#preset").value = data.kind;
      current.preset = $("#preset").selectedIndex;
    }
    changed = false;
    visual.replaceChildren(next);
    mode(false);
  }
  function body() {
    if (!visual.hidden && changed) return JSON.stringify(read(), null, 2);
    const config = draftConfig();
    return binding ? JSON.stringify(config, null, 2) : text.value;
  }
  jsonButton.onclick = () => {
    if (visual.hidden) return;
    run(editor, () => {
      if (changed) text.value = editableJSON(read());
      mode(true);
    });
  };
  formButton.onclick = () => {
    if (visual.hidden) run(editor, render);
  };
  visual.addEventListener("input", () => {
    changed = true;
    for (const control of visual.querySelectorAll("[aria-invalid]")) control.removeAttribute("aria-invalid");
  });
  return {
    reset(editing, original) {
      current = editing;
      binding = null;
      if (current.resource === "tools" && original?.kind === "local") {
        const { kind, source_key, target } = original;
        binding = { kind, source_key, target };
      }
      text.value = original && current.resource !== "groups" ? editableJSON(original) : "";
      text.readOnly = current.resource === "tools" && Boolean(current.conditions.server_id);
      $("#config-label").textContent = text.readOnly ? "完整配置 · JSON（只读，请在表单中调整分组、超时和开关）"
        : binding ? "可编辑配置 · JSON（本地绑定已固定）" : "完整配置 · JSON";
      editor.dataset.resource = current.resource;
      render();
    },
    body,
  };
}
