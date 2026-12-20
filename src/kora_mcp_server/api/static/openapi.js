import { $, element, button, readText, validateKey, sourceLabel, previewExpired } from "./admin-ui.js";
import { parseObject } from "./config-json.js";

const labels = { new: "新增", existing: "已登记", conflict: "名称冲突" };

function changes(item) {
  if (item.status === "conflict") return "请修改公开工具名后重新预览。";
  if (item.status !== "existing") return "确认后将以停用状态登记。";
  if (!item.changes.length) return "定义与已登记工具一致。";
  return "变化字段 · " + item.changes.join("、");
}

export function setupOpenAPI({ run, readPage, save }) {
  const panel = $("#openapi");
  const detail = $("#operation");
  const status = $("#openapi [role=status]");
  const submit = $("#operation-confirm");
  let source, pages, next, selection, preview;

  function reset() {
    pages = [];
    next = null;
    selection = preview = null;
    $("#operations").replaceChildren();
    $("#openapi .error").textContent = status.textContent = "";
    $("#spec-browse").textContent = "预览操作";
    $("#spec-back").hidden = true;
  }

  async function request({ cursor, size }, options) {
    const text = $("#spec").value;
    const document = text.trimStart().startsWith("{") ? parseObject(text) : text;
    return readPage("openapi/preview", cursor, size, {}, {
      method: "POST", headers: { "Content-Type": "application/json" },
      source, body: JSON.stringify({ source_key: source.source_key, document, ...options }),
    }).catch(error => {
      if (previewExpired(error, cursor)) {
        reset();
        if (detail.open) {
          submit.disabled = true;
          $("#operation-note").textContent = "预览已失效。";
          $("#openapi .error").textContent = error.message;
        }
      }
      throw error;
    });
  }

  function row(item) {
    const record = element("article");
    const info = element("div");
    const state = item.status === "conflict" ? "tag warning" : "tag";
    info.append(element("span", labels[item.status], state), element("code", item.name),
      element("p", item.method + " " + item.path), element("p", item.config.description),
      element("p", changes(item)));
    const choose = button("选择", () => run(panel, () => {
      const { method, path } = item;
      selection = { method, path, choose, conflict: item.status === "conflict" ? item.name : null };
      $("#operation-path").textContent = method + " " + path + " · " + sourceLabel(source);
      $("#operation-name").value = item.name;
      $("#operation-group").value = item.config.group_name;
      $("#operation .error").textContent = "";
      showPreview(item);
      detail.showModal();
    }), "");
    record.append(info, choose);
    return record;
  }

  async function browse(history) {
    const page = history.at(-1);
    const group_name = validateKey($("#spec-group").value.trim());
    const { data, size } = await request(page, { group_name });
    pages = [...history.slice(0, -1), { cursor: page.cursor, size }];
    next = data.next_cursor;
    $("#spec-input").open = false;
    $("#spec-back").hidden = pages.length === 1;
    $("#spec-browse").textContent = next ? "下一页" : "重新预览";
    status.textContent = "第 " + pages.length + " 页，" + data.items.length + " 项可选，"
      + data.issues.length + " 项无法转换。" + (size < page.size ? " 每页已调整为 " + size + " 条。" : "");
    $("#operations").replaceChildren(
      ...data.issues.map(issue => element("p", issue.path + " " + issue.message, "error")),
      ...data.items.map(row),
    );
    $("#operations").scrollTop = 0;
  }

  function showPreview(item) {
    const existing = item.status === "existing";
    const conflict = item.status === "conflict";
    const config = item.config;
    if (config.enabled !== false || config.kind !== "http" || config.source_key !== source.source_key
        || (existing && (!item.etag || !item.current_group || typeof item.current_enabled !== "boolean"))) {
      throw Error("预览缺少工具或来源的写入条件，请重新加载。");
    }
    // Keep the exact body and conditions shown here through the final PUT.
    const body = JSON.stringify(config, null, 2);
    preview = { item, body };
    const note = $("#operation-note");
    const impact = existing && item.current_enabled
      ? " 此工具当前启用，确认更新后将立即停用。" : existing ? " 更新后仍保持停用。" : "";
    note.classList.toggle("warning", Boolean(conflict || item.current_enabled || config.side_effects));
    note.textContent = labels[item.status] + " · " + changes(item) + impact
      + (config.side_effects ? " 该操作可能修改上游数据。" : "");
    $("#operation-config").hidden = false;
    $("#operation-config").textContent = body;
    submit.textContent = conflict ? "请先改名" : existing ? "确认更新并停用" : "确认登记";
    submit.disabled = conflict || (existing && !item.changes.length);
  }

  function invalidate() {
    if (!selection) return;
    preview = null;
    $("#operation .error").textContent = "";
    $("#operation-note").textContent = "请重新预览并核对公开名称、所属分组及配置。";
    $("#operation-config").hidden = true;
    $("#operation-config").textContent = "";
    submit.disabled = false;
    submit.textContent = "重新预览";
  }

  async function confirmOperation() {
    if (!selection) return;
    const { method, path, choose, conflict } = selection;
    const name = validateKey($("#operation-name").value.trim());
    const group_name = validateKey($("#operation-group").value.trim());
    if (name === conflict) throw Error("公开名称冲突，请修改工具名后再登记。");
    if (!preview || name !== preview.item.name || group_name !== preview.item.config.group_name) {
      invalidate();
      const { data } = await request({ size: 1 }, { operations: [{ method, path, name, group_name }] });
      const item = data.items[0];
      if (!item || item.method !== method || item.path !== path || item.name !== name || item.config.group_name !== group_name) {
        throw Error(data.issues[0]?.message || "未找到匹配的操作，请重新预览。");
      }
      showPreview(item);
      return;
    }

    const { item, body } = preview;
    if (item.status === "conflict" || submit.disabled) return;
    let result;
    try {
      result = await save("tools", name, body, item.etag, {
        id: item.id, source_key: source.source_key, source_etag: source.etag, group_name: item.current_group,
      });
    } catch (error) {
      // A changed definition or an ambiguous transport outcome must be reviewed again.
      invalidate();
      throw error;
    }
    if (!result) return;
    detail.close();
    choose.replaceWith(element("span", "已保存为 " + name, "saved"));
    status.textContent = "已保存 " + name + "。请到「工具」核对后启用。";
    selection = preview = null;
  }

  $("#spec-input").oninput = reset;
  $("#spec-file").onchange = () => run(panel, async () => {
    reset();
    const file = $("#spec-file").files[0];
    if (!file) return;
    $("#spec").value = "";
    $("#spec").value = await readText(file);
  });
  $("#spec-back").onclick = () => run(panel, () => browse(pages.slice(0, -1)));
  $("#openapi form").onsubmit = event => {
    event.preventDefault();
    const first = { cursor: null, size: Math.min(20, Number($("#limit").value)) };
    run(panel, () => browse(next ? [...pages, { cursor: next, size: pages.at(-1).size }] : [first]));
  };
  $("#operation form").oninput = invalidate;
  $("#operation form").onsubmit = event => {
    event.preventDefault();
    run(detail, confirmOperation);
  };

  return record => {
    source = record;
    $("#openapi-title").textContent = "导入 OpenAPI · " + sourceLabel(source);
    $("#openapi form").reset();
    $("#spec-input").open = true;
    reset();
    panel.showModal();
  };
}
