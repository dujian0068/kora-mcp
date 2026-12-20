import { button, element } from "./admin-ui.js";
import { check, input, invalid, isRecord, required, section, select } from "./form-fields.js";

function rowsEditor(title, hint, layout, headings, action, build) {
  const rows = new Map();
  const list = element("div", undefined, "row-list " + layout);
  const labels = element("div", undefined, "row-labels");
  for (const heading of headings) labels.append(element("span", heading));
  const empty = element("p", "暂无字段", "rows-empty");
  const add = button(action, () => {
    const row = append();
    row.querySelector("input,select").focus();
    row.dispatchEvent(new Event("input", { bubbles: true }));
  }, "add-row");
  const panel = section(title, hint, add);
  panel.append(list);
  list.append(labels, empty);
  function refresh() {
    labels.hidden = rows.size === 0;
    empty.hidden = rows.size !== 0;
  }
  function append(...args) {
    const row = element("div", undefined, "edit-row");
    const item = build(row, ...args);
    const remove = button("×", () => {
      rows.delete(row);
      row.remove();
      refresh();
      list.dispatchEvent(new Event("input", { bubbles: true }));
    }, "remove-row");
    remove.setAttribute("aria-label", "移除行");
    remove.title = "移除行";
    row.append(remove);
    rows.set(row, item);
    list.append(row);
    refresh();
    return row;
  }
  refresh();
  return { panel, append, add, rows, list };
}

const types = {
  string: "字符串", integer: "整数", number: "数值", boolean: "布尔值",
  object: "对象", array: "数组", null: "空值",
};

function typeTitle(spec) {
  if (spec === false) return "禁止";
  if (!isRecord(spec)) return "任意类型";
  if (Array.isArray(spec.anyOf)) return spec.anyOf.map(typeTitle).join(" / ");
  if (Array.isArray(spec.type)) return spec.type.map(t => types[t] || t).join(" / ");
  return types[spec.type] || "复合类型";
}

const resultHint = "执行状态看 result.isError，false 表示成功，true 表示失败。";

function fieldDetails(spec) {
  const cell = element("div", undefined, "field-description");
  const options = Array.isArray(spec?.anyOf) ? spec.anyOf.filter(item => isRecord(item) && item.type !== "null") : [];
  const variant = options.length === 1 ? options[0] : {};
  const description = spec?.description || variant.description;
  cell.append(element("span", description || "暂无描述"));
  if (!isRecord(spec)) return cell;
  const rule = { ...variant, ...spec };
  const hints = [];
  if (Object.hasOwn(spec, "default") && spec.default !== null) hints.push("默认 " + JSON.stringify(spec.default));
  if (Object.hasOwn(rule, "minimum")) hints.push("最小 " + JSON.stringify(rule.minimum));
  if (Object.hasOwn(rule, "maximum")) hints.push("最大 " + JSON.stringify(rule.maximum));
  if (Object.hasOwn(rule, "maxLength")) hints.push("最多 " + JSON.stringify(rule.maxLength) + " 个字符");
  if (hints.length) cell.append(element("small", hints.join(" · ")));
  const children = rule.items?.properties ?? rule.properties;
  if (isRecord(children) && Object.keys(children).length) {
    const details = element("details");
    details.append(element("summary", "查看子字段"));
    for (const [name, child] of Object.entries(children).slice(0, 100)) {
      const line = element("p");
      line.append(element("code", name), " · " + typeTitle(child) + "　" + (child?.description || "暂无描述"));
      details.append(line);
    }
    if (Object.keys(children).length > 100) details.append(element("p", "仅展示前 100 个子字段。"));
    cell.append(details);
  }
  return cell;
}

