# -*- coding: utf-8 -*-
"""vivo 商业开放平台（Marketing API）OAuth 2.0 授权、频控平滑限速、双轨消耗与余额采集引擎。"""

import hashlib
import json
import re
import os
import secrets
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from backend.db import write_audit_log
from backend.security import decrypt_text, encrypt_text, utcnow_iso

VIVO_OAUTH_PAGE_URL = "https://open-ad.vivo.com.cn/OAuth"
VIVO_API_BASE = "https://marketing-api.vivo.com.cn"

VIVO_OAUTH_CFG_KEY = "vivo_oauth_app_config"
VIVO_OAUTH_STATES_KEY = "vivo_oauth_states"

DEFAULT_VIVO_CLIENT_ID = os.environ.get("VIVO_OAUTH_CLIENT_ID", "")
DEFAULT_VIVO_APP_NAME = "拉取数据"
DEFAULT_VIVO_REDIRECT_URI = os.environ.get("VIVO_OAUTH_REDIRECT_URI", "https://example.com/app-status/api/spend/vivo/oauth/callback")

_CN_TZ = timezone(timedelta(hours=8))
_REFRESH_LOCK = threading.Lock()

# vivo 出价方式映射（兼容旧版广告组与新版计划）
_VIVO_CHARGE_TYPE_NAMES: Dict[int, str] = {
    1: "CPM曝光",
    2: "CPC点击",
    3: "oCPC转化",
    4: "CPD下载",
    5: "oCPD转化",
    6: "唤醒",
    99: "oCPX转化",
}

# vivo 转化目标枚举映射（涵盖通用、旧版 1xx 与新版 100x）
_VIVO_CV_TYPE_NAMES: Dict[int, str] = {
    1: "激活",
    2: "注册",
    3: "付费",
    4: "留存",
    5: "关键行为",
    6: "拉活",
    7: "下单",
    8: "表单提交",
    9: "下载",
    10: "授信",
    11: "次日留存",
    12: "调起",
    13: "付费",
    14: "有效获客",
    15: "注册",
    16: "激活",
    17: "完件",
    18: "首日变现",
    19: "关键行为",
    20: "应用下载",
    21: "激活",
    22: "广告变现",
    23: "IAA变现",
    101: "激活",
    102: "安装完成",
    103: "注册",
    104: "付费",
    105: "留存",
    106: "次日留存",
    107: "拉活",
    108: "关键行为",
    109: "授信",
    110: "下单",
    111: "广告变现",
    112: "表单提交",
    1001: "激活",
    1002: "注册",
    1003: "付费",
    1004: "次日留存",
    1005: "关键行为",
    1006: "注册",
    1007: "首日变现",
    1008: "拉活",
    1009: "下载",
}

_VIVO_LEVEL_LABELS: Dict[int, str] = {
    0: "默认账号",
    1: "核心代理商",
    2: "二级代理商",
    3: "直客广告主",
}

_STRATEGY_WORDS = {
    "普通", "增效", "推荐", "搜索", "搜索三图", "通投智选", "v智投", "v+智投",
    "流量优选", "词包", "注册", "激活", "付费", "留存", "新版", "ocpd", "ocpc",
}

# 一级频控各接口平滑最小间隔（秒），兼顾全网 10 QPS / 1000 QPM 与单接口窗口限制
_PATH_MIN_INTERVALS: Dict[str, float] = {
    "/openapi/v1/ad/summary/query": 1.25,
    "/openapi/v1/adstatement/summary/query": 0.35,
    "/openapi/v1/account/spent/query": 1.25,
    "/openapi/v1/ad/plan/pageInfoByLastId": 0.22,
    "/openapi/v1/ad/group/pageInfo": 0.22,
    "/openapi/v1/account/fetch": 0.18,
    "/openapi/v1/account/fetch/account": 0.18,
}


class _VivoRateLimiter:
    """无锁阻塞槽位令牌限速器：控制全局 QPS/QPM 与分路径间隔，遇限流动态冷却退避。"""

    def __init__(self, enabled: bool = True, max_qpm: int = 650, global_min_interval: float = 0.16) -> None:
        self.enabled = enabled
        self.max_qpm = max_qpm
        self.global_min_interval = global_min_interval
        self._lock = threading.Lock()
        self._next_global_ts = 0.0
        self._next_path_ts: Dict[str, float] = {}
        self._cooldown_path_ts: Dict[str, float] = {}
        self._window_ts: deque = deque()

    def acquire(self, path: str) -> None:
        if not self.enabled:
            return
        path_interval = _PATH_MIN_INTERVALS.get(path, 0.16)
        sleep_sec = 0.0
        with self._lock:
            now = time.monotonic()
            while self._window_ts and (now - self._window_ts[0]) >= 60.0:
                self._window_ts.popleft()
            win_wait = 0.0
            if len(self._window_ts) >= self.max_qpm:
                win_wait = (self._window_ts[0] + 60.05) - now

            target = max(
                now + max(0.0, win_wait),
                self._next_global_ts,
                self._next_path_ts.get(path, 0.0),
                self._cooldown_path_ts.get(path, 0.0),
            )
            self._next_global_ts = target + self.global_min_interval
            self._next_path_ts[path] = target + path_interval
            self._window_ts.append(target)
            sleep_sec = max(0.0, target - now)
        if sleep_sec > 0.0:
            time.sleep(sleep_sec)

    def backoff(self, path: str, delay_sec: float) -> None:
        if not self.enabled:
            return
        with self._lock:
            now = time.monotonic()
            until = now + max(0.3, float(delay_sec))
            if until > self._cooldown_path_ts.get(path, 0.0):
                self._cooldown_path_ts[path] = until
            if until > self._next_global_ts:
                self._next_global_ts = until


class VivoTokenExpiredError(RuntimeError):
    """vivo Access Token 失效或过期时抛出，供调用层触发自动刷新重试。"""


def _now_cn_date() -> str:
    return datetime.now(_CN_TZ).strftime("%Y-%m-%d")


def _fmt_ms_to_cn_str(ms_val: Any) -> str:
    try:
        ms = int(ms_val or 0)
    except (ValueError, TypeError):
        return ""
    if ms <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(ms / 1000.0, tz=_CN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _fmt_dt_str(dt_val: Any) -> str:
    s = str(dt_val or "").strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return s[:4] + "****" + s[-4:]


def _resolve_vivo_cv_name(cv_type: int, charge_type: int, item_name: str = "") -> str:
    """结合 cvType 枚举、名称关键词与 chargeType 解析清晰中文转化目标。"""
    if cv_type and cv_type in _VIVO_CV_TYPE_NAMES:
        return _VIVO_CV_TYPE_NAMES[cv_type]
    name = (item_name or "").strip()
    if name:
        for kw, lbl in (
            ("次日留存", "次日留存"),
            ("首日变现", "首日变现"),
            ("广告变现", "广告变现"),
            ("IAA", "IAA变现"),
            ("注册", "注册"),
            ("激活", "激活"),
            ("付费", "付费"),
            ("留存", "留存"),
            ("关键行为", "关键行为"),
            ("下载", "下载"),
        ):
            if kw in name:
                return lbl
    return _VIVO_CHARGE_TYPE_NAMES.get(charge_type, "")


def _extract_vivo_app_name(group_or_plan_name: str) -> str:
    """从类似 '微二维码一扫-普通-推荐-注册' 的名称中提取干净应用名称。"""
    s = (group_or_plan_name or "").strip()
    if not s:
        return ""
    head = re.split(r"[-—_|]+", s, maxsplit=1)[0].strip()
    if head and head.lower() not in _STRATEGY_WORDS and not head.isdigit():
        return head
    return ""


def _kv_get_json(conn, key: str) -> Dict[str, Any]:
    row = conn.execute("SELECT value FROM kv_settings WHERE key = ?", (key,)).fetchone()
    if not row or not row["value"]:
        return {}
    try:
        obj = json.loads(row["value"])
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _kv_set_json(conn, key: str, data: Dict[str, Any]) -> None:
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, json.dumps(data, ensure_ascii=False), now),
    )


def get_vivo_oauth_app_config(conn) -> Dict[str, Any]:
    """读取 vivo 商业开放平台应用配置（未配置时返回已过审独立应用默认值，绝不硬编码 Secret）。"""
    raw = _kv_get_json(conn, VIVO_OAUTH_CFG_KEY)
    client_id = str(raw.get("client_id") or "").strip() or DEFAULT_VIVO_CLIENT_ID
    app_name = str(raw.get("app_name") or "").strip() or DEFAULT_VIVO_APP_NAME
    redirect_uri = str(raw.get("redirect_uri") or "").strip() or DEFAULT_VIVO_REDIRECT_URI
    secret_enc = str(raw.get("client_secret_enc") or "").strip()
    client_secret = decrypt_text(secret_enc) if secret_enc else ""
    return {
        "client_id": client_id,
        "app_name": app_name,
        "redirect_uri": redirect_uri,
        "client_secret": client_secret,
        "has_secret": bool(client_secret),
        "secret_masked": _mask_secret(client_secret),
        "updated_at": str(raw.get("updated_at") or ""),
    }


def save_vivo_oauth_app_config(
    conn,
    *,
    client_id: str,
    client_secret: str = "",
    redirect_uri: str = "",
    app_name: str = "",
    actor: str = "admin",
) -> Dict[str, Any]:
    """保存或更新 vivo 商业开放平台应用凭证（client_secret 经 Fernet 加密写入 kv_settings）。"""
    cid = (client_id or "").strip() or DEFAULT_VIVO_CLIENT_ID
    ruri = (redirect_uri or "").strip() or DEFAULT_VIVO_REDIRECT_URI
    aname = (app_name or "").strip() or DEFAULT_VIVO_APP_NAME
    if not cid:
        raise ValueError("client_id 不能为空")
    if not (ruri.startswith("https://") or ruri.startswith("http://")):
        raise ValueError("回调地址 redirectUri 必须以 https:// 或 http:// 开头")

    prev = _kv_get_json(conn, VIVO_OAUTH_CFG_KEY)
    prev_enc = str(prev.get("client_secret_enc") or "").strip()
    sec_clean = (client_secret or "").strip()
    secret_enc = encrypt_text(sec_clean) if sec_clean else prev_enc

    now = utcnow_iso()
    payload = {
        "client_id": cid,
        "app_name": aname,
        "redirect_uri": ruri,
        "client_secret_enc": secret_enc,
        "updated_at": now,
    }
    _kv_set_json(conn, VIVO_OAUTH_CFG_KEY, payload)
    write_audit_log(
        conn,
        actor,
        "vivo_oauth_cfg",
        None,
        cid,
        "config",
        {},
        {"client_id": cid, "app_name": aname, "redirect_uri": ruri, "has_secret": bool(secret_enc)},
        now,
    )
    conn.commit()
    return get_vivo_oauth_app_config(conn)


