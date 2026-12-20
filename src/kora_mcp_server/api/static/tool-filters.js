import { $, validateKey } from "./admin-ui.js";

// Keep only the labels and keys needed by the two menus. A tool page can
// contain a single group even when hundreds of other groups are registered.
async function collect(readPage, path, signal, visit) {
  const seen = new Set();
  let cursor = null, limit = 200;
  do {
    if (seen.has(cursor)) throw Error("筛选列表游标重复。");
    seen.add(cursor);
    const { data, size } = await readPage(path, cursor, limit, {}, { signal });
    data.items.forEach(visit);
    cursor = data.next_cursor;
    limit = size;
  } while (cursor);
}

function selectValue(select, value = "") {
  select.value = value;
  // “查看工具” can supply a key before the menu is loaded. Keep the active
  // filter visible and clearable even if its registration disappears.
  if (value && select.value !== value) select.add(new Option(value, value, false, true));
  select.title = select.selectedOptions[0]?.text || "";
}

function populate(select, choices) {
  const value = select.value;
  const options = Array.from(choices, ([key, label]) => new Option(label, key));
  options.sort((a, b) => a.text.localeCompare(b.text, "zh-CN", { numeric: true }));
  select.replaceChildren(select.options[0], ...options);
  selectValue(select, value);
}

export function setupToolFilters(readPage, apply) {
  const form = $("#filters"), group = $("#group"), source = $("#source");
  const search = $("#search"), status = $("#tool-status"), error = $("#filter-error");
  let controller;

  function reload() {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    error.textContent = "";

    async function load(select, name, fill) {
      const choices = new Map();
      select.disabled = true;
      try {
        await fill(choices);
        if (!signal.aborted) populate(select, choices);
      } catch {
        if (!signal.aborted) error.textContent += name + "选项加载失败，请刷新列表重试。";
      } finally {
        if (!signal.aborted) select.disabled = false;
      }
    }

    load(group, "分组", choices => collect(readPage, "groups", signal, item => {
      const key = item.group_name;
      choices.set(key, key + (item.config.enabled ? "" : "（已停用）"));
    }));
    load(source, "来源", async choices => {
      const managed = new Map();
      await collect(readPage, "sources", signal, ({ source_key, server_id }) => {
        choices.set(source_key, source_key);
        if (server_id) managed.set(server_id, source_key);
      });
      if (!managed.size) return;
      // The filter still sends source_key. Resolve display names in pages,
      // without loading individual server details or endpoints.
      await collect(readPage, "mcp-servers", signal, server => {
        const key = managed.get(server.id);
        if (key) choices.set(key, server.name + (server.enabled === false ? "（已停用）" : ""));
      });
    });
  }

  form.onsubmit = event => {
    event.preventDefault();
    const chosen = {};
    if (search.value.trim()) chosen.q = search.value.trim();
    if (group.value) chosen.group_name = validateKey(group.value);
    if (source.value) chosen.source_key = validateKey(source.value);
    if (status.value) chosen.enabled = status.value;
    apply(chosen);
  };
  for (const select of [group, source, status]) select.onchange = () => form.requestSubmit();
  $("#clear").onclick = () => apply({});

  function show(filters) {
    form.hidden = false;
    search.value = filters.q || "";
    selectValue(group, filters.group_name);
    selectValue(source, filters.source_key);
    status.value = filters.enabled || "";
    if (!controller) reload();
  }

  function hide() {
    controller?.abort();
    controller = null;
    form.hidden = true;
    for (const select of [group, source]) select.replaceChildren(select.options[0]);
    error.textContent = "";
  }
  return { show, hide, reload };
}