function fieldRows(panel, entries, requiredNames, output) {
  if (entries.length) {
    const head = element("div", undefined, "fixed-head");
    for (const text of ["字段名", "类型", "要求", "描述"]) head.append(element("span", text));
    panel.append(head);
  }
  for (const [name, spec] of entries.slice(0, 100)) {
    const row = element("div", undefined, "fixed-field");
    const required = requiredNames.has(name);
    const label = output ? (required ? "必返" : "可选") : (required ? "必填" : "选填");
    row.append(element("code", name), element("span", typeTitle(spec), "tag"),
      element("span", label), fieldDetails(spec));
    panel.append(row);
  }
  if (entries.length > 100) panel.append(element("p", "仅展示前 100 个字段。"));
}

function plainObject(schema) {
  return !schema.required?.length && Object.keys(schema).every(key =>
    ["type", "properties", "required", "additionalProperties", "title", "description", "$comment"].includes(key));
}

export function schemaCount(schema) {
  if (schema == null) return "未声明";
  const count = Object.keys(schema.properties ?? {}).length;
  return count || plainObject(schema) ? count + " 个" : "复合声明";
}

// Published declarations belong to the server. Display the original contract,
// including the distinction between an empty object and an absent schema.
export function managedSchemas(node, config) {
  for (const output of [false, true]) {
    const schema = output ? config.output_schema : config.input_schema;
    const title = output ? "返回字段" : "输入参数";
    const entries = Object.entries(schema?.properties ?? {});
    const count = schemaCount(schema);
    const panel = section(title + " · " + count);
    panel.dataset.schema = output ? "output" : "input";
    if (schema == null) {
      panel.append(element("p", output
        ? "上游未提供返回字段定义（outputSchema）。工具仍可返回数据。" + resultHint
        : "未获取到输入声明，请重新发现并核对工具。"));
      // Some tools document selectable columns in an input. This is a hint,
      // never a substitute for outputSchema or a new validation constraint.
      const note = config.input_schema?.properties?.fields?.description;
      if (output && typeof note === "string" && note.includes("返回字段")) {
        panel.append(element("h4", "上游 fields 参数中的返回说明"), element("p", note, "schema-note"));
      }
    } else {
      if (schema.description) panel.append(element("p", schema.description, "schema-note"));
      if (entries.length) {
        fieldRows(panel, entries, new Set(schema.required ?? []), output);
      } else {
        panel.append(element("p", !plainObject(schema) ? "上游使用复合声明，请查看完整 JSON。"
          : output ? "上游提供了输出声明，未列出具体返回字段。"
            : "上游未声明输入字段，可传空对象 {}。"));
      }
    }
    node.append(panel);
  }
}

function fieldSummary(node, schema, entries, requiredNames, { title, output, local, locked }) {
  const hint = output ? "成功结果必须包含标为「必返」的字段。" + resultHint
    : local ? "参数和取值范围由本地代码定义。" : "";
  const note = locked ? "复杂约束请在高级 JSON 中查看和修改。" : "";
  const panel = section(title + " · " + entries.length, hint + note);
  panel.dataset.schema = output ? "output" : "input";
  fieldRows(panel, entries, requiredNames, output);
  if (!entries.length) panel.append(element("p", output ? "未列出返回字段" : "未列出输入参数", "rows-empty"));
  node.append(panel);
  let read = () => schema;
  if (output && !locked) {
    panel.querySelector(".section-title").append(button("编辑返回校验", () => {
      const editor = document.createDocumentFragment();
      read = schemaFields(editor, schema, { output: true, editingLocalOutput: true });
      panel.replaceWith(editor);
    }, "link"));
  }
  return () => read();
}

