import { $, element, sourceLabel, toolKey } from "./admin-ui.js";
import { sameJSON } from "./config-json.js";

const fields = { description: "描述", input_schema: "输入声明", output_schema: "输出声明" };

// Stored JSON objects may be reordered by PostgreSQL. Keep array order and
// the raw number tokens supplied by parseJSON when comparing declarations.
function display(value) {
  if (value == null) return "未声明";
  if (typeof value === "string") return value;
  return JSON.stringify(value, (_, item) => {
    if (!item || typeof item !== "object" || Array.isArray(item) || JSON.isRawJSON?.(item)) return item;
    return Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]]));
  }, 2);
}

function column(title, text) {
  const node = element("div");
  const pre = element("pre", text, "code");
  pre.tabIndex = 0;
  pre.setAttribute("aria-label", title);
  node.append(element("small", title), pre);
  return node;
}

function comparison(key, local, remote) {
  const before = display(local[key]), after = display(remote[key]);
  const label = fields[key];
  if (sameJSON(local[key], remote[key])) {
    const details = element("details");
    details.append(element("summary", label + "一致"), element("pre", before, "code"));
    return details;
  }
  const section = element("section");
  const choice = element("label", undefined, "check");
  const check = element("input");
  check.type = "checkbox";
  check.name = key;
  choice.append(check, (remote[key] == null ? "移除" : "更新") + label);
  const pair = element("div", undefined, "pair");
  pair.append(column("已登记" + label, before), column("上游" + label, after));
  section.append(choice, pair);
  return section;
}

export function setupMCPRefresh({ run, api, save, resetDiscovery }) {
  const panel = $("#mcp-refresh");
  const form = panel.querySelector("form");
  const confirm = form.querySelector("button[type=submit]");
  const diff = $("#mcp-diff");

  return async (source, item) => {
    const { name, config: remote } = item;
    const { data, etag } = await api("tools/" + toolKey(item.id));
    const local = data.config;
    if (data.id !== item.id || !etag || !source.etag || data.source_etag !== source.etag
        || data.source_endpoint_ref !== source.config.endpoint_ref
        || data.name !== name || local.kind !== "mcp" || local.source_key !== source.source_key
        || remote.source_key !== source.source_key || local.target.remote_name !== remote.target.remote_name) {
      resetDiscovery();
      throw Error("工具映射、来源或 ETag 与预览不符，请关闭窗口、刷新来源列表后重新预览。");
    }

    $("#mcp-refresh-title").textContent = "核对远程工具更新 · " + name;
    $("#mcp-binding").textContent = sourceLabel(source) + " · 上游工具 " + local.target.remote_name;
    $("#mcp-settings").textContent = "保留分组 " + local.group_name + " · 工具" + (local.enabled ? "已启用" : "已停用")
      + " · 超时 " + local.timeout_ms + " ms · " + (local.side_effects ? "有副作用" : "无副作用");
    diff.replaceChildren(...Object.keys(fields).map(key => comparison(key, local, remote)));
    const choices = [...diff.querySelectorAll("input")];
    panel.querySelector("[role=status]").textContent = choices.length
      ? "请勾选需要更新的字段。确认后立即生效，未选中的字段将保留原值。"
      : "描述和输入、输出声明均与上游一致，无需更新。";
    panel.querySelector(".error").textContent = "";
    confirm.disabled = true;
    form.onchange = () => { confirm.disabled = !choices.some(box => box.checked); };
    form.onsubmit = event => {
      event.preventDefault();
      if (confirm.disabled) return;
      run(panel, async () => {
        // Start from the reviewed record, never from the defaults for a new tool.
        const proposal = { ...local };
        for (const { name: key, checked } of choices) {
          if (!checked) continue;
          if (remote[key] == null) delete proposal[key];
          else proposal[key] = remote[key];
        }
        try {
          await save("tools", name, JSON.stringify(proposal), etag, {
            id: item.id, source_key: local.source_key, source_etag: data.source_etag, group_name: local.group_name,
          });
        } catch (error) {
          if (error.status !== 412 && error.status !== 428) throw error;
          resetDiscovery();
          confirm.disabled = true;
          for (const box of choices) box.disabled = true;
          throw Error("工具或来源已变化，请关闭窗口、刷新来源列表后重新预览。" + error.message);
        }
        panel.close();
        $("#discovery [role=status]").textContent = "已更新工具 " + name + " 的所选字段。";
      });
    };
    panel.showModal();
  };
}
