# -*- coding: utf-8 -*-
"""用户账号与细粒度权限管理路由（仅限具备 users_manage 权限的管理员）。"""

import json
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.db import write_audit_log
from backend.deps import get_db, require_permission
from backend.permissions import (
    ALL_SPEND_CHANNELS,
    PERMISSION_CATALOG,
    ROLE_DEFINITIONS,
    ROLE_MAP,
    SPEND_CHANNEL_OPTIONS,
    normalize_permissions,
    normalize_role,
    normalize_spend_channels,
    serialize_user_row,
)
from backend.security import hash_password, revoke_user_sessions, utcnow_iso

router = APIRouter(prefix="/api/users", tags=["users"])

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")


class UserCreateReq(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "viewer"
    permissions: Optional[List[str]] = None
    spend_channels: Optional[List[str]] = None
    enabled: bool = True
    notes: str = ""


class UserPatchReq(BaseModel):
    display_name: Optional[str] = None
    role: Optional[str] = None
    permissions: Optional[List[str]] = None
    spend_channels: Optional[List[str]] = None
    enabled: Optional[bool] = None
    notes: Optional[str] = None


class ResetPwdReq(BaseModel):
    new_password: str


def _active_super_admin_count(conn, exclude_user_id: Optional[int] = None) -> int:
    if exclude_user_id is None:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM admin_users WHERE role = 'super_admin' AND enabled = 1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM admin_users WHERE role = 'super_admin' AND enabled = 1 AND id != ?",
            (exclude_user_id,),
        ).fetchone()
    return int(row["c"] or 0) if row else 0


@router.get("/meta")
def get_users_meta(actor: Dict[str, Any] = Depends(require_permission("users_manage"))):
    """返回系统权限目录与预设角色模板。"""
    return {
        "permissions": PERMISSION_CATALOG,
        "roles": ROLE_DEFINITIONS,
        "spend_channels": SPEND_CHANNEL_OPTIONS,
        "actor_role": actor["role"],
    }


@router.get("")
def list_users(
    q: str = Query(""),
    role: str = Query(""),
    enabled: str = Query(""),
    actor: Dict[str, Any] = Depends(require_permission("users_manage")),
    conn=Depends(get_db),
):
    """查询全部系统用户及其角色、模块权限和活跃会话数。"""
    now_str = utcnow_iso()
    sess_rows = conn.execute(
        "SELECT username, COUNT(*) AS c FROM sessions WHERE expires_at > ? GROUP BY username",
        (now_str,),
    ).fetchall()
    sess_map = {r["username"]: int(r["c"] or 0) for r in sess_rows}

    rows = conn.execute(
        """
        SELECT id, username, display_name, role, permissions_json, spend_channels_json, enabled,
               notes, last_login_at, created_at, updated_at
        FROM admin_users
        ORDER BY CASE role
            WHEN 'super_admin' THEN 1
            WHEN 'admin' THEN 2
            WHEN 'operator' THEN 3
            ELSE 4
        END ASC, id ASC
        """
    ).fetchall()

    all_items: List[Dict[str, Any]] = []
    for r in rows:
        item = serialize_user_row(r)
        item["active_sessions"] = sess_map.get(item["username"], 0)
        all_items.append(item)

    by_role: Dict[str, int] = {r["code"]: 0 for r in ROLE_DEFINITIONS}
    enabled_cnt = 0
    spend_cnt = 0
    for it in all_items:
        by_role[it["role"]] = by_role.get(it["role"], 0) + 1
        if it["enabled"]:
            enabled_cnt += 1
        if "spend" in it["permissions"]:
            spend_cnt += 1

    kw = q.strip().lower()
    role_filter = role.strip()
    enabled_filter = enabled.strip().lower()
    filtered = []
    for it in all_items:
        if role_filter and it["role"] != role_filter:
            continue
        if enabled_filter == "1" and not it["enabled"]:
            continue
        if enabled_filter == "0" and it["enabled"]:
            continue
        if kw and kw not in it["username"].lower() and kw not in it["display_name"].lower() and kw not in it["notes"].lower():
            continue
        filtered.append(it)

    return {
        "items": filtered,
        "summary": {
            "total": len(all_items),
            "enabled": enabled_cnt,
            "disabled": len(all_items) - enabled_cnt,
            "spend_enabled": spend_cnt,
            "by_role": by_role,
        },
        "actor": {
            "id": actor["id"],
            "username": actor["username"],
            "role": actor["role"],
            "is_super_admin": actor["is_super_admin"],
        },
    }


