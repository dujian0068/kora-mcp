export const $ = selector => document.querySelector(selector);

export function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

export function button(text, action, className = "link") {
  const node = element("button", text, className);
  node.type = "button";
  node.onclick = action;
  return node;
}

export function pageLabel(current, size, total, seen = (current - 1) * size) {
  if (!Number.isSafeInteger(total) || total < 0) return "第 " + current + " 页";
  if (!total) return "共 0 页";
  const remaining = Math.max(1, Math.ceil((total - seen) / size));
  return "第 " + current + " 页，共 " + (current - 1 + remaining) + " 页";
}

export function validateKey(name) {
  if (typeof name !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(name)) {
    throw Error("名称限 1 至 64 位英文字母、数字、下划线或短横线。");
  }
  return name;
}

export function toolKey(id) {
  if (typeof id !== "string" || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(id)) {
    throw Error("缺少有效的工具 ID，请重新加载列表或预览。");
  }
  return id;
}

export function sourceLabel(source) {
  return source.source_key + " · " + source.config.endpoint_ref;
}

export function previewExpired(error, cursor) {
  return error.status === 412 || error.code === "PREVIEW_CHANGED" || error.code === "INVALID_CURSOR"
    || (cursor && error.status === 400);
}

export async function readText(file) {
  if (file.size > 1024 * 1024) throw Error("文件过大，请选择不超过 1 MiB 的文件。");
  const bytes = await file.arrayBuffer();
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    throw Error("文件包含无效的 UTF-8 字节，请核对编码并重新选择文件。");
  }
}
