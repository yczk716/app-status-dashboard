# -*- coding: utf-8 -*-
"""系统角色模板与模块细粒度权限定义（单一事实来源）。"""

import json
from typing import Any, Dict, List, Optional, Tuple

# 全站模块与操作权限目录
PERMISSION_CATALOG: List[Dict[str, str]] = [
    {
        "code": "dashboard",
        "label": "总览看板",
        "group": "view",
        "description": "查看全局状态总览与最近动态",
    },
    {
        "code": "entities",
        "label": "主体与账号",
        "group": "view",
        "description": "查看主体档案与渠道开发者账号状态",
    },
    {
        "code": "apps_view",
        "label": "APP 状态总表",
        "group": "view",
        "description": "查看应用多渠道在架状态、版本号与投放判定",
    },
    {
        "code": "rectifications",
        "label": "整改与冻结台账",
        "group": "view",
        "description": "查看应用下架、冻结及整改跟进记录",
    },
    {
        "code": "apps_edit",
        "label": "台账编辑与修改",
        "group": "admin",
        "description": "修改主体/开发者账号/APP状态/AppCode/整改记录、导入导出及查看敏感密钥",
    },
    {
        "code": "spend",
        "label": "消耗报表",
        "group": "admin",
        "description": "查看、导出多渠道消耗与出价报表，管理代理账号并触发数据同步（管理权限）",
    },
    {
        "code": "inbox",
        "label": "邮件与验证码",
        "group": "admin",
        "description": "访问独立「邮件」归类判定库（含自定义规则）与「验证码」实时收码工具",
    },
    {
        "code": "sync",
        "label": "API 同步中心",
        "group": "admin",
        "description": "管理开放平台 API 与推广平台 API 凭证、OAuth 授权、手动巡检与审计日志（仅超级管理员）",
    },
    {
        "code": "users_manage",
        "label": "用户与权限管理",
        "group": "admin",
        "description": "新增、编辑、启停用户账号，分配角色与模块权限（仅超级管理员）",
    },
]

PERMISSION_MAP: Dict[str, Dict[str, str]] = {p["code"]: p for p in PERMISSION_CATALOG}
ALL_PERMISSION_CODES: Tuple[str, ...] = tuple(p["code"] for p in PERMISSION_CATALOG)
PUBLIC_VIEW_PERMISSIONS: Tuple[str, ...] = tuple(p["code"] for p in PERMISSION_CATALOG if p["group"] == "view")
ADMIN_GROUP_PERMISSIONS: Tuple[str, ...] = tuple(p["code"] for p in PERMISSION_CATALOG if p["group"] == "admin")
SUPER_ADMIN_ONLY_PERMISSIONS: Tuple[str, ...] = ("sync", "users_manage")

# 消耗报表渠道权限目录
SPEND_CHANNEL_CATALOG: Tuple[Tuple[str, str], ...] = (
    ("oppo", "OPPO"),
    ("vivo", "vivo"),
    ("huawei", "华为"),
    ("rongyao", "荣耀"),
    ("xiaomi", "小米"),
)
ALL_SPEND_CHANNELS: Tuple[str, ...] = tuple(code for code, _ in SPEND_CHANNEL_CATALOG)
SPEND_CHANNEL_OPTIONS: List[Dict[str, str]] = [
    {"code": code, "label": label} for code, label in SPEND_CHANNEL_CATALOG
]

# 预设角色模板
ROLE_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "code": "super_admin",
        "label": "超级管理员",
        "level": 100,
        "description": "拥有系统全部查看与管理权限（唯一可访问 API 同步中心、用户与权限管理的角色）。",
        "default_permissions": list(ALL_PERMISSION_CODES),
    },
    {
        "code": "admin",
        "label": "管理员",
        "level": 80,
        "description": "可查看全业务台账并编辑、访问邮件与验证码；消耗报表需单独授权，不含同步中心与用户管理。",
        "default_permissions": [*PUBLIC_VIEW_PERMISSIONS, "apps_edit", "inbox"],
    },
    {
        "code": "operator",
        "label": "运营编辑",
        "level": 40,
        "description": "可查看基础看板、编辑台账、查看邮件与验证码；不含消耗报表、同步中心与用户管理。",
        "default_permissions": [*PUBLIC_VIEW_PERMISSIONS, "apps_edit", "inbox"],
    },
    {
        "code": "viewer",
        "label": "普通成员",
        "level": 10,
        "description": "可查看基础看板（总览/主体/APP总表/整改台账）及邮件与验证码；无台账修改与管理类权限。",
        "default_permissions": [*PUBLIC_VIEW_PERMISSIONS, "inbox"],
    },
]

ROLE_MAP: Dict[str, Dict[str, Any]] = {r["code"]: r for r in ROLE_DEFINITIONS}


def get_role_label(role: Optional[str]) -> str:
    r = (role or "").strip()
    if r == "guest":
        return "只读访客"
    info = ROLE_MAP.get(r)
    return info["label"] if info else "管理员"


def normalize_role(role: Optional[str], default: str = "viewer") -> str:
    r = (role or "").strip()
    return r if r in ROLE_MAP else default


