"""Short-lived loopback callback for the CLI. Never log authorization responses."""

import asyncio
import secrets
import sys
import webbrowser
from urllib.parse import parse_qs, urlsplit

from kora_mcp.core.errors import GatewayError


def callback_params(target, expected):
    if not target.startswith("/oauth/callback?") or "#" in target or len(target) > 8192:
        raise ValueError
    query = parse_qs(urlsplit(target).query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
    if any(len(values) != 1 for values in query.values()):
        raise ValueError
    state = query.get("state", [""])[0]
    if not expected or not state.isascii() or not secrets.compare_digest(state, expected):
        raise ValueError
    if "error" in query:
        return None
    if not query.get("code", [""])[0]:
        raise ValueError
    return {k: query[k][0] for k in ("code", "state", "iss") if k in query}


async def authorize(api, endpoint, scopes, allowed_origin, *, extra_headers=None):
    result = asyncio.get_running_loop().create_future()
    expected = None

    async def receive(reader, writer):
        accepted = False
        try:
            async with asyncio.timeout(3):
                header = await reader.readuntil(b"\r\n\r\n")
                first, *lines = header.decode("ascii").split("\r\n")
                method, target, version = first.split()
                hosts = [line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("host:")]
                if method != "GET" or version != "HTTP/1.1" or hosts != [host] or result.done():
                    raise ValueError
                params = callback_params(target, expected)
                result.set_result(params)
                accepted = True
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        status = b"200 OK" if accepted else b"400 Bad Request"
        text = b"Return to kora-mcp to check the result." if accepted else b"Invalid callback."
        writer.write(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\nContent-Type: text/plain\r\n"
                     b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                     b"Content-Security-Policy: default-src 'none'\r\n\r\n" + text)
        writer.close()

    async with await asyncio.start_server(receive, "127.0.0.1", 0, limit=16384, start_serving=False) as listener:
        host = f"127.0.0.1:{listener.sockets[0].getsockname()[1]}"
        flow = await api("POST", "mcp-oauth/start", {
            "endpoint": endpoint, "scopes": scopes, "redirect_uri": f"http://{host}/oauth/callback",
            **({"extra_headers": extra_headers} if extra_headers else {}),
        })
        url = flow["authorization_url"]
        parsed = urlsplit(url)
        states = parse_qs(parsed.query).get("state", [])
        if (parsed.scheme != "https" or "https://" + parsed.netloc != allowed_origin or parsed.fragment
                or len(states) != 1 or not states[0].isascii() or not states[0]):
            raise GatewayError(422, "OAUTH_FLOW_INVALID", "授权网址与服务不匹配。")
        expected = states[0]
        await listener.start_serving()
        print("请在浏览器中核对授权范围，完成后返回终端。", file=sys.stderr)
        if not await asyncio.to_thread(webbrowser.open, url):
            raise GatewayError(422, "BROWSER_UNAVAILABLE", "无法打开默认浏览器，请在本机桌面终端运行。")
        try:
            params = await asyncio.wait_for(result, 590)
        except TimeoutError:
            raise GatewayError(422, "OAUTH_FLOW_INVALID", "未在有效期内收到授权，请重试。") from None
        if params is None:
            raise GatewayError(422, "AUTH_FAILED", "未获得授权，未保存连接。")
        return {"flow_id": flow["flow_id"], **params}