def create_vivo_authorize_url(conn, *, state_label: str = "", actor: str = "admin") -> Dict[str, Any]:
    """生成带随机防 CSRF state 的 vivo 商业开放平台 OAuth 2.0 授权链接（严格驼峰参数）。"""
    cfg = get_vivo_oauth_app_config(conn)
    state_val = f"v_{secrets.token_urlsafe(12)}"
    now_ts = int(time.time())
    states_map = _kv_get_json(conn, VIVO_OAUTH_STATES_KEY)
    cleaned_states = {
        k: v
        for k, v in states_map.items()
        if isinstance(v, dict) and (now_ts - int(v.get("ts") or 0)) < 7200
    }
    cleaned_states[state_val] = {
        "label": (state_label or "").strip(),
        "actor": actor,
        "ts": now_ts,
        "created_at": utcnow_iso(),
    }
    _kv_set_json(conn, VIVO_OAUTH_STATES_KEY, cleaned_states)
    conn.commit()

    authorize_url = (
        f"{VIVO_OAUTH_PAGE_URL}"
        f"?clientId={quote(cfg['client_id'], safe='')}"
        f"&state={quote(state_val, safe='')}"
        f"&redirectUri={quote(cfg['redirect_uri'], safe='')}"
    )
    return {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "state": state_val,
        "authorize_url": authorize_url,
    }


def _consume_state_label(conn, state: str) -> str:
    st = (state or "").strip()
    if not st:
        return ""
    states_map = _kv_get_json(conn, VIVO_OAUTH_STATES_KEY)
    meta = states_map.pop(st, None)
    if meta is not None:
        _kv_set_json(conn, VIVO_OAUTH_STATES_KEY, states_map)
    if isinstance(meta, dict):
        return str(meta.get("label") or "").strip()
    return st if not st.startswith("v_") else ""


def parse_vivo_token_bundle(api_key_enc: str) -> Dict[str, Any]:
    """解密并解析 vivo ad_spend_accounts.api_key_enc 中的 JSON 令牌包。"""
    if not api_key_enc:
        return {}
    plain = decrypt_text(api_key_enc)
    if not plain:
        return {}
    try:
        obj = json.loads(plain)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def format_vivo_account_meta(api_key_enc: str) -> Dict[str, Any]:
    """返回脱敏后的 vivo OAuth 令牌元信息供前端展示。"""
    bundle = parse_vivo_token_bundle(api_key_enc)
    lvl = bundle.get("account_level")
    try:
        lvl_i = int(lvl) if lvl is not None else -1
    except (ValueError, TypeError):
        lvl_i = -1
    return {
        "auth_type": bundle.get("auth_type") or "",
        "token_masked": _mask_secret(bundle.get("access_token") or ""),
        "token_expire_at": _fmt_ms_to_cn_str(bundle.get("token_date_ms")),
        "refresh_expire_at": _fmt_ms_to_cn_str(bundle.get("refresh_token_date_ms")),
        "company_name": str(bundle.get("company_name") or ""),
        "account_level": lvl_i,
        "account_level_label": _VIVO_LEVEL_LABELS.get(lvl_i, "开放平台授权"),
    }


def _is_rate_limit_payload(payload: Dict[str, Any]) -> bool:
    code = payload.get("code")
    msg = str(payload.get("message") or payload.get("msg") or "").lower()
    return (
        code in (429, "429", 40029, "40029", 70102, "70102", 70110, "70110")
        or any(k in msg for k in ("频繁", "频控", "频率", "qps", "rate", "limit"))
    )


def _is_token_expired_payload(status_code: int, payload: Dict[str, Any]) -> bool:
    if status_code == 401:
        return True
    code = payload.get("code")
    msg = str(payload.get("message") or payload.get("msg") or "").lower()
    if code in (401, "401", 40001, "40001", 10002, "10002"):
        return True
    if "token" in msg and any(k in msg for k in ("过期", "无效", "失效", "expire", "invalid", "unauth")):
        return True
    return False


def _vivo_request(
    client: httpx.Client,
    method: str,
    path: str,
    access_token: str,
    *,
    advertiser_id: str = "",
    json_body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    limiter: Optional[_VivoRateLimiter] = None,
) -> Dict[str, Any]:
    """统一发送 vivo Marketing API 请求，按接口令牌限速并在遇限流 70102/70110 时指数退避重试。"""
    last_err = ""
    for attempt in range(4):
        if limiter is not None:
            limiter.acquire(path)

        query: Dict[str, Any] = dict(params or {})
        query["access_token"] = access_token
        query["timestamp"] = int(time.time() * 1000)
        query["nonce"] = uuid.uuid4().hex[:24]
        if advertiser_id:
            query["advertiser_id"] = str(advertiser_id)

        if method.upper() == "GET":
            resp = client.get(path, params=query)
        else:
            resp = client.post(path, params=query, json=(json_body or {}))

        if resp.status_code == 429:
            last_err = f"HTTP 429 频控限制 ({path})"
            if attempt < 3:
                wait_s = 1.5 * (2 ** attempt)
                if limiter is not None:
                    limiter.backoff(path, wait_s)
                else:
                    time.sleep(0.1)
                continue
            raise RuntimeError(last_err)

        try:
            payload = resp.json()
        except Exception:
            if resp.status_code >= 500 and attempt < 3:
                if limiter is not None:
                    limiter.backoff(path, 1.0 * (2 ** attempt))
                continue
            resp.raise_for_status()
            raise RuntimeError(f"vivo 接口 {path} 返回非 JSON 响应 (HTTP {resp.status_code})")

        if _is_token_expired_payload(resp.status_code, payload):
            raise VivoTokenExpiredError(
                f"vivo access_token 已失效 (code={payload.get('code')}): {payload.get('message') or payload.get('msg') or resp.status_code}"
            )

        if _is_rate_limit_payload(payload):
            last_err = f"vivo 频控限制 (code={payload.get('code')}): {payload.get('message') or payload.get('msg')}"
            if attempt < 3:
                wait_s = 1.6 * (2 ** attempt)
                if limiter is not None:
                    limiter.backoff(path, wait_s)
                continue
            raise RuntimeError(last_err)

        if resp.status_code >= 500 and attempt < 3:
            if limiter is not None:
                limiter.backoff(path, 1.0 * (2 ** attempt))
            continue

        if resp.status_code >= 400:
            raise RuntimeError(
                f"vivo 接口 {path} HTTP {resp.status_code}: {payload.get('message') or payload.get('msg') or ''}"
            )

        if payload.get("code") not in (0, "0"):
            raise RuntimeError(
                f"vivo 接口 {path} 错误 (code={payload.get('code')}): {payload.get('message') or payload.get('msg') or '未知错误'}"
            )
        return payload

    raise RuntimeError(last_err or f"vivo 接口 {path} 调用失败")


def _detect_authorized_account(
    client: httpx.Client,
    access_token: str,
    fallback_label: str = "",
) -> Dict[str, Any]:
    """识别当前 OAuth 授权账号身份（优先查代理商信息 /account/agent/fetch，再兜底 /account/fetch）。"""
    try:
        res = _vivo_request(client, "GET", "/openapi/v1/account/agent/fetch", access_token)
        data = res.get("data") or {}
        if isinstance(data, dict) and str(data.get("uuid") or "").strip():
            lvl = int(data.get("level") if data.get("level") is not None else 2)
            name = str(data.get("name") or data.get("companyName") or fallback_label or data.get("uuid")).strip()
            return {
                "uuid": str(data.get("uuid")).strip(),
                "name": name,
                "company_name": str(data.get("companyName") or "").strip(),
                "level": lvl,
                "type": int(data.get("type") or 2),
            }
    except Exception:
        pass

    try:
        res = _vivo_request(client, "GET", "/openapi/v1/account/fetch", access_token)
        data = res.get("data") or {}
        if isinstance(data, dict) and str(data.get("uuid") or "").strip():
            lvl = int(data.get("level") if data.get("level") is not None else 3)
            name = str(data.get("showName") or data.get("name") or data.get("companyName") or fallback_label or data.get("uuid")).strip()
            return {
                "uuid": str(data.get("uuid")).strip(),
                "name": name,
                "company_name": str(data.get("companyName") or "").strip(),
                "level": lvl,
                "type": int(data.get("type") or 1),
            }
    except Exception:
        pass

    digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()[:12]
    uid = fallback_label if (fallback_label and len(fallback_label) <= 40) else f"vivo_{digest}"
    return {
        "uuid": uid,
        "name": fallback_label or uid,
        "company_name": "",
        "level": 2,
        "type": 2,
    }