def normalize_permissions(role: str, raw_perms: Any) -> List[str]:
    """根据角色与输入权限清单规范化模块权限列表。

    - super_admin 固定拥有全量权限；
    - raw_perms 为 None 或空字符串时，回退到角色默认权限模板；
    - raw_perms 显式传入空列表 `[]` 时保留空列表，支持精确回收所有权限。
    """
    norm_role = normalize_role(role, "admin")
    if norm_role == "super_admin":
        return list(ALL_PERMISSION_CODES)

    parsed: Optional[List[str]] = None
    if raw_perms is None:
        parsed = None
    elif isinstance(raw_perms, str):
        s = raw_perms.strip()
        if not s:
            parsed = None
        else:
            try:
                loaded = json.loads(s)
                if isinstance(loaded, list):
                    parsed = [str(x).strip() for x in loaded]
            except Exception:
                parsed = None
    elif isinstance(raw_perms, (list, tuple, set)):
        parsed = [str(x).strip() for x in raw_perms]

    if parsed is None:
        base = list(ROLE_MAP[norm_role]["default_permissions"])
        return [code for code in base if code not in SUPER_ADMIN_ONLY_PERMISSIONS]

    allowed_set = set(parsed) - set(SUPER_ADMIN_ONLY_PERMISSIONS)
    return [code for code in ALL_PERMISSION_CODES if code in allowed_set]


def normalize_spend_channels(role: str, perms: List[str], raw_channels: Any) -> List[str]:
    """规范化用户的消耗报表可见渠道范围。

    - super_admin 固定拥有全渠道权限；
    - 未授予 spend 模块权限时返回空列表；
    - raw_channels 为 None 或空字符串时向后兼容，返回全渠道；
    - raw_channels 为显式空数组 `[]` 时保留空数组。
    """
    norm_role = normalize_role(role, "admin")
    if norm_role == "super_admin":
        return list(ALL_SPEND_CHANNELS)
    if "spend" not in (perms or []):
        return []

    parsed: Optional[List[str]] = None
    if raw_channels is None:
        parsed = None
    elif isinstance(raw_channels, str):
        s = raw_channels.strip()
        if not s:
            parsed = None
        else:
            try:
                loaded = json.loads(s)
                if isinstance(loaded, list):
                    parsed = [str(x).strip().lower() for x in loaded]
            except Exception:
                parsed = None
    elif isinstance(raw_channels, (list, tuple, set)):
        parsed = [str(x).strip().lower() for x in raw_channels]

    if parsed is None:
        return list(ALL_SPEND_CHANNELS)

    allowed_set = set(parsed) & set(ALL_SPEND_CHANNELS)
    return [code for code in ALL_SPEND_CHANNELS if code in allowed_set]


def serialize_user_row(row: Any) -> Dict[str, Any]:
    """将数据库 admin_users 行序列化为安全的后端用户上下文（绝不含 password_hash）。"""
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    role = normalize_role(row["role"] if "role" in keys else "admin", "admin")
    raw_perms = row["permissions_json"] if "permissions_json" in keys else ""
    perms = normalize_permissions(role, raw_perms)
    raw_spend_channels = row["spend_channels_json"] if "spend_channels_json" in keys else ""
    spend_channels = normalize_spend_channels(role, perms, raw_spend_channels)
    enabled = bool(int(row["enabled"]) if "enabled" in keys and row["enabled"] is not None else 1)
    display_name = (row["display_name"] if "display_name" in keys else "") or ""
    username = row["username"]
    is_super_admin = role == "super_admin"
    is_admin = is_super_admin or role == "admin" or any(p in ADMIN_GROUP_PERMISSIONS for p in perms)

    return {
        "id": int(row["id"]),
        "username": username,
        "display_name": display_name.strip() or username,
        "role": role,
        "role_label": get_role_label(role),
        "permissions": perms,
        "spend_channels": spend_channels,
        "enabled": enabled,
        "notes": (row["notes"] if "notes" in keys else "") or "",
        "last_login_at": (row["last_login_at"] if "last_login_at" in keys else "") or "",
        "created_at": (row["created_at"] if "created_at" in keys else "") or "",
        "updated_at": (row["updated_at"] if "updated_at" in keys else "") or "",
        "is_super_admin": is_super_admin,
        "is_admin": is_admin,
    }


def user_has_permission(user: Optional[Dict[str, Any]], perm: str) -> bool:
    """判断已登录用户是否拥有指定权限。"""
    if not user or not user.get("enabled", False):
        return False
    if user.get("role") == "super_admin" or user.get("is_super_admin"):
        return True
    return perm in (user.get("permissions") or [])


def get_user_spend_channels(user: Optional[Dict[str, Any]]) -> List[str]:
    """返回已登录用户在消耗报表下可见且可操作的渠道列表。"""
    if not user or not user.get("enabled", False):
        return []
    if user.get("role") == "super_admin" or user.get("is_super_admin"):
        return list(ALL_SPEND_CHANNELS)
    if "spend" not in (user.get("permissions") or []):
        return []
    raw_chs = user.get("spend_channels")
    return normalize_spend_channels(user.get("role") or "admin", user.get("permissions") or [], raw_chs)


def user_can_access_spend_channel(user: Optional[Dict[str, Any]], channel: str) -> bool:
    """判断用户是否可访问指定消耗渠道。"""
    ch = (channel or "").strip().lower()
    if not ch:
        return False
    return ch in get_user_spend_channels(user)
