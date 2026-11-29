"""Login routes for single-user admin mode."""

from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from avmedia.config import load_config
from avmedia.web.auth import create_session, destroy_session

router = APIRouter()

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>登录 - AVmedia-nfo</title>
  <style>
    body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:#0f172a; color:#f1f5f9; display:flex; align-items:center; justify-content:center; min-height:100vh; }
    .card { background:#1e293b; border:1px solid #334155; border-radius:12px; padding:32px; width:360px; }
    h2 { margin:0 0 20px; font-size:20px; }
    label { display:block; font-size:13px; color:#94a3b8; margin-bottom:6px; }
    input { width:100%; background:#0f172a; color:#f1f5f9; border:1px solid #334155; border-radius:8px; padding:10px 12px; margin-bottom:16px; box-sizing:border-box; }
    button { width:100%; background:#3b82f6; color:#fff; border:none; padding:10px; border-radius:8px; font-size:14px; cursor:pointer; }
    button:hover { background:#2563eb; }
    .error { color:#ef4444; font-size:13px; margin-bottom:12px; }
  </style>
</head>
<body>
  <div class="card">
    <h2>管理员登录</h2>
    {% if error %}<div class="error">{{ error }}</div>{% endif %}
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
    html = LOGIN_HTML.replace("{% if error %}<div class=\"error\">{{ error }}</div>{% endif %}",
                              f'<div class="error">{error}</div>' if error else "")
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
    resp.set_cookie("avmedia_session", token, httponly=True, samesite="lax")
    return resp


@router.get("/logout")
def logout(response: Response):
    # Cookie will be cleared by client or next request
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("avmedia_session")
    return resp
