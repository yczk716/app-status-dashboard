# -*- coding: utf-8 -*-
"""加密存储、口令哈希、Session 鉴权及访客数据脱敏工具。"""

import base64
import hashlib
import hmac
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

from backend.config import SECRET_KEY_PATH, SESSION_TTL_SECONDS
from backend.permissions import serialize_user_row

_KEY_LOCK = threading.Lock()
_CACHED_FERNET: Optional[Fernet] = None


def _get_fernet(key_path: Optional[Path] = None) -> Fernet:
    """读取或初始化 Fernet 密钥，用于敏感账号密码落盘加密。"""
    global _CACHED_FERNET
    target = key_path or SECRET_KEY_PATH
    if key_path is None and _CACHED_FERNET is not None:
        return _CACHED_FERNET
    with _KEY_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raw = target.read_bytes().strip()
        else:
            raw = Fernet.generate_key()
            target.write_bytes(raw)
        fernet = Fernet(raw)
        if key_path is None:
            _CACHED_FERNET = fernet
        return fernet


def reset_fernet_cache() -> None:
    """重置密钥缓存（主要用于测试切换密钥路径）。"""
    global _CACHED_FERNET
    _CACHED_FERNET = None


def encrypt_text(plain: Optional[str], key_path: Optional[Path] = None) -> str:
    """对称加密明文；空值返回空字符串。"""
    if plain is None or plain == "":
        return ""
    f = _get_fernet(key_path)
    return f.encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_text(token: Optional[str], key_path: Optional[Path] = None) -> str:
    """对称解密密文；空值或无法解密时安全返回空字符串或原标记。"""
    if not token:
        return ""
    f = _get_fernet(key_path)
    try:
        return f.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, Exception):
        return ""


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """使用 PBKDF2-HMAC-SHA256 哈希管理员口令。"""
    actual_salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), actual_salt, 120_000)
    return f"pbkdf2_sha256$120000${base64.b64encode(actual_salt).decode('ascii')}${base64.b64encode(dk).decode('ascii')}"


def verify_password(password: str, stored_hash: str) -> bool:
    """校验管理员口令与数据库哈希是否一致。"""
    try:
        algo, iters_str, salt_b64, dk_b64 = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(dk_b64.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def utcnow_iso() -> str:
    """返回标准 UTC/本地可比较的 ISO 时间字符串（精确到秒）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def create_session(conn, username: str) -> str:
    """签发新的管理员 Session Token 并写入数据库。"""
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=SESSION_TTL_SECONDS)
    conn.execute(
        "INSERT INTO sessions (token, username, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token, username, now.strftime("%Y-%m-%d %H:%M:%S"), expires.strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    return token


def get_session_user_record(conn, token: Optional[str]) -> Optional[Dict[str, Any]]:
    """校验 Session Token 是否有效，关联账号状态并返回完整权限上下文；停用或过期时自动吊销。"""
    if not token:
        return None
    row = conn.execute(
        """
        SELECT s.expires_at,
               u.id, u.username, u.display_name, u.role, u.permissions_json,
               u.spend_channels_json, u.enabled, u.notes, u.last_login_at, u.created_at, u.updated_at
        FROM sessions s
        LEFT JOIN admin_users u ON u.username = s.username
        WHERE s.token = ?
        """,
        (token,),
    ).fetchone()
    if not row:
        return None
    now_str = utcnow_iso()
    if row["expires_at"] <= now_str or row["id"] is None or int(row["enabled"] or 0) != 1:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
        return None
    return serialize_user_row(row)


def get_session_user(conn, token: Optional[str]) -> Optional[str]:
    """校验 Session Token 是否有效并返回用户名（兼容旧接口）。"""
    rec = get_session_user_record(conn, token)
    return rec["username"] if rec else None


def revoke_session(conn, token: Optional[str]) -> None:
    """吊销指定 Session Token。"""
    if not token:
        return
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()


def revoke_user_sessions(conn, username: str) -> int:
    """吊销指定用户的全部活跃会话（停用、重设密码或强制下线时调用）。"""
    if not username:
        return 0
    cur = conn.execute("DELETE FROM sessions WHERE username = ?", (username,))
    conn.commit()
    return cur.rowcount or 0


_PHONE_RE = re.compile(r"(?<!\d)(\d{3})\d{4}(\d{4})(?!\d)")


def mask_phone(val: Optional[str]) -> str:
    """对手机号及混合备注中的号码进行脱敏处理。"""
    if not val:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    masked = _PHONE_RE.sub(r"\1****\2", s)
    if masked == s and re.fullmatch(r"\d{5,11}", s):
        if len(s) <= 4:
            return "****"
        return s[:2] + "****" + s[-2:]
    return masked


def mask_email(val: Optional[str]) -> str:
    """对邮箱地址进行脱敏处理，如 ops001@example.com -> op***@example.com。"""
    if not val:
        return ""
    s = str(val).strip()
    if "@" not in s:
        return s[:2] + "***" if len(s) > 2 else "***"
    local, domain = s.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def mask_text_secrets(val: Optional[str]) -> str:
    """脱敏混合文本中的手机号、邮箱与密码字样，防止访客接口意外泄露。"""
    if not val:
        return ""
    s = str(val)
    s = _PHONE_RE.sub(r"\1****\2", s)
    s = re.sub(r"([A-Za-z0-9._%+-]{1,2})[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})", r"\1***@\2", s)
    s = re.sub(r"(密码\s*[：:]\s*)\S+", r"\1******", s)
    return s
