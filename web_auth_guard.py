"""通用独立网页登录门卫与长效记住设备 Cookie 认证模块。

特性：
1. 登录一次勾选「记住这台设备」（默认勾选，最长 365 天）后，服务端下发签名 HttpOnly Cookie，
   手机或电脑关掉浏览器、隔天再开都能直接进入，不再因为 HTTP Basic Auth 缓存丢失而反复弹框。
2. 同时向下兼容 HTTP Basic Auth（如用外部客户端或浏览器直接带 Authorization 头访问，也自动放行并可顺带种下长效 Cookie）。
3. 支持同服务器不同端口/子路径独立作用域，密码一旦修改，旧设备 Cookie 自动失效。
4. 自动同时保护 HTTP 路由与 WebSocket 握手（若带有效 Cookie 或 Basic Auth 即放行）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import time
from typing import Callable, Iterable
from urllib.parse import quote

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

DEFAULT_COOKIE_TTL_SECONDS = 365 * 86400  # 记住设备默认 365 天


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _make_session_token(username: str, password: str, realm: str, expires_at: int) -> str:
    """基于账密与过期时间戳生成无需落盘的 HMAC-SHA256 签名令牌；账密一改旧令牌自动作废。"""
    key = hashlib.sha256(f"{realm}\x00{username}\x00{password}".encode("utf-8")).digest()
    payload = f"{expires_at}"
    sig = hmac.new(key, f"{realm}:{username}:{payload}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_token(token: str, username: str, password: str, realm: str) -> bool:
    if not token or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    if not exp_str.isdigit() or not sig:
        return False
    expires_at = int(exp_str)
    if expires_at < int(time.time()):
        return False
    expected = _make_session_token(username, password, realm, expires_at)
    return _const_eq(token, expected)


def _check_basic_header(auth_header: str, username: str, password: str) -> bool:
    if not auth_header or not auth_header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        if ":" not in decoded:
            return False
        u, p = decoded.split(":", 1)
        return _const_eq(u, username) and _const_eq(p, password)
    except Exception:
        return False


def _sanitize_next_path(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val or not val.startswith("/") or val.startswith("//"):
        return "/"
    if val.startswith("/_auth/"):
        return "/"
    return val


def _render_login_page(
    *,
    title: str,
    subtitle: str,
    next_path: str,
    default_username: str = "",
    error_msg: str = "",
    accent: str = "#6366f1",
) -> str:
    safe_title = html.escape(title)
    safe_sub = html.escape(subtitle)
    safe_next = html.escape(next_path, quote=True)
    safe_user = html.escape(default_username, quote=True)
    err_html = (
        f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>{safe_title} · 登录验证</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      min-height: 100%;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: radial-gradient(circle at 20% 15%, rgba(99, 102, 241, 0.22), transparent 55%),
                  radial-gradient(circle at 82% 85%, rgba(236, 72, 153, 0.16), transparent 55%),
                  #0d111a;
      color: #f3f6ff;
      display: grid;
      place-items: center;
      padding: 20px;
    }}
    .card {{
      width: 100%;
      max-width: 390px;
      background: rgba(22, 28, 42, 0.88);
      border: 1px solid rgba(255, 255, 255, 0.11);
      border-radius: 22px;
      padding: 28px 24px 24px;
      box-shadow: 0 22px 60px rgba(0, 0, 0, 0.45);
      backdrop-filter: blur(18px);
      -webkit-backdrop-filter: blur(18px);
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      padding: 4px 10px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.08);
      color: #cbd5f5;
      margin-bottom: 12px;
    }}
    h1 {{
      margin: 0;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: 0.2px;
    }}
    p.sub {{
      margin: 6px 0 20px;
      font-size: 13px;
      color: rgba(226, 232, 248, 0.68);
      line-height: 1.5;
    }}
    .field {{
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin-bottom: 14px;
    }}
    label {{
      font-size: 12.5px;
      color: rgba(235, 241, 252, 0.82);
    }}
    input[type="text"], input[type="password"] {{
      width: 100%;
      height: 44px;
      padding: 0 13px;
      border-radius: 12px;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: rgba(10, 14, 24, 0.78);
      color: #fff;
      font-size: 15px;
      outline: none;
      transition: border-color 0.16s ease, box-shadow 0.16s ease;
    }}
    input[type="text"]:focus, input[type="password"]:focus {{
      border-color: {accent};
      box-shadow: 0 0 0 3px rgba(99, 102, 241, 0.22);
    }}
    .remember {{
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      color: rgba(226, 232, 248, 0.84);
      margin: 4px 0 18px;
      cursor: pointer;
      user-select: none;
    }}
    .remember input {{
      width: 16px;
      height: 16px;
      accent-color: {accent};
    }}
    button {{
      width: 100%;
      height: 44px;
      border: none;
      border-radius: 12px;
      background: linear-gradient(135deg, {accent}, #8b5cf6);
      color: #fff;
      font-size: 15px;
      font-weight: 600;
      cursor: pointer;
      box-shadow: 0 10px 24px rgba(99, 102, 241, 0.3);
      transition: transform 0.12s ease, opacity 0.15s ease;
    }}
    button:hover {{ opacity: 0.94; }}
    button:active {{ transform: scale(0.99); }}
    .err {{
      background: rgba(239, 68, 68, 0.16);
      border: 1px solid rgba(239, 68, 68, 0.38);
      color: #fecaca;
      border-radius: 11px;
      padding: 9px 12px;
      font-size: 13px;
      margin-bottom: 14px;
    }}
    .tip {{
      margin-top: 14px;
      font-size: 11.5px;
      color: rgba(203, 213, 245, 0.52);
      text-align: center;
      line-height: 1.5;
    }}
  </style>
</head>
<body>
  <form class="card" method="post" action="/_auth/login">
    <div class="badge">🔒 私人访问保护</div>
    <h1>{safe_title}</h1>
    <p class="sub">{safe_sub}</p>
    {err_html}
    <input type="hidden" name="next" value="{safe_next}" />
    <div class="field">
      <label for="u">用户名</label>
      <input id="u" name="username" type="text" value="{safe_user}" autocomplete="username" required autofocus />
    </div>
    <div class="field">
      <label for="p">密码</label>
      <input id="p" name="password" type="password" autocomplete="current-password" required />
    </div>
    <label class="remember">
      <input type="checkbox" name="remember" value="1" checked />
      <span>记住这台设备，下次打开直接进入</span>
    </label>
    <button type="submit">验证并进入</button>
    <div class="tip">使用长效签名 Cookie 保存本设备登录状态；修改密码后旧设备自动失效。</div>
  </form>
</body>
</html>"""