// Preserve unknown keywords and exact numeric tokens by changing only the
// edited fields. Schema references and nested structures stay in advanced mode.
export function schemaFields(node, original, { output = false, local = false, database = false, editingLocalOutput = false } = {}) {
  const title = output ? "返回字段" : "输入参数";
  const schema = original ?? { type: "object" };
  const props = schema.properties ?? {};
  const requiredNames = new Set(schema.required ?? []);
  const locked = !isRecord(props) || Object.keys(schema).some(
    key => !["properties", "required", "type", "additionalProperties", "title", "description", "examples", "$comment"].includes(key)
  ) || Object.keys(props).length > 100;
  const entries = Object.entries(props);
  if (locked || (local && (!output || original != null))) {
    return fieldSummary(node, original, entries, requiredNames, { title, output, local, locked });
  }

  const options = database ? { string: "字符串", integer: "整数", boolean: "布尔值" } : types;
  const outputHelp = editingLocalOutput ? "这里设置返回值校验，实际返回内容由本地代码决定。" : "返回声明可留空。" + resultHint;
  const hint = output ? outputHelp + "缺少「必返」字段时校验失败。"
    : database ? "所有筛选参数均为必填，精确小数请选择字符串。" : "金额等精确小数请选择字符串，复杂约束可在高级 JSON 中设置。";
  const table = rowsEditor(title, hint, "schema-rows", ["字段名", "类型", "描述", output ? "必返" : "必填"], "+ 添加字段",
    (row, name = "", spec = { type: "string" }) => {
      const id = input(name, "字段名", "字段名");
      const simple = isRecord(spec) && Object.hasOwn(options, spec.type)
        && Object.keys(spec).every(key => ["type", "description", "title"].includes(key));
      const type = simple ? select(spec.type, "字段类型", options) : select("", "字段类型", { "": typeTitle(spec) + " · 受限" });
      type.disabled = !simple;
      if (!simple) type.title = "已有约束保留，使用高级 JSON 修改类型";
      const multiline = /[\r\n]/.test(spec?.description ?? "") || spec?.description?.length > 16;
      const text = input(spec?.description, "字段描述", "字段含义或示例（选填）", multiline);
      text.disabled = !isRecord(spec);
      const must = check(database || requiredNames.has(name), output ? "必返" : "必填");
      must.disabled = database;
      row.append(id, type, text, must);
      return () => {
        const key = id.value === name && name ? name : required(id);
        let value = spec;
        if (isRecord(spec)) {
          value = { ...spec };
          if (simple) value.type = type.value;
          if (text.value !== (spec.description ?? "")) {
            if (text.value) value.description = text.value;
            else delete value.description;
          }
        }
        return { key, value, name, must: must.checked, id };
      };
    });
  table.panel.dataset.schema = output ? "output" : "input";
  for (const entry of entries) table.append(...entry);
  const extra = check(schema.additionalProperties !== false, "允许其他字段");
  const flag = element("label", undefined, "check");
  flag.append(extra, "允许其他字段");
  if (isRecord(schema.additionalProperties)) extra.disabled = true;
  table.panel.append(flag);
  const omit = output && original != null ? check(false, "移除返回校验") : null;
  if (omit) {
    const clear = element("label", undefined, "check");
    clear.append(omit, "移除返回校验");
    table.panel.append(clear);
    omit.onchange = () => {
      table.list.inert = flag.inert = table.add.disabled = omit.checked;
    };
  }
  node.append(table.panel);
  return () => {
    if (omit?.checked) return undefined;
    const fields = new Map();
    const requiredSet = new Set([...requiredNames].filter(name => !Object.hasOwn(props, name)));
    for (const read of table.rows.values()) {
      const { key, value, must, id } = read();
      if (fields.has(key)) invalid(id, title + "的字段名重复，请修改。");
      fields.set(key, value);
      if (must) requiredSet.add(key);
    }
    if (output && !original && !fields.size && extra.checked) return original;
    const result = { ...schema };
    if (fields.size || schema.properties) result.properties = Object.fromEntries(fields);
    if (requiredSet.size !== requiredNames.size || [...requiredSet].some(name => !requiredNames.has(name))) {
      result.required = [...requiredSet];
    }
    if (extra.checked !== (schema.additionalProperties !== false)) result.additionalProperties = extra.checked;
    return result;
  };
}

const positions = { path_params: "路径", query: "查询参数", headers: "请求头", body: "请求体" };
const namePattern = /^[A-Za-z0-9_.-]{1,128}$/;

