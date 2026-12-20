// JSON.parse validates grammar. These tokens let us recover the original
// object keys and numeric spellings, ignoring delimiters inside strings.
const tokens = /[{}]|("(?:[^"\\]|\\.)*")\s*(:?)|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;

function roundedNumbers(text) {
  // In engines without reviver context, even a safe integer may come from a
  // rounded decimal. Conservatively protect every occurrence of that value.
  const changed = new Set();
  for (const [, , , token] of text.matchAll(tokens)) {
    if (token && JSON.stringify(Number(token)) !== token) changed.add(Number(token));
  }
  return changed;
}

// Schemas may contain integer constants beyond Number.MAX_SAFE_INTEGER.
// Keep their original JSON tokens through editing, formatting and discovery.
export function parseJSON(text) {
  let rounded;
  return JSON.parse(text, (key, value, context) => {
    if (typeof value !== "number") return value;
    if (context?.source) {
      if (JSON.stringify(value) === context.source && Number.isSafeInteger(value)) return value;
      if (typeof JSON.rawJSON === "function") return JSON.rawJSON(context.source);
    } else {
      rounded ??= roundedNumbers(text);
      if (Number.isSafeInteger(value) && !rounded.has(value)) return value;
    }
    // Older browsers can still use the switch without serializing this field.
    return { toJSON() { throw Error("当前浏览器无法无损编辑该数值，请升级浏览器或使用 YAML 导入。"); } };
  });
}

function numericKey(value) {
  const token = JSON.isRawJSON?.(value) ? value.rawJSON : typeof value === "number" ? String(value) : null;
  if (token === null) return null;
  // Compare coefficient and exponent. JSONB expands 1e23 to an integer and
  // may retain scale. Neither conversion needs a binary approximation.
  const [mantissa, exponent = "0"] = token.split(/[eE]/);
  const [whole, fraction = ""] = mantissa.replace(/^-/, "").split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  const power = BigInt(exponent) + BigInt(digits.length - significant.length - fraction.length);
  return (mantissa.startsWith("-") ? "-" : "") + significant + "e" + power;
}

export function sameJSON(left, right) {
  if (left === right) return true;
  const a = numericKey(left), b = numericKey(right);
  if (a !== null || b !== null) return a === b;
  if (!left || !right || typeof left !== "object" || typeof right !== "object"
      || Array.isArray(left) !== Array.isArray(right)) return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length &&
    keys.every(key => Object.hasOwn(right, key) && sameJSON(left[key], right[key]));
}

export function parseObject(text) {
  let config;
  try {
    config = parseJSON(text);
  } catch (error) {
    throw Error("JSON 格式有误，请核对引号和逗号。" + error.message);
  }
  if (!text.trimStart().startsWith("{")) throw Error("配置需要填写 JSON 对象。");

  // Native parsing has checked the syntax, but duplicate keys are already
  // collapsed by the time a reviver runs. Check original string tokens in
  // each object, decoding escaped keys and skipping string values wholesale.
  const objects = [];
  for (const [token, quotedKey, colon] of text.matchAll(tokens)) {
    if (token === "{") objects.push(new Set());
    else if (token === "}") objects.pop();
    else if (colon) {
      const key = JSON.parse(quotedKey);
      const keys = objects.at(-1);
      if (keys.has(key)) throw Error("JSON 对象中存在重复的字段名，请删除重复字段后重试。");
      keys.add(key);
    }
  }
  return config;
}
