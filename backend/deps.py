# -*- coding: utf-8 -*-
"""FastAPI 通用依赖：数据库连接、多用户会话与细粒度权限校验。"""

from typing import Any, Callable, Dict, Generator, Optional

from fastapi import Depends, HTTPException, Request

from backend.config import SESSION_COOKIE_NAME
from backend.db import get_connection
from backend.permissions import PERMISSION_MAP, user_has_permission
from backend.security import get_session_user_record


def get_db() -> Generator:
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()


def get_optional_user(request: Request, conn=Depends(get_db)) -> Optional[Dict[str, Any]]:
    """返回当前已登录且启用中的用户上下文；未登录或已停用返回 None。"""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return get_session_user_record(conn, token)


def require_user(user: Optional[Dict[str, Any]] = Depends(get_optional_user)) -> Dict[str, Any]:
    """要求已登录有效账号；未登录返回 401。"""
    if not user:
        raise HTTPException(status_code=401, detail="当前未登录或会话已失效，请先登录系统账号")
    return user


def require_permission(perm: str) -> Callable[..., Dict[str, Any]]:
    """构造细粒度模块权限校验依赖：未登录返回 401，无权返回 403。"""
    perm_meta = PERMISSION_MAP.get(perm) or {}
    perm_label = perm_meta.get("label") or perm

    def _checker(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        if not user_has_permission(user, perm):
            raise HTTPException(status_code=403, detail=f"权限不足：当前账号未开通「{perm_label}」权限")
        return user

    return _checker


def require_permission_actor(perm: str) -> Callable[..., str]:
    """与 require_permission 相同校验逻辑，但直接返回用户名字符串以便审计记录与现有签名无缝衔接。"""
    perm_checker = require_permission(perm)

    def _actor(user: Dict[str, Any] = Depends(perm_checker)) -> str:
        return user["username"]

    return _actor


def require_view_permission(perm: str) -> Callable[..., Optional[Dict[str, Any]]]:
    """基础看板查看权限校验：未登录允许只读访客预览；已登录账号必须具备对应查看权限。"""
    perm_meta = PERMISSION_MAP.get(perm) or {}
    perm_label = perm_meta.get("label") or perm

    def _checker(user: Optional[Dict[str, Any]] = Depends(get_optional_user)) -> Optional[Dict[str, Any]]:
        if user is None:
            return None
        if not user_has_permission(user, perm):
            raise HTTPException(status_code=403, detail=f"权限不足：当前账号未开通「{perm_label}」查看权限")
        return user

    return _checker


def get_optional_admin(user: Optional[Dict[str, Any]] = Depends(get_optional_user)) -> Optional[str]:
    """向后兼容辅助：返回当前已登录用户名；访客返回 None。"""
    return user["username"] if user else None


def require_admin(user: Optional[Dict[str, Any]] = Depends(get_optional_user)) -> str:
    """要求管理员或具备管理/编辑权限的登录账号，未登录返回 401，纯只读账号返回 403。"""
    if not user:
        raise HTTPException(status_code=401, detail="当前为只读访客模式，请先登录授权账号")
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="权限不足：当前账号仅具备只读权限")
    return user["username"]
