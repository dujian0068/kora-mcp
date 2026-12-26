// No cookies, persistent storage, opener access or third-party assets.
(() => {
  const query = new URLSearchParams(location.search);
  history.replaceState(null, "", location.pathname);
  const script = document.currentScript.src;
  const allowed = [new URL("../oauth/callback", script).href];
  if (location.protocol === "https:") allowed.push(new URL("./index.html", script).href);
  document.addEventListener("DOMContentLoaded", () => {
    const show = (title, message) => {
      document.querySelector("#callback-title").textContent = title;
      document.querySelector("#callback-message").textContent = message;
    };
    const invalid = () => show("未能完成授权", "请在同一浏览器的网关管理页面重新发起授权。");
    const state = query.get("state"), code = query.get("code"), iss = query.get("iss");
    if (!allowed.includes(location.href) || !window.BroadcastChannel ||
        !/^[A-Za-z0-9_-]{43}$/.test(state || "") ||
        [...query.keys()].some(key => query.getAll(key).length !== 1) ||
        query.has("error") === query.has("code") ||
        (query.has("code") && !/^[!-~]{1,4096}$/.test(code)) ||
        (query.has("iss") && (!iss || iss.length > 2048))) return invalid();
    const bridge = new BroadcastChannel("kora-oauth:" + state);
    const timeout = setTimeout(() => { bridge.close(); invalid(); }, 7000);
    bridge.onmessage = ({ data }) => {
      if (data !== "received") return;
      clearTimeout(timeout);
      bridge.close();
      show(code ? "已返回网关" : "已取消授权", "请回到原来的管理页面查看连接结果。现在可以关闭此窗口。");
      window.close();
    };
    bridge.postMessage({ state, code, iss });
  });
})();
