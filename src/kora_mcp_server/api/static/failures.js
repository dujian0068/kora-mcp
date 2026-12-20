import { $, element } from "./admin-ui.js";

export function diagnosticText(row) {
  const codes = [row.cause];
  if (row.upstream_http != null) codes.push("上游 HTTP " + row.upstream_http);
  if (row.rpc_code != null) codes.push("JSON-RPC " + row.rpc_code);
  if (row.upstream_code != null) codes.push("业务码 " + row.upstream_code);
  if (row.timeout_ms != null) codes.push("时限 " + row.timeout_ms + " ms");
  return [row.stage_label + " · " + row.message, row.summary, codes.join(" · ")].filter(Boolean).join("\n");
}

function entry(row) {
  const item = element("section"), head = element("div", undefined, "actions");
  const when = new Date(row.time).toLocaleString("zh-CN", { hour12: false });
  const action = row.method === "tools/test" ? "在线测试" : "工具调用";
  head.append(element("strong", row.tool), element("small", [when, action, row.elapsed_ms + " ms"].join(" · ")));
  const gateway = "网关 HTTP " + row.status + " · " + row.failure;
  item.append(head, element("p", diagnosticText(row), "failure-reason"),
    element("p", gateway), element("code", "请求 ID " + row.request_id));
  return item;
}

export function setupFailures({ api, run }) {
  const dialog = $("#failure-history"), list = $("#failure-list"), search = $("#failure-search");
  const count = $("#failure-count");
  let rows = [];

  function render() {
    const query = search.value.trim().toLowerCase();
    const matches = rows.filter(row => !query || Object.values(row).some(value =>
      value != null && String(value).toLowerCase().includes(query)));
    count.textContent = matches.length + " 条";
    list.replaceChildren(...matches.map(entry));
    if (!matches.length) list.append(element("p", query ? "未找到匹配的记录。" : "暂无失败记录。"));
    list.scrollTop = 0;
  }
  function refresh() {
    return run(dialog, async () => {
      const { data } = await api("tool-failures");
      if (!dialog.open) return;
      rows = data.items;
      render();
    });
  }
  $("#show-failures").onclick = async () => {
    dialog.showModal();
    await refresh();
    if (dialog.open) search.focus();
  };
  search.oninput = render;
  $("#failure-refresh").onclick = refresh;
  $("#failure-close").onclick = () => dialog.close();
  dialog.onclose = () => {
    rows = [];
    search.value = count.textContent = "";
    list.replaceChildren();
  };
}