class WebAuthGuard:
    """可复用于 FastAPI 的外层登录验证与记住设备守卫。"""

    def __init__(
        self,
        *,
        realm: str,
        title: str,
        subtitle: str = "输入用户名和密码后即可访问，本设备登录一次后会自动保持登录状态。",
        cookie_name: str = "astrbot_web_auth",
        accent: str = "#6366f1",
        get_credentials: Callable[[], tuple[bool, str, str]],
        exempt_paths: Iterable[str] = ("/health",),
        exempt_prefixes: Iterable[str] = (),
        remember_ttl_seconds: int = DEFAULT_COOKIE_TTL_SECONDS,
    ) -> None:
        self.realm = realm
        self.title = title
        self.subtitle = subtitle
        self.cookie_name = cookie_name
        self.accent = accent
        self.get_credentials = get_credentials
        self.exempt_paths = set(exempt_paths)
        self.exempt_prefixes = tuple(exempt_prefixes)
        self.remember_ttl_seconds = max(3600, int(remember_ttl_seconds))

    def _active_creds(self) -> tuple[bool, str, str]:
        enabled, user, pwd = self.get_credentials()
        user_s = str(user or "").strip()
        pwd_s = str(pwd or "")
        if not enabled or (not user_s and not pwd_s):
            return False, user_s, pwd_s
        return True, user_s, pwd_s

    def is_exempt_path(self, path: str) -> bool:
        if path in self.exempt_paths or path.startswith("/_auth/"):
            return True
        return any(path.startswith(prefix) for prefix in self.exempt_prefixes)

    def check_request(self, request: Request) -> tuple[bool, bool]:
        """返回 (是否通过验证, 是否来自 Basic Auth 且需要顺带种下长效 Cookie)。"""
        enabled, user, pwd = self._active_creds()
        if not enabled:
            return True, False

        cookie_val = request.cookies.get(self.cookie_name, "")
        if cookie_val and _verify_session_token(cookie_val, user, pwd, self.realm):
            return True, False

        query_token = request.query_params.get("_mt_token", "")
        if query_token and _verify_session_token(query_token, user, pwd, self.realm):
            return True, False

        if _check_basic_header(request.headers.get("authorization", ""), user, pwd):
            return True, True

        return False, False

    def check_websocket(self, websocket: WebSocket) -> bool:
        enabled, user, pwd = self._active_creds()
        if not enabled:
            return True
        cookie_val = websocket.cookies.get(self.cookie_name, "")
        if cookie_val and _verify_session_token(cookie_val, user, pwd, self.realm):
            return True
        if _check_basic_header(websocket.headers.get("authorization", ""), user, pwd):
            return True
        return False

    def issue_session_token(self, ttl_seconds: int = 86400) -> str:
        """为已鉴权请求签发带有效期的 URL 凭证（供原生下载器等无法携带 HttpOnly Cookie 的场景使用）。"""
        enabled, user, pwd = self._active_creds()
        if not enabled:
            return ""
        expires_at = int(time.time()) + max(60, int(ttl_seconds))
        return _make_session_token(user, pwd, self.realm, expires_at)

    def _set_auth_cookie(self, response: Response, username: str, password: str, remember: bool = True) -> None:
        ttl = self.remember_ttl_seconds if remember else 12 * 3600
        expires_at = int(time.time()) + ttl
        token = _make_session_token(username, password, self.realm, expires_at)
        kwargs: dict = {
            "key": self.cookie_name,
            "value": token,
            "httponly": True,
            "samesite": "lax",
            "path": "/",
        }
        if remember:
            kwargs["max_age"] = ttl
        response.set_cookie(**kwargs)

    def attach(self, app: FastAPI) -> None:
        guard = self

        @app.get("/_auth/login", response_class=HTMLResponse)
        async def _auth_login_page(request: Request, next: str = "/"):
            next_path = _sanitize_next_path(next)
            ok, _ = guard.check_request(request)
            if ok:
                return RedirectResponse(url=next_path, status_code=302)
            return HTMLResponse(
                _render_login_page(
                    title=guard.title,
                    subtitle=guard.subtitle,
                    next_path=next_path,
                    accent=guard.accent,
                ),
                headers={"Cache-Control": "no-store"},
            )

        @app.post("/_auth/login")
        async def _auth_login_submit(request: Request):
            from urllib.parse import parse_qs

            ctype = (request.headers.get("content-type") or "").lower()
            username = ""
            password = ""
            next_path = "/"
            remember = True
            is_json = "application/json" in ctype

            if is_json:
                try:
                    data = await request.json()
                except Exception:
                    data = {}
                if isinstance(data, dict):
                    username = str(data.get("username") or "").strip()
                    password = str(data.get("password") or "")
                    next_path = _sanitize_next_path(data.get("next"))
                    remember = bool(data.get("remember", True))
            else:
                raw_body = (await request.body()).decode("utf-8", errors="replace")
                parsed = parse_qs(raw_body, keep_blank_values=True)
                username = (parsed.get("username") or [""])[0].strip()
                password = (parsed.get("password") or [""])[0]
                next_path = _sanitize_next_path((parsed.get("next") or ["/"])[0])
                remember = (parsed.get("remember") or [""])[0] in ("1", "true", "on", "yes")

            enabled, exp_user, exp_pwd = guard._active_creds()
            if not enabled or (_const_eq(username, exp_user) and _const_eq(password, exp_pwd)):
                if is_json:
                    resp: Response = JSONResponse({"ok": True, "redirect": next_path})
                else:
                    resp = RedirectResponse(url=next_path, status_code=303)
                if enabled:
                    guard._set_auth_cookie(resp, exp_user, exp_pwd, remember=remember)
                resp.headers["Cache-Control"] = "no-store"
                return resp

            if is_json:
                return JSONResponse(
                    {"ok": False, "error": "用户名或密码不正确"},
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )
            return HTMLResponse(
                _render_login_page(
                    title=guard.title,
                    subtitle=guard.subtitle,
                    next_path=next_path,
                    default_username=username,
                    error_msg="用户名或密码不正确，请再试一次。",
                    accent=guard.accent,
                ),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        @app.post("/_auth/logout")
        @app.get("/_auth/logout")
        async def _auth_logout():
            resp = RedirectResponse(url="/_auth/login", status_code=302)
            resp.delete_cookie(guard.cookie_name, path="/")
            return resp

        @app.middleware("http")
        async def _web_auth_guard_middleware(request: Request, call_next):
            path = request.url.path or "/"
            if guard.is_exempt_path(path):
                return await call_next(request)

            ok, via_basic = guard.check_request(request)
            if ok:
                response = await call_next(request)
                if via_basic:
                    enabled, exp_user, exp_pwd = guard._active_creds()
                    if enabled:
                        guard._set_auth_cookie(response, exp_user, exp_pwd, remember=True)
                return response

            accept = (request.headers.get("accept") or "").lower()
            is_api = (
                path.startswith("/api/")
                or path.startswith("/ws")
                or request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
                or ("application/json" in accept and "text/html" not in accept)
            )
            if not is_api and request.method.upper() in ("GET", "HEAD"):
                target = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(
                    url=f"/_auth/login?next={quote(target, safe='/?=&')}",
                    status_code=302,
                    headers={"Cache-Control": "no-store"},
                )

            return JSONResponse(
                {"ok": False, "error": "Authentication required", "login_url": "/_auth/login"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
