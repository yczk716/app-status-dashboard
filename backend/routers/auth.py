# -*- coding: utf-8 -*-
"""认证、会话上下文与自助改密路由。"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from backend.config import SESSION_COOKIE_NAME, SESSION_TTL_SECONDS
from backend.db import write_audit_log
from backend.deps import get_db, get_optional_user, require_user
from backend.permissions import PERMISSION_CATALOG, ROLE_DEFINITIONS, SPEND_CHANNEL_OPTIONS, serialize_user_row
from backend.security import create_session, hash_password, revoke_session, utcnow_iso, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginReq(BaseModel):
    username: str
    password: str


class ChangePwdReq(BaseModel):
    old_password: str
    new_password: str


def _auth_payload(user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not user:
        return {
            "authenticated": False,
            "user_id": None,
            "username": "",
            "display_name": "",
            "role": "guest",
            "role_label": "只读访客",
            "permissions": [],
            "spend_channels": [],
            "spend_channel_options": SPEND_CHANNEL_OPTIONS,
            "is_admin": False,
            "is_super_admin": False,
            "catalog": PERMISSION_CATALOG,
            "roles": ROLE_DEFINITIONS,
        }
    return {
        "authenticated": True,
        "user_id": user["id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "role_label": user["role_label"],
        "permissions": user["permissions"],
        "spend_channels": user["spend_channels"],
        "spend_channel_options": SPEND_CHANNEL_OPTIONS,
        "is_admin": user["is_admin"],
        "is_super_admin": user["is_super_admin"],
        "catalog": PERMISSION_CATALOG,
        "roles": ROLE_DEFINITIONS,
    }


@router.get("/me")
def auth_me(user: Optional[Dict[str, Any]] = Depends(get_optional_user)):
    return _auth_payload(user)


@router.post("/login")
def auth_login(payload: LoginReq, response: Response, conn=Depends(get_db)):
    row = conn.execute(
        """
        SELECT id, username, password_hash, display_name, role, permissions_json,
               spend_channels_json, enabled, notes, last_login_at, created_at, updated_at
        FROM admin_users
        WHERE username = ?
        """,
        (payload.username.strip(),),
    ).fetchone()
    if not row or not verify_password(payload.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    if int(row["enabled"] or 0) != 1:
        raise HTTPException(status_code=403, detail="该账号已被停用，请联系管理员启用")

    now = utcnow_iso()
    conn.execute("UPDATE admin_users SET last_login_at = ?, updated_at = ? WHERE id = ?", (now, now, row["id"]))
    token = create_session(conn, row["username"])
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=SESSION_TTL_SECONDS,
    )

    updated_row = conn.execute(
        """
        SELECT id, username, display_name, role, permissions_json,
               spend_channels_json, enabled, notes, last_login_at, created_at, updated_at
        FROM admin_users WHERE id = ?
        """,
        (row["id"],),
    ).fetchone()
    user_rec = serialize_user_row(updated_row)
    write_audit_log(
        conn, row["username"], "auth", row["id"], row["username"],
        "login", {}, {"role": user_rec["role"]}, summary=f"{user_rec['role_label']}登录系统",
    )
    conn.commit()
    return _auth_payload(user_rec)


@router.post("/logout")
def auth_logout(
    request: Request,
    response: Response,
    user: Optional[Dict[str, Any]] = Depends(get_optional_user),
    conn=Depends(get_db),
):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if user:
        write_audit_log(conn, user["username"], "auth", user["id"], user["username"], "logout", {}, {}, summary="退出系统登录")
    revoke_session(conn, token)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return _auth_payload(None)


@router.post("/change-password")
def auth_change_password(payload: ChangePwdReq, user: Dict[str, Any] = Depends(require_user), conn=Depends(get_db)):
    if len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密码长度不能少于 6 位")
    row = conn.execute("SELECT id, password_hash FROM admin_users WHERE username = ?", (user["username"],)).fetchone()
    if not row or not verify_password(payload.old_password, row["password_hash"]):
        raise HTTPException(status_code=400, detail="原密码不正确")
    now = utcnow_iso()
    conn.execute(
        "UPDATE admin_users SET password_hash = ?, updated_at = ? WHERE id = ?",
        (hash_password(payload.new_password), now, row["id"]),
    )
    write_audit_log(conn, user["username"], "auth", row["id"], user["username"], "change_password", {}, {}, summary="修改登录口令")
    conn.commit()
    return {"ok": True, "message": "密码已更新"}