@router.post("")
def create_user(
    payload: UserCreateReq,
    actor: Dict[str, Any] = Depends(require_permission("users_manage")),
    conn=Depends(get_db),
):
    """新增系统用户并分配角色与模块权限。"""
    username = payload.username.strip()
    if not _USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="账号仅支持 3~32 位字母、数字、下划线、点或短横线")
    if len(payload.password or "") < 6:
        raise HTTPException(status_code=400, detail="初始密码长度不能少于 6 位")

    raw_role = (payload.role or "").strip()
    if raw_role not in ROLE_MAP:
        raise HTTPException(status_code=400, detail=f"不支持的角色类型: {raw_role}")
    if raw_role == "super_admin" and actor["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可创建超级管理员账号")

    exists = conn.execute("SELECT id FROM admin_users WHERE username = ?", (username,)).fetchone()
    if exists:
        raise HTTPException(status_code=409, detail=f"账号「{username}」已存在")

    perms = normalize_permissions(raw_role, payload.permissions)
    spend_chs = normalize_spend_channels(raw_role, perms, payload.spend_channels)
    spend_chs_json = (
        json.dumps(spend_chs, ensure_ascii=False)
        if (raw_role == "super_admin" or "spend" in perms)
        else ""
    )
    display_name = payload.display_name.strip() or username
    now = utcnow_iso()
    cur = conn.execute(
        """
        INSERT INTO admin_users (
            username, password_hash, display_name, role, permissions_json,
            spend_channels_json, enabled, notes, last_login_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
        """,
        (
            username,
            hash_password(payload.password),
            display_name,
            raw_role,
            json.dumps(perms, ensure_ascii=False),
            spend_chs_json,
            1 if payload.enabled else 0,
            payload.notes.strip(),
            now,
            now,
        ),
    )
    new_id = int(cur.lastrowid)
    created_row = conn.execute("SELECT * FROM admin_users WHERE id = ?", (new_id,)).fetchone()
    created_item = serialize_user_row(created_row)
    write_audit_log(
        conn,
        actor["username"],
        "user",
        new_id,
        username,
        "create",
        {},
        {
            "username": username,
            "display_name": display_name,
            "role": raw_role,
            "permissions": perms,
            "spend_channels": created_item["spend_channels"],
            "enabled": bool(payload.enabled),
        },
        summary=f"新增用户 {username}（角色：{created_item['role_label']}）",
    )
    conn.commit()
    created_item["active_sessions"] = 0
    return {"ok": True, "item": created_item}


