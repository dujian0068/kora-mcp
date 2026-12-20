import { $, element, button } from "./admin-ui.js";

export const kinds = { local: "本地工具", http: "HTTP API", mcp: "远程 MCP", database: "PostgreSQL 只读查询" };
export const isRecord = obj => Boolean(obj && typeof obj === "object" && !Array.isArray(obj) && !JSON.isRawJSON?.(obj));

export function input(value, label, placeholder = "", multiline = false) {
  const node = element(multiline ? "textarea" : "input");
  node.value = value ?? "";
  node.placeholder = placeholder;
  node.setAttribute("aria-label", label);
  node.spellcheck = false;
  return node;
}

export function select(value, label, options) {
  const node = element("select");
  for (const [key, title] of Object.entries(options)) node.add(new Option(title, key));
  node.value = value;
  node.setAttribute("aria-label", label);
  return node;
}

export function check(value, label) {
  const node = element("input");
  node.type = "checkbox";
  node.checked = Boolean(value);
  node.setAttribute("aria-label", label);
  return node;
}

export function field(title, control, action, prefix) {
  const wrapper = element("div", undefined, "edit-field");
  const label = element("label", title);
  if (control.id) label.htmlFor = control.id;
  else {
    control.id = "edit-field-" + (++sequence);
    label.htmlFor = control.id;
  }
  const line = element("div", undefined, "control-line");
  if (prefix) line.append(element("code", prefix));
  line.append(control);
  if (action) line.append(action);
  wrapper.append(label, line);
  return wrapper;
}
let sequence = 0;

export function section(title, hint = "", action) {
  const node = element("section", undefined, "edit-section");
  const top = element("div", undefined, "section-title");
  top.append(element("h3", title));
  if (action) top.append(action);
  node.append(top);
  if (hint) node.append(element("p", hint));
  return node;
}

export function grid(...children) {
  const node = element("div", undefined, "field-grid");
  node.append(...children);
  return node;
}

export function invalid(node, message) {
  node.setAttribute("aria-invalid", "true");
  node.scrollIntoView({ block: "center" });
  throw Error(message);
}

export function required(node) {
  const value = node.value.trim();
  if (!value) invalid(node, "请填写" + node.getAttribute("aria-label") + "。");
  return value;
}

export function integer(node, max) {
  const value = required(node);
  if (!/^[1-9][0-9]*$/.test(value) || value.length > 6 || Number(value) > max) {
    invalid(node, node.getAttribute("aria-label") + "应为 1 到 " + max + " 的整数。");
  }
  return Number(value);
}

// Opening a chooser is explicit. Fetch a single page at a time and keep its
// continuation token, not a client-side copy of the registry.
export function setupPicker(run, readPage) {
  const dialog = $("#picker");
  const list = $("#choices");
  const back = $("#pick-prev"), next = $("#pick-next");
  return function choose(resource, kind, onPick) {
    const source = resource === "sources";
    $("#picker-title").textContent = source ? "选择工具来源" : "选择分组";
    list.replaceChildren();
    back.disabled = next.disabled = true;
    $("#pick-page").textContent = "";
    dialog.showModal();
    function show(pages) {
      run(dialog, async () => {
        const { data } = await readPage(resource, pages.at(-1), 10);
        const rows = data.items.map(item => {
          const name = source ? item.source_key : item.group_name;
          const config = item.config || item;
          const detail = item.server_id ? "托管 MCP · 通过服务器管理接口登记"
            : source ? kinds[config.kind] + " · " + config.endpoint_ref
            : config.enabled ? "已启用" : "已停用";
          const row = button("", () => {
            onPick(name);
            dialog.close();
          }, "pick-item");
          row.append(element("strong", name), element("span", detail));
          row.disabled = source && (Boolean(item.server_id) || config.kind !== kind);
          return row;
        });
        if (source && rows.some(r => r.disabled)) rows.unshift(element("p", "只能选择 " + kinds[kind] + " 类型的来源。"));
        list.replaceChildren(...rows);
        if (!rows.length) list.append(element("p", source ? "暂无可选来源，请先在来源管理中登记。" : "暂无可选记录。"));
        list.scrollTop = 0;
        $("#pick-page").textContent = "第 " + pages.length + " 页";
        back.disabled = pages.length === 1;
        next.disabled = !data.next_cursor;
        back.onclick = () => show(pages.slice(0, -1));
        next.onclick = () => show([...pages, data.next_cursor]);
      });
    }
    show([null]);
  };
}