def exchange_vivo_oauth_code(
    conn,
    code: str,
    *,
    state: str = "",
    actor: str = "vivo_oauth",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """使用 OAuth 2.0 回调 code 换取长效 Token，识别账号并加密写入 ad_spend_accounts（保留自定义账号名）。"""
    clean_code = (code or "").strip()
    if not clean_code:
        raise ValueError("缺少 OAuth 授权码 code")

    cfg = get_vivo_oauth_app_config(conn)
    client_id = cfg["client_id"]
    client_secret = cfg["client_secret"]
    if not client_id or not client_secret:
        raise ValueError("尚未保存 vivo 应用 Secret，请先在「消耗报表 → 账号配置」填写并保存 client_secret")

    close_client = http_client is None
    client = http_client or httpx.Client(base_url=VIVO_API_BASE, timeout=25.0, trust_env=False)
    try:
        resp = client.get(
            "/openapi/v1/oauth2/token",
            params={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "code",
                "code": clean_code,
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") not in (0, "0"):
            raise RuntimeError(
                f"vivo oauth2/token 换票失败 (code={payload.get('code')}): {payload.get('message') or payload.get('msg') or '未知错误'}"
            )
        tdata = payload.get("data") or {}
        access_token = str(tdata.get("access_token") or "").strip()
        refresh_token = str(tdata.get("refresh_token") or "").strip()
        if not access_token:
            raise RuntimeError("vivo oauth2/token 返回成功但缺少 access_token")

        token_date_ms = int(tdata.get("token_date") or 0)
        refresh_date_ms = int(tdata.get("refresh_token_date") or 0)

        label_hint = _consume_state_label(conn, state)
        identity = _detect_authorized_account(client, access_token, fallback_label=label_hint)
    finally:
        if close_client:
            client.close()

    now = utcnow_iso()
    owner_id = identity["uuid"]
    acc_name = identity["name"] or owner_id
    bundle = {
        "auth_type": "vivo_oauth2",
        "client_id": client_id,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_date_ms": token_date_ms,
        "refresh_token_date_ms": refresh_date_ms,
        "account_uuid": owner_id,
        "account_level": identity["level"],
        "account_type": identity["type"],
        "company_name": identity["company_name"],
        "authorized_at": now,
    }
    enc = encrypt_text(json.dumps(bundle, ensure_ascii=False))
    notes_str = f"{_VIVO_LEVEL_LABELS.get(identity['level'], '开放平台')} · {identity['company_name'] or owner_id}"

    conn.execute(
        """
        INSERT INTO ad_spend_accounts (
            channel, account_name, owner_id, api_id, api_key_enc,
            customer_count, notes, enabled, poll_interval_minutes,
            last_status, last_error, last_summary, created_at, updated_at
        ) VALUES ('vivo', ?, ?, ?, ?, 0, ?, 1, 120, '已授权', '', ?, ?, ?)
        ON CONFLICT(channel, owner_id) DO UPDATE SET
            account_name = CASE
                WHEN ad_spend_accounts.account_name != '' AND ad_spend_accounts.account_name != ad_spend_accounts.owner_id
                THEN ad_spend_accounts.account_name
                ELSE excluded.account_name
            END,
            api_id = excluded.api_id,
            api_key_enc = excluded.api_key_enc,
            notes = CASE WHEN ad_spend_accounts.notes != '' THEN ad_spend_accounts.notes ELSE excluded.notes END,
            enabled = 1,
            poll_interval_minutes = 120,
            last_status = '已授权',
            last_error = '',
            last_summary = excluded.last_summary,
            updated_at = excluded.updated_at
        """,
        (
            acc_name,
            owner_id,
            client_id,
            enc,
            notes_str,
            f"OAuth2 授权成功，Token 有效期至 {_fmt_ms_to_cn_str(token_date_ms) or '360天'}",
            now,
            now,
        ),
    )
    row = conn.execute("SELECT id, account_name FROM ad_spend_accounts WHERE channel = 'vivo' AND owner_id = ?", (owner_id,)).fetchone()
    acc_id = int(row["id"])
    final_name = row["account_name"] or acc_name
    write_audit_log(
        conn,
        actor,
        "ad_spend",
        acc_id,
        f"vivo:{final_name}",
        "oauth_authorize",
        {},
        {"owner_id": owner_id, "client_id": client_id, "level": identity["level"]},
        now,
    )
    conn.commit()
    return {
        "ok": True,
        "account_id": acc_id,
        "owner_id": owner_id,
        "account_name": final_name,
        "company_name": identity["company_name"],
        "account_level": identity["level"],
        "account_level_label": _VIVO_LEVEL_LABELS.get(identity["level"], "开放平台"),
        "token_expire_at": _fmt_ms_to_cn_str(token_date_ms),
        "refresh_expire_at": _fmt_ms_to_cn_str(refresh_date_ms),
    }


def refresh_vivo_access_token(
    conn,
    account_id: int,
    bundle: Dict[str, Any],
    *,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """使用 refresh_token 刷新 vivo access_token 并加锁加密回写数据库（防止并发置换断裂）。"""
    with _REFRESH_LOCK:
        row = conn.execute("SELECT api_id, api_key_enc FROM ad_spend_accounts WHERE id = ?", (account_id,)).fetchone()
        latest_bundle = parse_vivo_token_bundle(row["api_key_enc"]) if row else dict(bundle)
        if not latest_bundle:
            latest_bundle = dict(bundle)

        refresh_tok = str(latest_bundle.get("refresh_token") or "").strip()
        if not refresh_tok:
            raise RuntimeError("vivo 账号缺少 refresh_token，请重新完成一次 OAuth 授权")

        cfg = get_vivo_oauth_app_config(conn)
        client_id = str(latest_bundle.get("client_id") or (row["api_id"] if row else "") or cfg["client_id"]).strip()
        client_secret = cfg["client_secret"]
        if not client_id or not client_secret:
            raise RuntimeError("刷新 Token 失败：缺少 client_id 或 client_secret")

        close_client = http_client is None
        client = http_client or httpx.Client(base_url=VIVO_API_BASE, timeout=25.0, trust_env=False)
        try:
            resp = client.get(
                "/openapi/v1/oauth2/refreshToken",
                params={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_tok,
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") not in (0, "0"):
                raise RuntimeError(
                    f"vivo refreshToken 失败 (code={payload.get('code')}): {payload.get('message') or payload.get('msg') or '未知错误'}"
                )
            tdata = payload.get("data") or {}
            new_acc_tok = str(tdata.get("access_token") or "").strip()
            new_ref_tok = str(tdata.get("refresh_token") or refresh_tok).strip()
            if not new_acc_tok:
                raise RuntimeError("vivo refreshToken 返回缺少 access_token")

            latest_bundle["access_token"] = new_acc_tok
            latest_bundle["refresh_token"] = new_ref_tok
            if tdata.get("token_date"):
                latest_bundle["token_date_ms"] = int(tdata["token_date"])
            if tdata.get("refresh_token_date"):
                latest_bundle["refresh_token_date_ms"] = int(tdata["refresh_token_date"])
            latest_bundle["refreshed_at"] = utcnow_iso()

            now = utcnow_iso()
            enc = encrypt_text(json.dumps(latest_bundle, ensure_ascii=False))
            conn.execute(
                "UPDATE ad_spend_accounts SET api_key_enc = ?, updated_at = ? WHERE id = ?",
                (enc, now, account_id),
            )
            conn.commit()
            return latest_bundle
        finally:
            if close_client:
                client.close()


def _split_date_chunks(begin_d: str, end_d: str, max_span: int = 7) -> List[Tuple[str, str]]:
    """将日期范围按最大跨度切片（vivo 广告报表要求单次 startDate~endDate 不超过 7 天）。"""
    try:
        s_dt = datetime.strptime(begin_d[:10], "%Y-%m-%d").date()
        e_dt = datetime.strptime(end_d[:10], "%Y-%m-%d").date()
    except ValueError:
        b = begin_d.replace("-", "")[:8]
        e = end_d.replace("-", "")[:8]
        return [(b, e)]
    if s_dt > e_dt:
        s_dt, e_dt = e_dt, s_dt
    chunks: List[Tuple[str, str]] = []
    cur = s_dt
    step = max(1, int(max_span))
    while cur <= e_dt:
        chunk_end = min(cur + timedelta(days=step - 1), e_dt)
        chunks.append((cur.strftime("%Y%m%d"), chunk_end.strftime("%Y%m%d")))
        cur = chunk_end + timedelta(days=1)
    return chunks


def _haofen_to_fen(val: Any) -> int:
    """vivo 毫分转分（1元 = 100,000毫分 = 100分，故 1分 = 1000毫分）。"""
    if val is None or val == "":
        return 0
    try:
        num = float(val)
    except (ValueError, TypeError):
        return 0
    if num <= 0:
        return 0
    return max(0, int(round(num / 1000.0)))


def _yuan_to_fen(val: Any) -> int:
    """vivo 元转分（1元 = 100分）。"""
    if val is None or val == "":
        return 0
    try:
        num = float(val)
    except (ValueError, TypeError):
        return 0
    if num <= 0:
        return 0
    return max(0, int(round(num * 100.0)))


def _fetch_vivo_agency_balance(
    client: httpx.Client,
    access_token: str,
    bundle: Dict[str, Any],
    limiter: Optional[_VivoRateLimiter] = None,
) -> Optional[Dict[str, Any]]:
    """查询二代代理商总余额（/openapi/v1/account/balance/query，单位：元 -> 分）。"""
    lvl = int(bundle.get("account_level") if bundle.get("account_level") is not None else 2)
    if lvl not in (1, 2):
        return None
    res = _vivo_request(
        client,
        "GET",
        "/openapi/v1/account/balance/query",
        access_token,
        advertiser_id=str(bundle.get("account_uuid") or ""),
        limiter=limiter,
    )
    data = res.get("data") or {}
    if not isinstance(data, dict):
        return None
    cash_fen = _yuan_to_fen(data.get("cashBalance"))
    disc_fen = _yuan_to_fen(data.get("discountBalance"))
    return {
        "cash_balance_fen": cash_fen,
        "discount_balance_fen": disc_fen,
        "company_name": str(data.get("companyName") or "").strip(),
        "subaccount_pass": int(data.get("subaccountPass") or 0),
    }


def _fetch_vivo_sub_advertisers(
    client: httpx.Client,
    access_token: str,
    bundle: Dict[str, Any],
    acc: Dict[str, Any],
    limiter: Optional[_VivoRateLimiter] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """获取代理商下属已通过(status=2)的广告主列表，过滤异常/待审子户避免 60806 报错。"""
    lvl = int(bundle.get("account_level") if bundle.get("account_level") is not None else 2)
    if lvl == 3:
        return [
            {
                "uuid": str(bundle.get("account_uuid") or acc["owner_id"]),
                "name": str(acc["account_name"] or acc["owner_id"]),
                "status": 2,
                "is_direct": True,
            }
        ], 1

    advs: List[Dict[str, Any]] = []
    seen_uuids = set()
    row_count = 0
    for page_idx in range(1, 51):
        res = _vivo_request(
            client,
            "POST",
            "/openapi/v1/account/advertiser/query",
            access_token,
            json_body={"pageIndex": page_idx, "pageSize": 100},
            limiter=limiter,
        )
        data = res.get("data") or {}
        page_info = data.get("pageInfo") or {}
        if page_info.get("rowCount") is not None:
            row_count = int(page_info.get("rowCount") or 0)
        items = data.get("list") or []
        for it in items:
            uid = str(it.get("uuid") or "").strip()
            if not uid or uid in seen_uuids:
                continue
            seen_uuids.add(uid)
            st = int(it.get("status") if it.get("status") is not None else 2)
            # 仅采集状态 2(已通过) 的正常广告主，防止未完善/冻结户触发 60806 账户异常
            if st != 2:
                continue
            advs.append({
                "uuid": uid,
                "name": str(it.get("name") or uid).strip(),
                "status": st,
                "is_direct": False,
            })
        page_count = int(page_info.get("pageCount") or 1)
        if not items or page_idx >= page_count:
            break

    if not advs and lvl not in (1, 2):
        return [
            {
                "uuid": str(bundle.get("account_uuid") or acc["owner_id"]),
                "name": str(acc["account_name"] or acc["owner_id"]),
                "status": 2,
                "is_direct": True,
            }
        ], 1

    return advs, (row_count or len(advs))


def _is_vivo_plan_active(plan: Dict[str, Any]) -> bool:
    if int(plan.get("deleted") or 0) != 0:
        return False
    if plan.get("pauseState") is not None:
        try:
            return int(plan.get("pauseState")) == 0
        except (ValueError, TypeError):
            pass
    return True


def _is_vivo_old_group_active(group: Dict[str, Any]) -> bool:
    if int(group.get("deleted") or 0) != 0:
        return False
    if group.get("pauseState") is not None:
        try:
            if int(group.get("pauseState")) != 0:
                return False
        except (ValueError, TypeError):
            pass
    st = group.get("status")
    st_desc = str(group.get("statusDesc") or "").strip()
    if "投放中" in st_desc:
        return True
    if st is not None:
        try:
            return int(st) == 9
        except (ValueError, TypeError):
            pass
    return False


def _fetch_vivo_advertiser_account_info(
    client: httpx.Client,
    access_token: str,
    adv_uuid: str,
    *,
    is_direct: bool = False,
    limiter: Optional[_VivoRateLimiter] = None,
) -> Dict[str, Any]:
    """查询单个子户真实主体 companyName 与现金/虚拟金余额（毫分 -> 分）。"""
    res = _vivo_request(
        client,
        "GET",
        "/openapi/v1/account/fetch",
        access_token,
        advertiser_id="" if is_direct else adv_uuid,
        limiter=limiter,
    )
    data = res.get("data") or {}
    if not isinstance(data, dict):
        return {}
    cash_fen = _haofen_to_fen(data.get("balance"))
    disc_fen = (
        _haofen_to_fen(data.get("disAppstoreBalance"))
        + _haofen_to_fen(data.get("disFeedBalance"))
        + _haofen_to_fen(data.get("disLeagueBalance"))
        + _haofen_to_fen(data.get("disGeneralBalance"))
    )
    return {
        "company_name": str(data.get("companyName") or "").strip(),
        "show_name": str(data.get("showName") or data.get("name") or "").strip(),
        "cash_balance_fen": cash_fen,
        "discount_balance_fen": disc_fen,
        "total_balance_fen": cash_fen + disc_fen,
        "status": int(data.get("status") if data.get("status") is not None else 2),
    }


def _fetch_vivo_advertiser_new_plans(
    client: httpx.Client,
    access_token: str,
    adv_uuid: str,
    *,
    is_direct: bool = False,
    limiter: Optional[_VivoRateLimiter] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """拉取单个广告主下的新版广告计划列表（提供包名映射与新版出价条目）。"""
    plans: List[Dict[str, Any]] = []
    plan_map: Dict[str, Dict[str, Any]] = {}
    last_id = 0
    seen_last_ids = set()

    for _ in range(30):
        res = _vivo_request(
            client,
            "POST",
            "/openapi/v1/ad/plan/pageInfoByLastId",
            access_token,
            advertiser_id="" if is_direct else adv_uuid,
            json_body={"lastId": last_id, "deleted": 0, "pageSize": 100},
            limiter=limiter,
        )
        data = res.get("data") or {}
        if isinstance(data, list):
            items = data
            next_last = None
        else:
            items = data.get("data") or data.get("list") or data.get("items") or []
            next_last = data.get("lastId")
        if not items:
            break

        for p in items:
            if int(p.get("deleted") or 0) != 0:
                continue
            plans.append(p)
            pid = str(p.get("id") or "").strip()
            pname = str(p.get("name") or "").strip()
            if pid:
                plan_map[pid] = {
                    "plan_name": pname,
                    "package_name": str(p.get("appPackageName") or "").strip(),
                    "product_name": str(p.get("productName") or _extract_vivo_app_name(pname)).strip(),
                    "app_id": str(p.get("apkId") or p.get("productId") or "").strip(),
                }

        if len(items) < 100:
            break
        candidate_next = next_last if next_last is not None else items[-1].get("id")
        try:
            candidate_int = int(candidate_next or 0)
        except (ValueError, TypeError):
            break
        if candidate_int <= 0 or candidate_int == last_id or candidate_int in seen_last_ids:
            break
        seen_last_ids.add(last_id)
        last_id = candidate_int

    return plan_map, plans


def _fetch_vivo_advertiser_old_groups(
    client: httpx.Client,
    access_token: str,
    adv_uuid: str,
    *,
    is_direct: bool = False,
    limiter: Optional[_VivoRateLimiter] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """拉取单个广告主下的旧版广告组列表（/openapi/v1/ad/group/pageInfo，含包名与真实出价）。"""
    groups: List[Dict[str, Any]] = []
    group_map: Dict[str, Dict[str, Any]] = {}
    adv_arg = "" if is_direct else adv_uuid

    for page_idx in range(1, 21):
        res = _vivo_request(
            client,
            "POST",
            "/openapi/v1/ad/group/pageInfo",
            access_token,
            advertiser_id=adv_arg,
            json_body={"pageIndex": page_idx, "pageSize": 100},
            limiter=limiter,
        )
        data = res.get("data") or {}
        if isinstance(data, list):
            items = data
            page_count = 1
        else:
            items = data.get("list") or data.get("items") or data.get("data") or []
            page_info = data.get("pageInfo") or {}
            page_count = int(page_info.get("pageCount") or 1)
        if not items:
            break

        for g in items:
            if int(g.get("deleted") or 0) != 0:
                continue
            groups.append(g)
            gid = str(g.get("id") or "").strip()
            gname = str(g.get("name") or "").strip()
            pkg = str(g.get("appPackageName") or g.get("appPackage") or "").strip()
            if gid:
                group_map[gid] = {
                    "group_name": gname,
                    "package_name": pkg,
                    "app_name_hint": _extract_vivo_app_name(gname),
                }

        if len(items) < 100 or page_idx >= page_count:
            break

    return group_map, groups


def _extract_vivo_bid_summary_combined(
    new_plans: List[Dict[str, Any]],
    old_groups: List[Dict[str, Any]],
    fallback_pkg: str = "",
) -> Optional[Dict[str, Any]]:
    """合并新版广告计划与旧版广告组，提取真实目标转化出价（毫分 -> 分）与转化目标。"""
    entries: List[Dict[str, Any]] = []

    for g in old_groups or []:
        if int(g.get("deleted") or 0) != 0:
            continue
        raw_ocpx = _haofen_to_fen(g.get("ocpxPrice"))
        raw_price = _haofen_to_fen(g.get("price"))
        bid_fen = raw_ocpx if raw_ocpx > 0 else raw_price
        if bid_fen <= 0:
            continue
        cv_type = int(g.get("cvType") or 0)
        charge_type = int(g.get("chargeType") or 0)
        gname = str(g.get("name") or "").strip()
        deep_cv = int(g.get("secondCvType") or 0)
        entries.append({
            "id": g.get("id"),
            "name": gname,
            "package_name": str(g.get("appPackageName") or g.get("appPackage") or "").strip(),
            "app_id": "",
            "bid_fen": bid_fen,
            "cv_type": cv_type or charge_type,
            "ocpc_name": _resolve_vivo_cv_name(cv_type, charge_type, gname),
            "deep_cv_name": _resolve_vivo_cv_name(deep_cv, 0, "") if deep_cv else "",
            "deep_bid_fen": _haofen_to_fen(g.get("secondOcpxPrice")),
            "active": _is_vivo_old_group_active(g),
            "status_text": str(g.get("statusDesc") or ("投放中" if _is_vivo_old_group_active(g) else "已暂停")).strip(),
            "sort_key": int(g.get("modifyDate") or g.get("id") or 0),
        })

    for p in new_plans or []:
        if int(p.get("deleted") or 0) != 0:
            continue
        bid_fen = _haofen_to_fen(p.get("price"))
        if bid_fen <= 0:
            continue
        cv_type = int(p.get("cvType") or 0)
        charge_type = int(p.get("chargeType") or 0)
        pname = str(p.get("name") or "").strip()
        deep_cv = int(p.get("secondCvType") or 0)
        is_act = _is_vivo_plan_active(p)
        entries.append({
            "id": p.get("id"),
            "name": pname,
            "package_name": str(p.get("appPackageName") or "").strip(),
            "app_id": str(p.get("apkId") or p.get("productId") or "").strip(),
            "bid_fen": bid_fen,
            "cv_type": cv_type or charge_type,
            "ocpc_name": _resolve_vivo_cv_name(cv_type, charge_type, pname),
            "deep_cv_name": _resolve_vivo_cv_name(deep_cv, 0, "") if deep_cv else "",
            "deep_bid_fen": _haofen_to_fen(p.get("secondOcpxPrice")),
            "active": is_act,
            "status_text": "投放中" if is_act else "已暂停",
            "sort_key": int(p.get("id") or 0),
        })

    if not entries:
        return None

    active_entries = [e for e in entries if e["active"]]
    chosen = active_entries or entries
    chosen_sorted = sorted(chosen, key=lambda e: (e["sort_key"], int(e["id"] or 0)), reverse=True)
    top = chosen_sorted[0]

    prices = [e["bid_fen"] for e in chosen_sorted]
    min_fen = min(prices)
    max_fen = max(prices)
    target_fen = top["bid_fen"]
    bid_display = f"¥{min_fen / 100:.2f}" if min_fen == max_fen else f"¥{min_fen / 100:.2f}~¥{max_fen / 100:.2f}"

    pkg = next((e["package_name"] for e in chosen_sorted if e["package_name"]), "") or fallback_pkg
    app_id = next((e["app_id"] for e in chosen_sorted if e["app_id"]), "")
    compact_groups = [
        {
            "id": e["id"],
            "name": e["name"],
            "bid_fen": e["bid_fen"],
            "ocpc": e["ocpc_name"] or top["ocpc_name"],
            "status": e["status_text"],
        }
        for e in chosen_sorted[:12]
    ]

    return {
        "package_name": pkg,
        "app_id": app_id,
        "target_bid_fen": target_fen,
        "min_bid_fen": min_fen,
        "max_bid_fen": max_fen,
        "ocpc_type": top["cv_type"],
        "ocpc_type_name": top["ocpc_name"] or "-",
        "deep_ocpc_type_name": top["deep_cv_name"],
        "deep_bid_fen": top["deep_bid_fen"],
        "active_group_count": len(active_entries),
        "total_group_count": len(entries),
        "bid_display": bid_display,
        "sample_group_name": top["name"],
        "groups_json": json.dumps(compact_groups, ensure_ascii=False),
    }


def _fetch_vivo_advertiser_report(
    client: httpx.Client,
    access_token: str,
    adv_uuid: str,
    begin_d: str,
    end_d: str,
    *,
    has_new_plans: bool,
    has_old_groups: bool,
    include_today: bool,
    plan_map: Dict[str, Dict[str, Any]],
    group_map: Dict[str, Dict[str, Any]],
    fallback_pkg: str = "",
    fallback_app_name: str = "",
    is_direct: bool = False,
    allow_empty_fallback: bool = False,
    limiter: Optional[_VivoRateLimiter] = None,
) -> List[Dict[str, Any]]:
    """按需双轨拉取单个广告主分日与今日小时实时消耗。

    1. 仅当 has_new_plans=True 时调 /ad/summary/query（历史日用 DAY，今日用 HOUR）；
    2. 仅当 has_old_groups=True 时调 /adstatement/summary/query (level=GROUP, DAY)；
    3. 空户不盲调 /account/spent/query 消除无效 70102 频控（单测兼容 allow_empty_fallback）。
    """
    adv_arg = "" if is_direct else adv_uuid
    normalized: List[Dict[str, Any]] = []
    today_str = _now_cn_date()
    today_ymd = today_str.replace("-", "")
    yest_str = (datetime.strptime(today_str, "%Y-%m-%d").date() - timedelta(days=1)).strftime("%Y-%m-%d")

    # 1. 新版广告报表 (/openapi/v1/ad/summary/query, level=PLAN)
    if has_new_plans:
        # 1A. 历史日维度（DAY，不含今天）
        hist_end = min(end_d, yest_str) if end_d >= today_str else end_d
        if begin_d <= hist_end:
            for s_ymd, e_ymd in _split_date_chunks(begin_d, hist_end, max_span=7):
                last_id = ""
                for _ in range(30):
                    body: Dict[str, Any] = {
                        "startDate": s_ymd,
                        "endDate": e_ymd,
                        "summaryType": "DAY",
                        "level": "PLAN",
                        "pageSize": 200,
                        "indexNameList": [
                            "showCount",
                            "clickCount",
                            "downloadCount",
                            "activateCount",
                            "registerCount",
                            "spent",
                        ],
                    }
                    if last_id:
                        body["lastId"] = last_id
                    res = _vivo_request(
                        client,
                        "POST",
                        "/openapi/v1/ad/summary/query",
                        access_token,
                        advertiser_id=adv_arg,
                        json_body=body,
                        limiter=limiter,
                    )
                    data = res.get("data") or {}
                    items = data.get("items") or data.get("list") or []
                    for it in items:
                        pid = str(it.get("planId") or "").strip()
                        p_info = plan_map.get(pid) or {}
                        pkg = str(
                            it.get("appPackageName")
                            or it.get("packageName")
                            or it.get("appPackage")
                            or p_info.get("package_name")
                            or fallback_pkg
                            or ""
                        ).strip()
                        raw_app = str(
                            it.get("productName")
                            or it.get("appName")
                            or p_info.get("product_name")
                            or _extract_vivo_app_name(it.get("planName") or "")
                            or fallback_app_name
                        ).strip()
                        normalized.append({
                            "report_date": _fmt_dt_str(it.get("reportDate")),
                            "package_name": pkg,
                            "raw_app_name": raw_app,
                            "cost_fen": _yuan_to_fen(it.get("spent")),
                            "expose": int(it.get("showCount") or 0),
                            "click": int(it.get("clickCount") or 0),
                            "download": int(it.get("downloadCount") or it.get("cDownloadCount") or 0),
                            "convert_active": int(it.get("activateCount") or it.get("cActivateCount") or it.get("normalActivateCount") or 0),
                            "convert_register": int(it.get("registerCount") or it.get("cRegisterCount") or it.get("backRegisterCount") or 0),
                        })
                    nxt = str(data.get("lastId") or "").strip()
                    if not items or len(items) < 200 or not nxt or nxt == last_id:
                        break
                    last_id = nxt

        # 1B. 今日实时消耗（HOUR 维度）
        if include_today and begin_d <= today_str <= end_d:
            last_id = ""
            for _ in range(30):
                body = {
                    "startDate": today_ymd,
                    "endDate": today_ymd,
                    "summaryType": "HOUR",
                    "level": "PLAN",
                    "pageSize": 200,
                    "indexNameList": [
                        "showCount",
                        "clickCount",
                        "downloadCount",
                        "activateCount",
                        "registerCount",
                        "spent",
                    ],
                }
                if last_id:
                    body["lastId"] = last_id
                res = _vivo_request(
                    client,
                    "POST",
                    "/openapi/v1/ad/summary/query",
                    access_token,
                    advertiser_id=adv_arg,
                    json_body=body,
                    limiter=limiter,
                )
                data = res.get("data") or {}
                items = data.get("items") or data.get("list") or []
                for it in items:
                    pid = str(it.get("planId") or "").strip()
                    p_info = plan_map.get(pid) or {}
                    pkg = str(
                        it.get("appPackageName")
                        or it.get("packageName")
                        or it.get("appPackage")
                        or p_info.get("package_name")
                        or fallback_pkg
                        or ""
                    ).strip()
                    raw_app = str(
                        it.get("productName")
                        or it.get("appName")
                        or p_info.get("product_name")
                        or _extract_vivo_app_name(it.get("planName") or "")
                        or fallback_app_name
                    ).strip()
                    rdate = _fmt_dt_str(it.get("reportDate") or it.get("reportTime") or today_str) or today_str
                    normalized.append({
                        "report_date": rdate,
                        "package_name": pkg,
                        "raw_app_name": raw_app,
                        "cost_fen": _yuan_to_fen(it.get("spent")),
                        "expose": int(it.get("showCount") or 0),
                        "click": int(it.get("clickCount") or 0),
                        "download": int(it.get("downloadCount") or it.get("cDownloadCount") or 0),
                        "convert_active": int(it.get("activateCount") or it.get("cActivateCount") or it.get("normalActivateCount") or 0),
                        "convert_register": int(it.get("registerCount") or it.get("cRegisterCount") or it.get("backRegisterCount") or 0),
                    })
                nxt = str(data.get("lastId") or "").strip()
                if not items or len(items) < 200 or not nxt or nxt == last_id:
                    break
                last_id = nxt

    # 2. 旧版广告组报表 (/openapi/v1/adstatement/summary/query, level=GROUP, spent 单位=元)
    if has_old_groups:
        for s_ymd, e_ymd in _split_date_chunks(begin_d, end_d, max_span=7):
            last_id = ""
            for _ in range(30):
                body = {
                    "startDate": s_ymd,
                    "endDate": e_ymd,
                    "summaryType": "DAY",
                    "level": "GROUP",
                    "pageSize": 200,
                }
                if last_id:
                    body["lastId"] = last_id
                res = _vivo_request(
                    client,
                    "POST",
                    "/openapi/v1/adstatement/summary/query",
                    access_token,
                    advertiser_id=adv_arg,
                    json_body=body,
                    limiter=limiter,
                )
                data = res.get("data") or {}
                items = data.get("items") or data.get("list") or []
                for it in items:
                    gid = str(it.get("groupId") or "").strip()
                    g_info = group_map.get(gid) or {}
                    pkg = str(it.get("appPackage") or it.get("appPackageName") or g_info.get("package_name") or fallback_pkg or "").strip()
                    raw_app = str(
                        it.get("appName")
                        or g_info.get("app_name_hint")
                        or _extract_vivo_app_name(it.get("groupName") or it.get("campaignName") or "")
                        or fallback_app_name
                    ).strip()
                    reg_cnt = max(
                        int(it.get("registerCount") or 0),
                        int(it.get("backRegisterCount") or 0),
                        int(it.get("registerC") or 0),
                    )
                    act_cnt = max(
                        int(it.get("activateCount") or 0),
                        int(it.get("normalActivateCount") or 0),
                        int(it.get("backActivateCount") or 0),
                        int(it.get("activateC") or 0),
                    )
                    normalized.append({
                        "report_date": _fmt_dt_str(it.get("reportDate")),
                        "package_name": pkg,
                        "raw_app_name": raw_app,
                        "cost_fen": _yuan_to_fen(it.get("spent")),
                        "expose": int(it.get("showCount") or 0),
                        "click": int(it.get("clickCount") or 0),
                        "download": int(it.get("downloadCount") or it.get("cDownloadCount") or 0),
                        "convert_active": act_cnt,
                        "convert_register": reg_cnt,
                    })
                nxt = str(data.get("lastId") or "").strip()
                if not items or len(items) < 200 or not nxt or nxt == last_id:
                    break
                last_id = nxt

    if normalized:
        return normalized

    # 3. 兜底仅用于有计划/组却异常无明细，或单测 Mock 环境显式验证 account/spent/query
    if has_new_plans or has_old_groups or allow_empty_fallback:
        for s_ymd, e_ymd in _split_date_chunks(begin_d, end_d, max_span=7):
            s_dash = f"{s_ymd[:4]}-{s_ymd[4:6]}-{s_ymd[6:8]}"
            e_dash = f"{e_ymd[:4]}-{e_ymd[4:6]}-{e_ymd[6:8]}"
            last_id = ""
            for _ in range(20):
                body = {
                    "startDate": s_dash,
                    "endDate": e_dash,
                    "summaryType": "DAY",
                    "pageSize": 200,
                }
                if last_id:
                    body["lastId"] = last_id
                res = _vivo_request(
                    client,
                    "POST",
                    "/openapi/v1/account/spent/query",
                    access_token,
                    advertiser_id=adv_arg,
                    json_body=body,
                    limiter=limiter,
                )
                data = res.get("data") or {}
                items = data.get("items") or data.get("list") or []
                for it in items:
                    pkg = str(it.get("appPackage") or it.get("appPackageName") or fallback_pkg or "").strip()
                    normalized.append({
                        "report_date": _fmt_dt_str(it.get("reportDate")),
                        "package_name": pkg,
                        "raw_app_name": fallback_app_name,
                        "cost_fen": _haofen_to_fen(it.get("spent")),
                        "expose": int(it.get("showCount") or 0),
                        "click": int(it.get("clickCount") or 0),
                        "download": int(it.get("downloadCount") or 0),
                        "convert_active": 0,
                        "convert_register": 0,
                    })
                nxt = str(data.get("lastId") or "").strip()
                if not items or len(items) < 200 or not nxt or nxt == last_id:
                    break
                last_id = nxt

    return normalized


def _fetch_one_advertiser_bundle(
    client: httpx.Client,
    access_token: str,
    adv: Dict[str, Any],
    begin_d: str,
    end_d: str,
    *,
    include_today: bool = True,
    fetch_report: bool = True,
    fetch_plans: bool = True,
    allow_empty_fallback: bool = False,
    limiter: Optional[_VivoRateLimiter] = None,
) -> Dict[str, Any]:
    adv_uuid = adv["uuid"]
    is_direct = bool(adv.get("is_direct"))
    acct_info: Dict[str, Any] = {}
    plan_map: Dict[str, Dict[str, Any]] = {}
    new_plans: List[Dict[str, Any]] = []
    group_map: Dict[str, Dict[str, Any]] = {}
    old_groups: List[Dict[str, Any]] = []
    bid_summary: Optional[Dict[str, Any]] = None
    report_items: List[Dict[str, Any]] = []
    err_msg = ""

    try:
        acct_info = _fetch_vivo_advertiser_account_info(
            client, access_token, adv_uuid, is_direct=is_direct, limiter=limiter
        )
    except VivoTokenExpiredError:
        raise
    except Exception:
        acct_info = {}

    fallback_pkg = ""
    fallback_app_name = ""
    if fetch_plans:
        try:
            plan_map, new_plans = _fetch_vivo_advertiser_new_plans(
                client, access_token, adv_uuid, is_direct=is_direct, limiter=limiter
            )
        except VivoTokenExpiredError:
            raise
        except Exception as exc:
            err_msg = str(exc)[:200]

        try:
            group_map, old_groups = _fetch_vivo_advertiser_old_groups(
                client, access_token, adv_uuid, is_direct=is_direct, limiter=limiter
            )
        except VivoTokenExpiredError:
            raise
        except Exception as exc:
            if not err_msg:
                err_msg = str(exc)[:200]

        fallback_pkg = (
            next((v["package_name"] for v in group_map.values() if v.get("package_name")), "")
            or next((v["package_name"] for v in plan_map.values() if v.get("package_name")), "")
        )
        fallback_app_name = (
            next((v["app_name_hint"] for v in group_map.values() if v.get("app_name_hint")), "")
            or next((v["product_name"] for v in plan_map.values() if v.get("product_name")), "")
        )
        bid_summary = _extract_vivo_bid_summary_combined(new_plans, old_groups, fallback_pkg=fallback_pkg)

    if fetch_report:
        try:
            report_items = _fetch_vivo_advertiser_report(
                client,
                access_token,
                adv_uuid,
                begin_d,
                end_d,
                has_new_plans=bool(new_plans),
                has_old_groups=bool(old_groups),
                include_today=include_today,
                plan_map=plan_map,
                group_map=group_map,
                fallback_pkg=fallback_pkg,
                fallback_app_name=fallback_app_name,
                is_direct=is_direct,
                allow_empty_fallback=allow_empty_fallback,
                limiter=limiter,
            )
        except VivoTokenExpiredError:
            raise
        except Exception as exc:
            if not err_msg:
                err_msg = str(exc)[:200]

    return {
        "adv": adv,
        "acct_info": acct_info,
        "fallback_pkg": fallback_pkg,
        "fallback_app_name": fallback_app_name,
        "bid_summary": bid_summary,
        "report_items": report_items,
        "error": err_msg,
    }


def sync_vivo_account(
    conn,
    acc: Dict[str, Any],
    begin_d: str,
    end_d: str,
    *,
    include_today: bool = True,
    matcher: Optional[Dict[str, Dict[str, Any]]] = None,
    sync_bids: bool = True,
    actor: str = "spend_sync",
    max_workers: int = 2,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """同步单个已授权 vivo 账号的二代总余额、子账户余额、真实主体、分日消耗与目标转化出价。"""
    from backend.services.ad_spend import (
        _build_local_app_matcher,
        _resolve_match,
        ensure_spend_balance_schema,
        ensure_spend_bids_table,
    )

    ensure_spend_bids_table(conn)
    ensure_spend_balance_schema(conn)
    acc_id = int(acc["id"])
    acc_name = str(acc.get("account_name") or acc.get("owner_id") or "")
    bundle = parse_vivo_token_bundle(acc.get("api_key_enc") or "")
    access_token = str(bundle.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError(f"vivo 账号 {acc_name} 缺少有效的 OAuth access_token，请重新授权")

    if matcher is None:
        matcher = _build_local_app_matcher(conn, "vivo")

    exp_ms = int(bundle.get("token_date_ms") or 0)
    if exp_ms > 0 and (exp_ms - int(time.time() * 1000)) < 7 * 86400 * 1000:
        try:
            bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
            access_token = str(bundle.get("access_token") or "").strip()
        except Exception:
            pass

    limiter = _VivoRateLimiter(enabled=(http_client is None))
    close_client = http_client is None
    client = http_client or httpx.Client(
        base_url=VIVO_API_BASE,
        timeout=25.0,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(8, max_workers * 3), max_keepalive_connections=max(4, max_workers)),
    )

    agency_bal: Optional[Dict[str, Any]] = None
    try:
        try:
            advs, total_adv_cnt = _fetch_vivo_sub_advertisers(client, access_token, bundle, acc, limiter=limiter)
        except VivoTokenExpiredError:
            bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
            access_token = str(bundle.get("access_token") or "").strip()
            advs, total_adv_cnt = _fetch_vivo_sub_advertisers(client, access_token, bundle, acc, limiter=limiter)

        try:
            agency_bal = _fetch_vivo_agency_balance(client, access_token, bundle, limiter=limiter)
        except VivoTokenExpiredError:
            bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
            access_token = str(bundle.get("access_token") or "").strip()
            agency_bal = _fetch_vivo_agency_balance(client, access_token, bundle, limiter=limiter)
        except Exception:
            agency_bal = None

        adv_results: List[Dict[str, Any]] = []
        allow_mock_fallback = http_client is not None
        if http_client is not None or len(advs) <= 1 or max_workers <= 1:
            for adv in advs:
                try:
                    adv_results.append(
                        _fetch_one_advertiser_bundle(
                            client,
                            access_token,
                            adv,
                            begin_d,
                            end_d,
                            include_today=include_today,
                            fetch_report=True,
                            fetch_plans=True,
                            allow_empty_fallback=allow_mock_fallback,
                            limiter=limiter,
                        )
                    )
                except VivoTokenExpiredError:
                    bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
                    access_token = str(bundle.get("access_token") or "").strip()
                    adv_results.append(
                        _fetch_one_advertiser_bundle(
                            client,
                            access_token,
                            adv,
                            begin_d,
                            end_d,
                            include_today=include_today,
                            fetch_report=True,
                            fetch_plans=True,
                            allow_empty_fallback=allow_mock_fallback,
                            limiter=limiter,
                        )
                    )
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {
                    pool.submit(
                        _fetch_one_advertiser_bundle,
                        client,
                        access_token,
                        adv,
                        begin_d,
                        end_d,
                        include_today=include_today,
                        fetch_report=True,
                        fetch_plans=True,
                        allow_empty_fallback=allow_mock_fallback,
                        limiter=limiter,
                    ): adv
                    for adv in advs
                }
                retry_advs: List[Dict[str, Any]] = []
                for fut in as_completed(futs):
                    adv = futs[fut]
                    try:
                        adv_results.append(fut.result())
                    except VivoTokenExpiredError:
                        retry_advs.append(adv)
                    except Exception as exc:
                        adv_results.append({
                            "adv": adv,
                            "acct_info": {},
                            "fallback_pkg": "",
                            "fallback_app_name": "",
                            "bid_summary": None,
                            "report_items": [],
                            "error": str(exc)[:200],
                        })
                if retry_advs:
                    bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
                    access_token = str(bundle.get("access_token") or "").strip()
                    for adv in retry_advs:
                        adv_results.append(
                            _fetch_one_advertiser_bundle(
                                client,
                                access_token,
                                adv,
                                begin_d,
                                end_d,
                                include_today=include_today,
                                fetch_report=True,
                                fetch_plans=True,
                                allow_empty_fallback=allow_mock_fallback,
                                limiter=limiter,
                            )
                        )
    finally:
        if close_client:
            client.close()

    # 聚合写 SQLite
    now = utcnow_iso()
    today_str = _now_cn_date()
    agency_company = str(bundle.get("company_name") or "").strip()
    acc_owner_id = str(acc.get("owner_id") or bundle.get("agency_uuid") or "").strip()
    agg_rows: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    bids_to_upsert: List[Tuple[str, Dict[str, Any]]] = []
    non_empty_pkg_dates: set = set()
    sub_real_info: Dict[str, Dict[str, Any]] = {}
    sub_bal_total_fen = 0

    for res in adv_results:
        adv = res["adv"]
        sub_oid = adv["uuid"]
        sub_oname = adv["name"]
        acct_info = res.get("acct_info") or {}
        # 严格只取子户真实公司名，绝不回退成代理商公司名
        real_cname = str(acct_info.get("company_name") or "").strip()
        fb_pkg = str(res.get("fallback_pkg") or "").strip()
        fb_app = str(res.get("fallback_app_name") or "").strip()

        sub_match = _resolve_match(matcher, sub_oid, sub_oname, fb_pkg, fb_app, real_cname)
        cash_fen = int(acct_info.get("cash_balance_fen") or 0)
        disc_fen = int(acct_info.get("discount_balance_fen") or 0)
        tot_fen = cash_fen + disc_fen
        is_self_agency = bool(acc_owner_id and sub_oid == acc_owner_id)
        fetch_failed_no_info = bool(res.get("error") and not acct_info)
        if not is_self_agency and not fetch_failed_no_info:
            sub_bal_total_fen += tot_fen

        sub_real_info[sub_oid] = {
            "sub_owner_name": sub_oname,
            "company_name": real_cname or sub_match["company_name"],
            "package_name": sub_match["package_name"],
            "matched_app_name": sub_match["matched_app_name"],
            "entity_id": sub_match["entity_id"],
            "entity_name": sub_match["entity_name"] or real_cname,
            "app_code": sub_match["app_code"],
            "listing_status": sub_match["listing_status"],
            "cash_balance_fen": cash_fen,
            "discount_balance_fen": disc_fen,
            "total_balance_fen": tot_fen,
            "account_status": int(acct_info.get("status") if acct_info.get("status") is not None else adv.get("status") or 2),
        }

        # 守卫：二代户自身绝不写入子账户表；单子户抓取失败时不以 0 覆盖原余额
        if not is_self_agency:
            if fetch_failed_no_info:
                conn.execute(
                    "UPDATE ad_spend_sub_balances SET synced_at = ?, updated_at = ? WHERE channel = 'vivo' AND account_id = ? AND sub_owner_id = ?",
                    (now, now, acc_id, sub_oid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO ad_spend_sub_balances (
                        channel, account_id, sub_owner_id, sub_owner_name, company_name,
                        package_name, matched_app_name, entity_id, entity_name,
                        cash_balance_fen, discount_balance_fen, total_balance_fen, account_status,
                        synced_at, updated_at
                    ) VALUES ('vivo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(channel, account_id, sub_owner_id) DO UPDATE SET
                        sub_owner_name = excluded.sub_owner_name,
                        company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE ad_spend_sub_balances.company_name END,
                        package_name = CASE WHEN excluded.package_name != '' THEN excluded.package_name ELSE ad_spend_sub_balances.package_name END,
                        matched_app_name = excluded.matched_app_name,
                        entity_id = COALESCE(excluded.entity_id, ad_spend_sub_balances.entity_id),
                        entity_name = CASE WHEN excluded.entity_name != '' THEN excluded.entity_name ELSE ad_spend_sub_balances.entity_name END,
                        cash_balance_fen = excluded.cash_balance_fen,
                        discount_balance_fen = excluded.discount_balance_fen,
                        total_balance_fen = excluded.total_balance_fen,
                        account_status = excluded.account_status,
                        synced_at = excluded.synced_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        acc_id,
                        sub_oid,
                        sub_oname,
                        real_cname or sub_match["company_name"],
                        sub_match["package_name"],
                        sub_match["matched_app_name"],
                        sub_match["entity_id"],
                        sub_match["entity_name"] or real_cname,
                        cash_fen,
                        disc_fen,
                        tot_fen,
                        sub_real_info[sub_oid]["account_status"],
                        now,
                        now,
                    ),
                )

        for it in res["report_items"]:
            cost_fen = int(it.get("cost_fen") or 0)
            expose = int(it.get("expose") or 0)
            click = int(it.get("click") or 0)
            download = int(it.get("download") or 0)
            act_cnt = int(it.get("convert_active") or 0)
            reg_cnt = int(it.get("convert_register") or 0)
            if cost_fen == 0 and expose == 0 and click == 0 and download == 0:
                continue

            stat_date = str(it.get("report_date") or "").strip()
            if not stat_date:
                continue
            if stat_date == today_str and not include_today:
                continue

            pkg = str(it.get("package_name") or "").strip()
            raw_app = str(it.get("raw_app_name") or "").strip()
            if pkg:
                non_empty_pkg_dates.add((stat_date, sub_oid))

            key = (stat_date, sub_oid, pkg)
            slot = agg_rows.get(key)
            if slot is None:
                slot = {
                    "stat_date": stat_date,
                    "is_realtime": 1 if stat_date == today_str else 0,
                    "sub_owner_id": sub_oid,
                    "sub_owner_name": sub_oname,
                    "company_name": real_cname,
                    "raw_app_name": raw_app,
                    "package_name": pkg,
                    "balance_fen": tot_fen,
                    "cost_fen": 0,
                    "expose": 0,
                    "click": 0,
                    "download": 0,
                    "convert_active": 0,
                    "convert_register": 0,
                }
                agg_rows[key] = slot
            if raw_app and not slot["raw_app_name"]:
                slot["raw_app_name"] = raw_app
            slot["cost_fen"] += cost_fen
            slot["expose"] += expose
            slot["click"] += click
            slot["download"] += download
            slot["convert_active"] += act_cnt
            slot["convert_register"] += reg_cnt

        if sync_bids and res.get("bid_summary"):
            bids_to_upsert.append((sub_oid, res["bid_summary"]))

    if acc_owner_id:
        conn.execute(
            "DELETE FROM ad_spend_sub_balances WHERE channel = 'vivo' AND account_id = ? AND sub_owner_id = ?",
            (acc_id, acc_owner_id),
        )
    if len(advs) >= int(total_adv_cnt or 0):
        conn.execute(
            "DELETE FROM ad_spend_sub_balances WHERE channel = 'vivo' AND account_id = ? AND synced_at != ?",
            (acc_id, now),
        )

    for stat_date, sub_oid in non_empty_pkg_dates:
        conn.execute(
            "DELETE FROM ad_spend_daily WHERE channel = 'vivo' AND account_id = ? AND stat_date = ? AND sub_owner_id = ? AND package_name = ''",
            (acc_id, stat_date, sub_oid),
        )

    upserted_settled = 0
    upserted_today = 0
    total_settled_fen = 0
    total_today_fen = 0

    for slot in agg_rows.values():
        m = _resolve_match(
            matcher,
            slot["sub_owner_id"],
            slot["sub_owner_name"],
            slot["package_name"],
            slot["raw_app_name"],
            slot["company_name"],
        )
        is_rt = int(slot["is_realtime"])
        cost_fen = int(slot["cost_fen"])
        if is_rt:
            upserted_today += 1
            total_today_fen += cost_fen
        else:
            upserted_settled += 1
            total_settled_fen += cost_fen

        conn.execute(
            """
            INSERT INTO ad_spend_daily (
                channel, account_id, account_name, stat_date, is_realtime,
                sub_owner_id, sub_owner_name, company_name, raw_app_name, package_name,
                matched_app_name, entity_id, entity_name, app_code, listing_status,
                cost_fen, expose, click, download, convert_active, convert_register, convert_retention,
                balance_fen, extra_json, synced_at, created_at, updated_at
            ) VALUES ('vivo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
            ON CONFLICT(channel, account_id, stat_date, sub_owner_id, package_name) DO UPDATE SET
                account_name = excluded.account_name,
                is_realtime = excluded.is_realtime,
                sub_owner_name = excluded.sub_owner_name,
                company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE '' END,
                raw_app_name = CASE WHEN excluded.raw_app_name != '' THEN excluded.raw_app_name ELSE ad_spend_daily.raw_app_name END,
                matched_app_name = excluded.matched_app_name,
                entity_id = COALESCE(excluded.entity_id, ad_spend_daily.entity_id),
                entity_name = excluded.entity_name,
                app_code = CASE WHEN excluded.app_code != '' THEN excluded.app_code ELSE ad_spend_daily.app_code END,
                listing_status = excluded.listing_status,
                cost_fen = excluded.cost_fen,
                expose = excluded.expose,
                click = excluded.click,
                download = excluded.download,
                convert_active = excluded.convert_active,
                convert_register = excluded.convert_register,
                balance_fen = excluded.balance_fen,
                extra_json = excluded.extra_json,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                acc_id,
                acc_name,
                slot["stat_date"],
                is_rt,
                slot["sub_owner_id"],
                slot["sub_owner_name"],
                m["company_name"],
                m["raw_app_name"],
                m["package_name"],
                m["matched_app_name"],
                m["entity_id"],
                m["entity_name"],
                m["app_code"],
                m["listing_status"],
                cost_fen,
                slot["expose"],
                slot["click"],
                slot["download"],
                slot["convert_active"],
                slot["convert_register"],
                slot["balance_fen"],
                json.dumps({"source": "vivo_marketing_api"}, ensure_ascii=False),
                now,
                now,
                now,
            ),
        )

    # 回溯修正本账号下历史残留的错误代理商主体（当子户真实主体 != 代理商主体时，全量更正历史行）
    for sub_oid, info in sub_real_info.items():
        real_co = info["company_name"]
        if real_co and real_co != agency_company:
            conn.execute(
                """
                UPDATE ad_spend_daily
                SET company_name = ?,
                    entity_id = COALESCE(?, CASE WHEN entity_name = ? THEN NULL ELSE entity_id END),
                    entity_name = CASE WHEN ? != '' THEN ? ELSE ? END,
                    balance_fen = ?,
                    updated_at = ?
                WHERE channel = 'vivo' AND account_id = ? AND sub_owner_id = ?
                  AND (company_name = ? OR entity_name = ? OR company_name = '' OR entity_name = '')
                """,
                (
                    real_co,
                    info["entity_id"],
                    agency_company,
                    info["entity_name"],
                    info["entity_name"],
                    real_co,
                    info["total_balance_fen"],
                    now,
                    acc_id,
                    sub_oid,
                    agency_company,
                    agency_company,
                ),
            )
            # 若历史还残留空包名且已识别包名，先删除与已有包名冲突的行再回填包名
            if info["package_name"]:
                conn.execute(
                    """
                    DELETE FROM ad_spend_daily
                    WHERE channel = 'vivo' AND account_id = ? AND sub_owner_id = ? AND package_name = ''
                      AND EXISTS (
                          SELECT 1 FROM ad_spend_daily d2
                          WHERE d2.channel = 'vivo' AND d2.account_id = ad_spend_daily.account_id
                            AND d2.stat_date = ad_spend_daily.stat_date
                            AND d2.sub_owner_id = ad_spend_daily.sub_owner_id
                            AND d2.package_name != ''
                      )
                    """,
                    (acc_id, sub_oid),
                )
                conn.execute(
                    """
                    UPDATE OR IGNORE ad_spend_daily
                    SET package_name = ?,
                        matched_app_name = CASE WHEN ? != '' THEN ? ELSE matched_app_name END,
                        app_code = CASE WHEN ? != '' THEN ? ELSE app_code END,
                        listing_status = CASE WHEN ? != '' THEN ? ELSE listing_status END,
                        updated_at = ?
                    WHERE channel = 'vivo' AND account_id = ? AND sub_owner_id = ? AND package_name = ''
                    """,
                    (
                        info["package_name"],
                        info["matched_app_name"],
                        info["matched_app_name"],
                        info["app_code"],
                        info["app_code"],
                        info["listing_status"],
                        info["listing_status"],
                        now,
                        acc_id,
                        sub_oid,
                    ),
                )

    bids_updated = 0
    for sub_oid, bsum in bids_to_upsert:
        conn.execute(
            """
            INSERT INTO ad_spend_bids (
                channel, account_id, sub_owner_id, package_name, app_id,
                target_bid_fen, min_bid_fen, max_bid_fen, ocpc_type, ocpc_type_name,
                deep_ocpc_type_name, deep_bid_fen, active_group_count, total_group_count,
                bid_display, sample_group_name, groups_json,
                scene_supported, scene_msg, scene_checked_at, synced_at, updated_at
            ) VALUES ('vivo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, '', '', ?, ?)
            ON CONFLICT(channel, account_id, sub_owner_id) DO UPDATE SET
                package_name = CASE WHEN excluded.package_name != '' THEN excluded.package_name ELSE ad_spend_bids.package_name END,
                app_id = CASE WHEN excluded.app_id != '' THEN excluded.app_id ELSE ad_spend_bids.app_id END,
                target_bid_fen = excluded.target_bid_fen,
                min_bid_fen = excluded.min_bid_fen,
                max_bid_fen = excluded.max_bid_fen,
                ocpc_type = excluded.ocpc_type,
                ocpc_type_name = excluded.ocpc_type_name,
                deep_ocpc_type_name = excluded.deep_ocpc_type_name,
                deep_bid_fen = excluded.deep_bid_fen,
                active_group_count = excluded.active_group_count,
                total_group_count = excluded.total_group_count,
                bid_display = excluded.bid_display,
                sample_group_name = excluded.sample_group_name,
                groups_json = excluded.groups_json,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                acc_id,
                sub_oid,
                bsum["package_name"],
                bsum["app_id"],
                bsum["target_bid_fen"],
                bsum["min_bid_fen"],
                bsum["max_bid_fen"],
                bsum["ocpc_type"],
                bsum["ocpc_type_name"],
                bsum["deep_ocpc_type_name"],
                bsum["deep_bid_fen"],
                bsum["active_group_count"],
                bsum["total_group_count"],
                bsum["bid_display"],
                bsum["sample_group_name"],
                bsum["groups_json"],
                now,
                now,
            ),
        )
        bids_updated += 1

    ag_cash = agency_bal["cash_balance_fen"] if agency_bal else None
    ag_disc = agency_bal["discount_balance_fen"] if agency_bal else None
    bal_str = (
        f" | 代理余额 ¥{(ag_cash + ag_disc) / 100:,.2f}"
        if agency_bal is not None
        else ""
    )
    summary_txt = (
        f"广告主 {total_adv_cnt} | 结算 {upserted_settled} 条 (¥{total_settled_fen / 100:,.2f}) | "
        f"今日实时 {upserted_today} 条 (¥{total_today_fen / 100:,.2f}) | 出价 {bids_updated} 户{bal_str}"
    )
    conn.execute(
        """
        UPDATE ad_spend_accounts SET
            customer_count = CASE WHEN ? > 0 THEN ? ELSE customer_count END,
            cash_balance_fen = COALESCE(?, cash_balance_fen),
            discount_balance_fen = COALESCE(?, discount_balance_fen),
            balance_synced_at = CASE WHEN ? IS NOT NULL THEN ? ELSE balance_synced_at END,
            last_sync_at = ?,
            last_status = '成功',
            last_error = '',
            last_summary = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (total_adv_cnt, total_adv_cnt, ag_cash, ag_disc, ag_cash, now, now, summary_txt, now, acc_id),
    )
    write_audit_log(
        conn,
        actor,
        "ad_spend",
        acc_id,
        f"vivo:{acc_name}",
        "sync",
        {},
        {
            "settled_rows": upserted_settled,
            "today_rows": upserted_today,
            "bids_updated": bids_updated,
            "sub_balance_total_yuan": round(sub_bal_total_fen / 100.0, 2),
            "summary": summary_txt,
        },
        now,
    )
    conn.commit()
    return {
        "ok": True,
        "account_id": acc_id,
        "account_name": acc_name,
        "channel": "vivo",
        "customer_count": total_adv_cnt,
        "settled_rows": upserted_settled,
        "today_rows": upserted_today,
        "bids_updated": bids_updated,
        "agency_cash_balance_yuan": round((ag_cash or 0) / 100.0, 2),
        "agency_discount_balance_yuan": round((ag_disc or 0) / 100.0, 2),
        "sub_total_balance_yuan": round(sub_bal_total_fen / 100.0, 2),
        "settled_cost_yuan": round(total_settled_fen / 100.0, 2),
        "today_cost_yuan": round(total_today_fen / 100.0, 2),
        "summary": summary_txt,
    }


def sync_vivo_target_bids(
    conn,
    *,
    account_id: Optional[int] = None,
    days: int = 30,
    max_workers: int = 2,
    actor: str = "spend_bid_sync",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """单独刷新 vivo 已授权账号及活跃广告主的新旧双轨目标转化出价（带限速控制）。"""
    from backend.services.ad_spend import ensure_spend_bids_table

    ensure_spend_bids_table(conn)
    clauses = ["channel = 'vivo'", "enabled = 1", "api_key_enc != ''"]
    params: List[Any] = []
    if account_id is not None:
        clauses.append("id = ?")
        params.append(account_id)

    accounts = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM ad_spend_accounts WHERE {' AND '.join(clauses)} ORDER BY id ASC",
            params,
        ).fetchall()
    ]
    if not accounts:
        return {"total_targets": 0, "updated": 0, "no_bid": 0, "failed": 0}

    cutoff = (datetime.now(_CN_TZ).date() - timedelta(days=max(1, int(days or 30)) - 1)).strftime("%Y-%m-%d")
    total_targets = 0
    updated = 0
    no_bid = 0
    failed = 0
    now = utcnow_iso()

    limiter = _VivoRateLimiter(enabled=(http_client is None))
    close_client = http_client is None
    client = http_client or httpx.Client(
        base_url=VIVO_API_BASE,
        timeout=20.0,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(8, max_workers * 2), max_keepalive_connections=max_workers),
    )
    try:
        for acc in accounts:
            acc_id = int(acc["id"])
            bundle = parse_vivo_token_bundle(acc.get("api_key_enc") or "")
            access_token = str(bundle.get("access_token") or "").strip()
            if not access_token:
                continue

            sub_rows = conn.execute(
                """
                SELECT sub_owner_id, MAX(sub_owner_name) AS sub_owner_name, MAX(package_name) AS pkg
                FROM ad_spend_daily
                WHERE channel = 'vivo' AND account_id = ? AND stat_date >= ? AND sub_owner_id != ''
                GROUP BY sub_owner_id
                """,
                (acc_id, cutoff),
            ).fetchall()

            lvl = int(bundle.get("account_level") if bundle.get("account_level") is not None else 2)
            if sub_rows:
                advs = [
                    {
                        "uuid": str(r["sub_owner_id"]),
                        "name": str(r["sub_owner_name"] or r["sub_owner_id"]),
                        "fallback_pkg": str(r["pkg"] or ""),
                        "is_direct": (lvl == 3),
                    }
                    for r in sub_rows
                ]
            else:
                try:
                    advs, _ = _fetch_vivo_sub_advertisers(client, access_token, bundle, acc, limiter=limiter)
                except VivoTokenExpiredError:
                    bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
                    access_token = str(bundle.get("access_token") or "").strip()
                    advs, _ = _fetch_vivo_sub_advertisers(client, access_token, bundle, acc, limiter=limiter)

            total_targets += len(advs)

            def _fetch_bid_worker(adv: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
                is_dir = bool(adv.get("is_direct"))
                new_p: List[Dict[str, Any]] = []
                old_g: List[Dict[str, Any]] = []
                p_map: Dict[str, Dict[str, Any]] = {}
                g_map: Dict[str, Dict[str, Any]] = {}
                try:
                    p_map, new_p = _fetch_vivo_advertiser_new_plans(
                        client, access_token, adv["uuid"], is_direct=is_dir, limiter=limiter
                    )
                except VivoTokenExpiredError:
                    raise
                except Exception:
                    pass
                try:
                    g_map, old_g = _fetch_vivo_advertiser_old_groups(
                        client, access_token, adv["uuid"], is_direct=is_dir, limiter=limiter
                    )
                except VivoTokenExpiredError:
                    raise
                except Exception:
                    pass
                fb_pkg = (
                    adv.get("fallback_pkg")
                    or next((v["package_name"] for v in g_map.values() if v.get("package_name")), "")
                    or next((v["package_name"] for v in p_map.values() if v.get("package_name")), "")
                )
                return adv, _extract_vivo_bid_summary_combined(new_p, old_g, fallback_pkg=fb_pkg), ""

            bid_results: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]] = []
            if http_client is not None or len(advs) <= 1 or max_workers <= 1:
                for adv in advs:
                    try:
                        bid_results.append(_fetch_bid_worker(adv))
                    except VivoTokenExpiredError:
                        bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
                        access_token = str(bundle.get("access_token") or "").strip()
                        try:
                            bid_results.append(_fetch_bid_worker(adv))
                        except Exception as exc:
                            bid_results.append((adv, None, str(exc)[:200]))
                    except Exception as exc:
                        bid_results.append((adv, None, str(exc)[:200]))
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futs = {pool.submit(_fetch_bid_worker, adv): adv for adv in advs}
                    retry_advs: List[Dict[str, Any]] = []
                    for fut in as_completed(futs):
                        adv = futs[fut]
                        try:
                            bid_results.append(fut.result())
                        except VivoTokenExpiredError:
                            retry_advs.append(adv)
                        except Exception as exc:
                            bid_results.append((adv, None, str(exc)[:200]))
                    if retry_advs:
                        bundle = refresh_vivo_access_token(conn, acc_id, bundle, http_client=http_client)
                        access_token = str(bundle.get("access_token") or "").strip()
                        for adv in retry_advs:
                            try:
                                bid_results.append(_fetch_bid_worker(adv))
                            except Exception as exc:
                                bid_results.append((adv, None, str(exc)[:200]))

            for adv, bsum, err in bid_results:
                if err:
                    failed += 1
                    continue
                if not bsum:
                    no_bid += 1
                    continue

                conn.execute(
                    """
                    INSERT INTO ad_spend_bids (
                        channel, account_id, sub_owner_id, package_name, app_id,
                        target_bid_fen, min_bid_fen, max_bid_fen, ocpc_type, ocpc_type_name,
                        deep_ocpc_type_name, deep_bid_fen, active_group_count, total_group_count,
                        bid_display, sample_group_name, groups_json,
                        scene_supported, scene_msg, scene_checked_at, synced_at, updated_at
                    ) VALUES ('vivo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, '', '', ?, ?)
                    ON CONFLICT(channel, account_id, sub_owner_id) DO UPDATE SET
                        package_name = CASE WHEN excluded.package_name != '' THEN excluded.package_name ELSE ad_spend_bids.package_name END,
                        app_id = CASE WHEN excluded.app_id != '' THEN excluded.app_id ELSE ad_spend_bids.app_id END,
                        target_bid_fen = excluded.target_bid_fen,
                        min_bid_fen = excluded.min_bid_fen,
                        max_bid_fen = excluded.max_bid_fen,
                        ocpc_type = excluded.ocpc_type,
                        ocpc_type_name = excluded.ocpc_type_name,
                        deep_ocpc_type_name = excluded.deep_ocpc_type_name,
                        deep_bid_fen = excluded.deep_bid_fen,
                        active_group_count = excluded.active_group_count,
                        total_group_count = excluded.total_group_count,
                        bid_display = excluded.bid_display,
                        sample_group_name = excluded.sample_group_name,
                        groups_json = excluded.groups_json,
                        synced_at = excluded.synced_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        acc_id,
                        adv["uuid"],
                        bsum["package_name"],
                        bsum["app_id"],
                        bsum["target_bid_fen"],
                        bsum["min_bid_fen"],
                        bsum["max_bid_fen"],
                        bsum["ocpc_type"],
                        bsum["ocpc_type_name"],
                        bsum["deep_ocpc_type_name"],
                        bsum["deep_bid_fen"],
                        bsum["active_group_count"],
                        bsum["total_group_count"],
                        bsum["bid_display"],
                        bsum["sample_group_name"],
                        bsum["groups_json"],
                        now,
                        now,
                    ),
                )
                updated += 1
    finally:
        if close_client:
            client.close()

    write_audit_log(
        conn,
        actor,
        "ad_spend_bids",
        account_id,
        f"vivo:{account_id or 'all'}",
        "sync_bids",
        {},
        {"total_targets": total_targets, "updated": updated, "no_bid": no_bid, "failed": failed},
        summary=f"同步 vivo 官方目标转化出价：目标 {total_targets}，更新 {updated}，无有效出价 {no_bid}，失败 {failed}",
    )
    conn.commit()
    return {"total_targets": total_targets, "updated": updated, "no_bid": no_bid, "failed": failed}
