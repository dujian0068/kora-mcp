import { $, element, button, validateKey, sourceLabel } from "./admin-ui.js";

function filterSchema(type) {
  if (["smallint", "integer", "bigint"].includes(type)) return { type: "integer" };
  if (type === "numeric") return { type: "string", description: "十进制字符串，例如 123.4500" };
  return { type: type === "boolean" ? "boolean" : "string" };
}

function usable(column) {
  return column.available && !["real", "double precision"].includes(column.type);
}

function available(query) {
  return query.available && query.columns.every(usable);
}

function queryDetails(query, catalog) {
  return {
    ...query, columns: query.columns.map(column => column.name),
    max_rows: catalog.max_rows, timeout_ms: catalog.timeout_ms,
  };
}

export function describeQuery(query) {
  return [
    "查询 " + query.query_id + " · " + query.schema + "." + query.table,
    "结果列 " + query.columns.join("、"),
    "筛选列 " + (query.filters.join("、") || "无"),
    "部署上限 " + query.max_rows + " 行 · 超时 " + query.timeout_ms + " ms",
  ].join("\n");
}

async function loadCatalog(api, source) {
  const path = "sources/" + validateKey(source.source_key) + "/catalog";
  const { data } = await api(path, { source });
  return data;
}

export async function readQuery(api, source, id) {
  const catalog = await loadCatalog(api, source);
  const query = catalog.queries.find(item => item.query_id === id);
  if (!query || !available(query)) throw Error("查询不可用，请先核对查询目录。");
  return queryDetails(query, catalog);
}

function draft(source, group, query, limits) {
  const filters = query.filters;
  const fields = new Map(query.columns.map(column => [column.name, filterSchema(column.type)]));
  return {
    kind: "database", source_key: source, group_name: group, description: "只读查询 " + query.query_id,
    enabled: false, side_effects: false, timeout_ms: limits.timeout_ms,
    target: {
      query_id: query.query_id, max_rows: limits.max_rows,
      params: Object.fromEntries(filters.map(key => [key, key])),
    },
    input_schema: {
      type: "object", required: filters, additionalProperties: false,
      properties: Object.fromEntries(filters.map(key => [key, fields.get(key)])),
    },
  };
}

export function setupCatalog({ run, api, openEditor }) {
  const panel = $("#catalog");
  const status = $("#catalog [role=status]");
  let source;

  function row(query, catalog) {
    const record = element("article");
    const info = element("div");
    info.append(element("code", query.query_id), element("p", query.schema + "." + query.table));
    for (const column of query.columns) {
      const field = element("span", column.name, usable(column) ? "field" : "field unavailable");
      field.append(element("small", usable(column) ? column.type : "不可用"));
      info.append(field);
    }
    info.append(element("p", query.filters.length ? "必填条件 · " + query.filters.join("、") : "无筛选条件"));
    record.append(info);
    if (available(query)) {
      record.append(button("生成工具", () => run(panel, () => {
        const group = $("#catalog-group").value.trim();
        if (!group) throw Error("请填写已登记的目标分组。");
        const config = draft(source.source_key, validateKey(group), query, catalog);
        openEditor("tools", query.query_id, config, null, {
          source_etag: source.etag, source_endpoint_ref: source.config.endpoint_ref,
          database_query: queryDetails(query, catalog),
          onSaved: ({ name }) => { status.textContent = "已保存工具 " + name + "。"; },
        });
      }), ""));
    } else {
      record.append(element("span", "查询不可用", "tag warning"));
    }
    return record;
  }

  async function load() {
    status.textContent = "正在读取授权范围内的表和字段…";
    $("#queries").replaceChildren();
    try {
      const data = await loadCatalog(api, source);
      $("#queries").replaceChildren(...data.queries.map(query => row(query, data)));
      status.textContent = data.queries.length + " 个查询 · 每次最多 " + data.max_rows + " 行 · 超时 " + data.timeout_ms + " ms";
    } catch (error) {
      status.textContent = "";
      throw error;
    }
  }

  $("#catalog form").onsubmit = event => {
    event.preventDefault();
    run(panel, load);
  };

  return record => {
    source = record;
    $("#catalog-title").textContent = "只读查询 · " + sourceLabel(source);
    $("#catalog form").reset();
    panel.showModal();
    run(panel, load);
  };
}
