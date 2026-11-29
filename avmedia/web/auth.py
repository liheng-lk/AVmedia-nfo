"""Single-user admin login helpers for the Web console."""

from __future__ import annotations

import secrets
from typing import Optional

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

# Simple in-memory session store (single process)
_sessions: dict[str, str] = {}  # token -> username


def create_session(username: str) -> str:
    """Create a new session token for the admin user."""
    token = secrets.token_urlsafe(32)
    _sessions[token] = username
    return token


def get_session_user(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    return _sessions.get(token)


def destroy_session(token: Optional[str]) -> None:
    if token and token in _sessions:
        del _sessions[token]


def require_login(request: Request) -> str:
    """Dependency: ensure the user is logged in as admin."""
    token = request.cookies.get("avmedia_session")
    user = get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录")
    return user
