"""Login routes for single-user admin mode."""

from __future__ import annotations

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from avmedia.config import load_config
from avmedia.web.auth import create_session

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
      <input name="username" type="text" value="admin" required />
      <label>密码</label>
      <input name="password" type="password" required />
      <button type="submit">登录</button>
    </form>
  </div>
</body>
</html>
"""


@router.get("/login", response_class=HTMLResponse)
def login_page(error: str = ""):
    html = LOGIN_HTML.replace(
        "{ERROR_PLACEHOLDER}",
        f'<div class="error">{error}</div>' if error else ""
    )
    return HTMLResponse(html)


@router.post("/login")
def login_submit(
    username: str = Form(...),
    password: str = Form(...),
):
    cfg = load_config()
    expected_user = cfg.schedule.web_username.strip() or "admin"
    expected_pass = cfg.schedule.web_password.strip()

    if expected_pass and (username != expected_user or password != expected_pass):
        return RedirectResponse("/login?error=用户名或密码错误", status_code=303)

    token = create_session(username)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("avmedia_session", token, httponly=True, samesite="lax", max_age=86400 * 7)
    return resp


@router.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("avmedia_session")
    return resp