export function mappings(node, target, database, method) {
  const buckets = database ? { params: "筛选列" } : positions;
  const hint = database ? "左侧填写获批的数据库筛选列，右侧填写对应的工具入参名。"
    : "将工具入参传给左侧的上游字段。路径变量须与请求路径中的 {名称} 一致。";
  const headers = database ? ["筛选列", "工具入参"] : ["位置", "上游字段", "工具入参", "必填"];
  const table = rowsEditor("参数映射", hint, database ? "db-rows" : "http-rows", headers, "+ 添加映射",
    (row, location = database ? "params" : "query", key = "", value = "") => {
      const place = select(location, "参数位置", buckets);
      const dest = input(key, database ? "筛选列" : "上游字段", database ? "列名" : "上游字段");
      const arg = input(value, "工具入参", "参数名");
      const must = check(location === "body" && target.required_body_fields?.includes(key), "请求体必填");
      function sync() {
        must.disabled = place.value !== "body";
        if (must.disabled) must.checked = place.value === "path_params";
      }
      place.onchange = sync;
      sync();
      if (!database) row.append(place);
      row.append(dest, arg);
      if (!database) row.append(must);
      return () => {
        const key = required(dest), value = required(arg);
        if (!namePattern.test(key) || !namePattern.test(value)) invalid(dest, "映射名称只支持字母、数字、点、下划线和短横线，最多 128 位。");
        return { location: place.value, key, value, must: must.checked, dest };
      };
    });
  for (const loc of Object.keys(buckets)) {
    for (const [key, value] of Object.entries(target[loc] ?? {})) table.append(loc, key, value);
  }
  const body = check(target.body_required !== false, "始终发送请求体");
  if (!database) {
    const flag = element("label", undefined, "check");
    flag.append(body, "没有匹配参数时也发送空请求体");
    table.panel.append(flag);
    const update = () => {
      const canSend = ["POST", "PUT", "PATCH"].includes(method.value);
      const selects = Array.from(table.list.querySelectorAll("select"));
      flag.hidden = !canSend || !selects.some(item => item.value === "body");
      for (const item of selects) item.querySelector('option[value="body"]').disabled = !canSend;
    };
    method.addEventListener("change", update);
    table.list.addEventListener("input", update);
    update();
  }
  node.append(table.panel);
  return result => {
    const maps = new Map(Object.keys(buckets).map(k => [k, new Map()]));
    const headerKeys = new Set(), needed = [];
    for (const read of table.rows.values()) {
      const { location, key, value, must, dest } = read();
      const bucket = maps.get(location);
      if (bucket.has(key) || (location === "headers" && headerKeys.has(key.toLowerCase()))) {
        invalid(dest, buckets[location] + "中存在重复的字段。");
      }
      if (location === "headers") headerKeys.add(key.toLowerCase());
      bucket.set(key, value);
      if (location === "body" && must) needed.push(key);
    }
    for (const [k, pairs] of maps) {
      if (pairs.size || k === "params" || (k !== "headers" && target[k])) result[k] = Object.fromEntries(pairs);
      else delete result[k];
    }
    if (database) return;
    if (maps.get("body").size) {
      if (!["POST", "PUT", "PATCH"].includes(result.method)) invalid(table.list, "当前请求方法不支持请求体映射。");
      if (!body.checked || target.body_required !== undefined) result.body_required = body.checked;
      if (needed.length || target.required_body_fields) {
        if (target.required_body_fields?.length !== needed.length || needed.some(key => !target.required_body_fields?.includes(key))) {
          result.required_body_fields = needed;
        }
      }
    } else {
      delete result.body_required;
      delete result.required_body_fields;
    }
    const variables = new Set(Array.from(result.path.matchAll(/\{([A-Za-z0-9_.-]+)\}/g), m => m[1]));
    const path = maps.get("path_params");
    if (path.size !== variables.size || [...variables].some(k => !path.has(k))) {
      invalid(table.list, "请核对请求路径中的变量及路径映射，二者必须一一对应。");
    }
  };
}
