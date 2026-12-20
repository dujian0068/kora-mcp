import { element } from "./admin-ui.js";
import { parseJSON, parseObject } from "./config-json.js";

const labels = new Map(Object.entries({
  string: "字符串", number: "数字", integer: "整数", boolean: "布尔值",
  object: "对象", array: "数组", null: "空值",
}));
const number = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/;
const integer = /^-?(?:0|[1-9]\d*)$/;
const display = value => typeof value === "string" ? value : JSON.stringify(value);

// Resolve only references within this declaration. The JSON editor covers arbitrary compositions.
function specFor(root, spec) {
  if (!spec || typeof spec !== "object") return {};
  if (typeof spec.$ref !== "string" || !spec.$ref.startsWith("#/")) return spec;
  let target = root;
  for (const segment of spec.$ref.slice(2).split("/")) {
    const key = segment.replaceAll("~1", "/").replaceAll("~0", "~");
    if (!target || !Object.hasOwn(target, key)) return spec;
    target = target[key];
  }
  return { ...target, ...spec };
}

function typeOf(spec) {
  const branches = spec.anyOf ?? spec.oneOf;
  const types = Array.isArray(branches) ? branches.map(item => item?.type) : [spec.type].flat();
  const concrete = types.filter(type => type !== "null");
  if (concrete.length === 1 && labels.has(concrete[0])) return concrete[0];
  if (spec.type === "null") return "null";
  return "json";
}

function inputFor(spec, type, name, required, index) {
  const options = Array.isArray(spec.enum) ? spec.enum : Object.hasOwn(spec, "const") ? [spec.const]
    : type === "boolean" ? [true, false] : type === "null" ? [null] : null;
  const json = ["array", "object", "json"].includes(type);
  const input = element(options ? "select" : json || type === "string" ? "textarea" : "input");
  input.id = "test-arg-" + index;
  input.autocomplete = "off";
  input.spellcheck = false;
  input.setAttribute("aria-label", name);
  input.setAttribute("aria-required", String(required));
  const hint = Object.hasOwn(spec, "default") ? "默认 " + display(spec.default) :
    json ? (type === "array" ? "JSON 数组，如 [1, 2]" : type === "object" ? "JSON 对象，如 {}" : "输入 JSON 值")
      : required ? "请输入" : "选填";
  if (options) {
    input.add(new Option(hint, ""));
    for (const value of options) input.add(new Option(display(value), JSON.stringify(value)));
  } else {
    input.placeholder = hint;
    if (input.tagName === "TEXTAREA") input.rows = json ? 3 : 2;
    if (json) input.className = "arg-json";
    if (type === "number" || type === "integer") input.inputMode = "decimal";
  }

  function invalid(message) {
    input.setAttribute("aria-invalid", "true");
    input.focus();
    throw Error(name + " " + message);
  }

  function read(checkRequired) {
    const value = type === "string" && !options ? input.value : input.value.trim();
    if (value === "") {
      if (required && checkRequired) invalid("为必填参数。");
      return undefined;
    }
    if (options) return parseJSON(value);
    if (type === "string") return value;
    if (type === "number" || type === "integer") {
      if (!(type === "number" ? number : integer).test(value)) invalid("需要填写有效的" + labels.get(type) + "。");
      // Keep decimal and large integer tokens exact through serialization.
      return parseJSON(value);
    }
    let parsed;
    try {
      parsed = parseObject('{"value":' + value + '}');
      if (Object.keys(parsed).length !== 1) throw Error();
    } catch {
      invalid("需要填写有效的 JSON。");
    }
    if (type === "array" && !Array.isArray(parsed.value)) invalid("需要填写 JSON 数组。");
    if (type === "object" && !value.startsWith("{")) invalid("需要填写 JSON 对象。");
    return parsed.value;
  }

  function set(value) {
    input.removeAttribute("aria-invalid");
    if (value === undefined) input.value = "";
    else input.value = !options && type === "string" ? value : JSON.stringify(value);
  }
  return { input, read, set };
}

export function argumentTable(root, target) {
  const schema = specFor(root, root);
  const required = new Set(Array.isArray(schema.required) ? schema.required : []);
  const props = schema.properties ?? {};
  const fields = new Map();
  const table = element("table");
  table.setAttribute("aria-label", "测试输入参数");
  const header = table.createTHead().insertRow();
  for (const title of ["参数", "类型", "测试值"]) header.append(element("th", title));
  const body = table.createTBody();
  const names = new Set([...required, ...Object.keys(props)]);
  for (const name of names) {
    const spec = specFor(root, Object.hasOwn(props, name) ? props[name] : {});
    const type = typeOf(spec);
    const row = body.insertRow();
    const info = row.insertCell();
    const field = inputFor(spec, type, name, required.has(name), fields.size);
    const label = element("label", name);
    label.htmlFor = field.input.id;
    info.append(label);
    if (required.has(name)) info.append(element("span", "必填", "arg-required"));
    const description = spec.description || spec.title;
    if (description) {
      const text = element("small", description);
      text.id = field.input.id + "-hint";
      field.input.setAttribute("aria-describedby", text.id);
      if (description.length > 85) {
        const more = element("details");
        more.append(element("summary", "参数说明"), text);
        info.append(more);
      } else info.append(text);
    }
    const typed = row.insertCell();
    typed.append(element("span", labels.get(type) || "JSON", "tag"));
    if (spec.minimum != null) typed.append(element("small", "≥ " + display(spec.minimum)));
    if (spec.maximum != null) typed.append(element("small", "≤ " + display(spec.maximum)));
    row.insertCell().append(field.input);
    fields.set(name, field);
  }
  target.replaceChildren(fields.size ? table : element("p", schema.additionalProperties === false
    ? "此工具无需填写参数，可以直接测试。" : "未声明固定参数。可直接测试或切换到 JSON 填写。", "test-no-args"));

  function read(checkRequired = true) {
    const args = Object.create(null);
    for (const [name, field] of fields) {
      const value = field.read(checkRequired);
      if (value !== undefined) args[name] = value;
    }
    return args;
  }

  function load(args) {
    for (const [name, field] of fields) field.set(Object.hasOwn(args, name) ? args[name] : undefined);
    // Refuse lossy mode switches (unknown fields, explicit nulls, empty strings, etc.).
    const roundTrip = read(false);
    if (Object.keys(roundTrip).length !== Object.keys(args).length ||
        Object.keys(args).some(key => JSON.stringify(args[key]) !== JSON.stringify(roundTrip[key]))) {
      throw Error("参数表无法完整表示当前内容，请继续使用 JSON 测试。");
    }
  }
  return { size: fields.size, read, load, required };
}