@router.patch("/{user_id}")
def update_user(
    user_id: int,
    payload: UserPatchReq,
    actor: Dict[str, Any] = Depends(require_permission("users_manage")),
    conn=Depends(get_db),
):
    """修改用户显示名、角色、细粒度权限、启用状态与备注。"""
    row = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    before = serialize_user_row(row)

    if before["role"] == "super_admin" and actor["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可修改超级管理员账号")

    next_role = before["role"]
    if payload.role is not None:
        req_role = payload.role.strip()
        if req_role not in ROLE_MAP:
            raise HTTPException(status_code=400, detail=f"不支持的角色类型: {req_role}")
        if req_role == "super_admin" and actor["role"] != "super_admin":
            raise HTTPException(status_code=403, detail="仅超级管理员可授予超级管理员角色")
        next_role = req_role

    next_enabled = before["enabled"] if payload.enabled is None else bool(payload.enabled)

    if payload.permissions is not None:
        next_perms = normalize_permissions(next_role, payload.permissions)
    elif payload.role is not None and next_role != before["role"]:
        next_perms = normalize_permissions(next_role, None)
    else:
        next_perms = normalize_permissions(next_role, before["permissions"])

    if next_role == "super_admin":
        next_spend_channels = list(ALL_SPEND_CHANNELS)
    elif payload.spend_channels is not None:
        next_spend_channels = normalize_spend_channels(next_role, next_perms, payload.spend_channels)
    elif "spend" in next_perms and "spend" not in (before["permissions"] or []):
        next_spend_channels = normalize_spend_channels(next_role, next_perms, None)
    else:
        next_spend_channels = normalize_spend_channels(next_role, next_perms, before.get("spend_channels"))

    next_spend_channels_json = (
        json.dumps(next_spend_channels, ensure_ascii=False)
        if (next_role == "super_admin" or "spend" in next_perms)
        else ""
    )

    if user_id == actor["id"]:
        if not next_enabled:
            raise HTTPException(status_code=400, detail="不能停用当前正在登录的自己")
        if next_role != "super_admin" and "users_manage" not in next_perms:
            raise HTTPException(status_code=400, detail="不能移除当前账号自身的「用户与权限管理」权限")

    if before["role"] == "super_admin" and (next_role != "super_admin" or not next_enabled):
        if _active_super_admin_count(conn, exclude_user_id=user_id) == 0:
            raise HTTPException(status_code=400, detail="系统至少需要保留 1 名启用中的超级管理员")

    next_display = before["display_name"] if payload.display_name is None else (payload.display_name.strip() or before["username"])
    next_notes = before["notes"] if payload.notes is None else payload.notes.strip()
    now = utcnow_iso()

    conn.execute(
        """
        UPDATE admin_users
        SET display_name = ?, role = ?, permissions_json = ?, spend_channels_json = ?, enabled = ?, notes = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            next_display,
            next_role,
            json.dumps(next_perms, ensure_ascii=False),
            next_spend_channels_json,
            1 if next_enabled else 0,
            next_notes,
            now,
            user_id,
        ),
    )

    revoked_count = 0
    if before["enabled"] and not next_enabled:
        revoked_count = revoke_user_sessions(conn, before["username"])

    updated_row = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    after = serialize_user_row(updated_row)
    sess_row = conn.execute(
        "SELECT COUNT(*) AS c FROM sessions WHERE username = ? AND expires_at > ?",
        (after["username"], utcnow_iso()),
    ).fetchone()
    after["active_sessions"] = int(sess_row["c"] or 0) if sess_row else 0

    write_audit_log(
        conn,
        actor["username"],
        "user",
        user_id,
        before["username"],
        "update",
        {
            "display_name": before["display_name"],
            "role": before["role"],
            "permissions": before["permissions"],
            "spend_channels": before.get("spend_channels", []),
            "enabled": before["enabled"],
        },
        {
            "display_name": after["display_name"],
            "role": after["role"],
            "permissions": after["permissions"],
            "spend_channels": after.get("spend_channels", []),
            "enabled": after["enabled"],
        },
        summary=f"更新用户 {before['username']}（角色：{after['role_label']}，状态：{'启用' if after['enabled'] else '停用'}）",
    )
    conn.commit()
    return {"ok": True, "item": after, "revoked_sessions": revoked_count}


@router.post("/{user_id}/reset-password")
def reset_user_password(
    user_id: int,
    payload: ResetPwdReq,
    actor: Dict[str, Any] = Depends(require_permission("users_manage")),
    conn=Depends(get_db),
):
    """管理员重置指定用户密码，并强制其旧会话下线。"""
    if len(payload.new_password or "") < 6:
        raise HTTPException(status_code=400, detail="新密码长度不能少于 6 位")
    row = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    target = serialize_user_row(row)
    if target["role"] == "super_admin" and actor["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可重置超级管理员密码")

    now = utcnow_iso()
    conn.execute(
        "UPDATE admin_users SET password_hash = ?, updated_at = ? WHERE id = ?",
        (hash_password(payload.new_password), now, user_id),
    )
    revoked = 0
    if user_id != actor["id"]:
        revoked = revoke_user_sessions(conn, target["username"])
    write_audit_log(
        conn,
        actor["username"],
        "user",
        user_id,
        target["username"],
        "reset_password",
        {},
        {"revoked_sessions": revoked},
        summary=f"重置用户 {target['username']} 的登录密码",
    )
    conn.commit()
    return {"ok": True, "message": "密码已重置", "revoked_sessions": revoked}


@router.post("/{user_id}/revoke-sessions")
def force_logout_user(
    user_id: int,
    actor: Dict[str, Any] = Depends(require_permission("users_manage")),
    conn=Depends(get_db),
):
    """吊销指定用户全部活跃登录会话（强制下线）。"""
    row = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    target = serialize_user_row(row)
    if target["role"] == "super_admin" and actor["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可对超级管理员执行强制下线")

    revoked = revoke_user_sessions(conn, target["username"])
    write_audit_log(
        conn,
        actor["username"],
        "user",
        user_id,
        target["username"],
        "revoke_sessions",
        {},
        {"revoked_sessions": revoked},
        summary=f"强制下线用户 {target['username']}（清理 {revoked} 个会话）",
    )
    conn.commit()
    return {"ok": True, "revoked_sessions": revoked}


@router.delete("/{user_id}")
def delete_user(
    user_id: int,
    actor: Dict[str, Any] = Depends(require_permission("users_manage")),
    conn=Depends(get_db),
):
    """删除系统用户并清理其会话。"""
    if user_id == actor["id"]:
        raise HTTPException(status_code=400, detail="不能删除当前正在登录的自己")
    row = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="目标用户不存在")
    target = serialize_user_row(row)
    if target["role"] == "super_admin" and actor["role"] != "super_admin":
        raise HTTPException(status_code=403, detail="仅超级管理员可删除超级管理员账号")
    if target["role"] == "super_admin" and target["enabled"] and _active_super_admin_count(conn, exclude_user_id=user_id) == 0:
        raise HTTPException(status_code=400, detail="不能删除系统最后一位超级管理员")

    revoke_user_sessions(conn, target["username"])
    conn.execute("DELETE FROM admin_users WHERE id = ?", (user_id,))
    write_audit_log(
        conn,
        actor["username"],
        "user",
        user_id,
        target["username"],
        "delete",
        {"username": target["username"], "role": target["role"]},
        {},
        summary=f"删除用户 {target['username']}",
    )
    conn.commit()
    return {"ok": True}
