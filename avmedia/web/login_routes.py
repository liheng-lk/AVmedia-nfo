"""Login routes for single-user admin mode."""

from __future__ import annotations

import html
import secrets
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from avmedia.config import load_config
from avmedia.web.auth import create_session, destroy_session, get_session_user

router = APIRouter()

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>登录 · AVmedia-nfo</title>
  <style>
    :root {
      --bg: #0a0e17;
      --panel: #111827;
      --border: #1f2937;
      --text: #e5e7eb;
      --muted: #9ca3af;
      --primary: #3b82f6;
      --primary-hover: #2563eb;
      --danger: #ef4444;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 40px 36px;
      width: 380px;
    }
    .logo {
      font-size: 18px;
      font-weight: 600;
      margin-bottom: 24px;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .logo-dot {
      width: 8px; height: 8px; border-radius: 50%; background: var(--primary);
    }
    h2 { font-size: 16px; font-weight: 500; margin-bottom: 20px; color: var(--muted); }
    label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; font-weight: 500; }
    input {
      width: 100%;
      background: #0a0e17;
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px 12px;
      margin-bottom: 16px;
      font-size: 14px;
    }
    input:focus { outline: none; border-color: var(--primary); }
    button {
      width: 100%;
      background: var(--primary);
      color: #fff;
      border: none;
      padding: 11px;
      border-radius: 6px;
      font-size: 14px;
      font-weight: 500;
      cursor: pointer;
    }
    button:hover { background: var(--primary-hover); }
    .error { color: var(--danger); font-size: 13px; margin-bottom: 12px; }
  </style>
</head>
<body>
  <div class="card">
    <div class="logo"><div class="logo-dot"></div>AVmedia-nfo</div>
    <h2>管理员登录</h2>
    {ERROR_PLACEHOLDER}
    <form method="post" action="/login">
      <label>用户名</label>
      <input name="username" type="text" value="{USERNAME_PLACEHOLDER}" required />
      <label>密码</label>
      <input name="password" type="password" required />
      <button type="submit">登录</button>
    </form>
  </div>
</body>
</html>
"""


def create_login_router(config_path: Optional[str | Path] = None) -> APIRouter:
    """Create login routes bound to the same configuration file as the Web application."""
    router = APIRouter()

    def _render_login(
        error: str = "",
        *,
        username: str = "admin",
        status_code: int = 200,
    ) -> HTMLResponse:
        safe_error = html.escape(error, quote=True)
        safe_username = html.escape(username, quote=True)
        body = LOGIN_HTML.replace(
            "{ERROR_PLACEHOLDER}",
            f'<div class="error">{safe_error}</div>' if safe_error else "",
        ).replace("{USERNAME_PLACEHOLDER}", safe_username)
        return HTMLResponse(body, status_code=status_code)

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, error: str = ""):
        if get_session_user(request.cookies.get("avmedia_session")):
            return RedirectResponse("/", status_code=303)

        cfg = load_config(config_path)
        username = cfg.schedule.web_username.strip() or "admin"
        if not cfg.schedule.web_password.strip():
            return _render_login(
                "管理员密码尚未配置。请在 config/config.yaml 设置 schedule.web_password，"
                "或在 Docker .env 中设置 AVMEDIA_WEB_PASSWORD。",
                username=username,
                status_code=503,
            )
        return _render_login(error, username=username)

    @router.post("/login")
    def login_submit(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
    ):
        cfg = load_config(config_path)
        expected_user = cfg.schedule.web_username.strip() or "admin"
        expected_pass = cfg.schedule.web_password.strip()

        if not expected_pass:
            return _render_login(
                "管理员密码尚未配置。请先设置 schedule.web_password 或 AVMEDIA_WEB_PASSWORD。",
                username=expected_user,
                status_code=503,
            )

        user_ok = secrets.compare_digest(username, expected_user)
        pass_ok = secrets.compare_digest(password, expected_pass)
        if not (user_ok and pass_ok):
            return RedirectResponse("/login?error=用户名或密码错误", status_code=303)

        token = create_session(expected_user)
        response = RedirectResponse("/", status_code=303)
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
        response.set_cookie(
            "avmedia_session",
            token,
            httponly=True,
            secure=request.url.scheme == "https" or forwarded_proto == "https",
            samesite="lax",
            max_age=86400 * 7,
            path="/",
        )
        return response

    @router.get("/logout")
    def logout(request: Request):
        destroy_session(request.cookies.get("avmedia_session"))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie("avmedia_session", path="/")
        return response

    return router


# Backwards-compatible router for integrations importing this module directly.
router = create_login_router()
