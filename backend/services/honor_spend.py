# -*- coding: utf-8 -*-
"""荣耀商推平台 (Honor Ads Marketing API) 只读消耗、余额与广告组出价采集引擎。"""

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.db import write_audit_log
from backend.security import decrypt_text, utcnow_iso

HONOR_TOKEN_URL = "https://iam.developer.hihonor.com/auth/realms/advertisement/protocol/openid-connect/token"
HONOR_API_BASE = "https://ads.cloud.honor.com"

_CN_TZ = timezone(timedelta(hours=8))

# 荣耀商推 mAPI 二阶段 / 三阶段转化目标枚举（参见官方开发文档 9.2 枚举值章节）
_HONOR_CONV_TYPE_NAMES: Dict[int, str] = {
    1: "全网首唤",
    2: "激活",
    3: "自定义拉活",
    4: "自定义激活",
    8: "游戏激活",
    9: "游戏注册",
    10: "游戏首次付费",
    11: "游戏付费",
    12: "自定义注册",
    13: "自定义次留",
    14: "自定义付费",
    17: "自定义授信",
    18: "应用内付费",
    19: "变现关键行为",
    20: "荣耀加桌",
    21: "变现关键行为",
    23: "首日变现ROI",
    24: "首日变现ROI",
    25: "表单提交",
    26: "荣耀表单提交",
}

_HONOR_DEEP_CONV_TYPE_NAMES: Dict[int, str] = {
    10: "游戏首次付费",
    12: "自定义注册",
    13: "自定义次留",
    14: "自定义付费",
    17: "自定义授信",
    18: "应用内付费",
    24: "首日变现ROI",
}

_HONOR_GROUP_STATUS_NAMES: Dict[int, str] = {
    1: "投放结束",
    2: "分组暂停",
    3: "投放中(需确认)",
    4: "未在投放时段",
    5: "未到投放时间",
    6: "投放中",
    7: "投放未开始",
    8: "合约停止",
}

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: Dict[str, Tuple[str, float]] = {}


def _now_cn_date() -> str:
    return datetime.now(_CN_TZ).strftime("%Y-%m-%d")


def _yuan_to_fen(val: Any) -> int:
    """荣耀 /account/balance/query 返回单位为元（小数点后两位），转为分。"""
    if val is None or val == "":
        return 0
    try:
        num = float(val)
    except (ValueError, TypeError):
        return 0
    if num <= 0:
        return 0
    return max(0, int(round(num * 100.0)))


def _micro_to_fen(val: Any) -> int:
    """荣耀微元转分（1 元 = 1,000,000 微元 = 100 分，故 1 分 = 10,000 微元）。"""
    if val is None or val == "":
        return 0
    try:
        num = float(val)
    except (ValueError, TypeError):
        return 0
    if num <= 0:
        return 0
    return max(0, int(round(num / 10000.0)))


def _extract_honor_app_name(raw_label: str) -> str:
    """从子客 remarkName / alias（如 '550009电子邮箱免费邮件'）提取纯净应用名。"""
    s = (raw_label or "").strip()
    if not s:
        return ""
    cleaned = re.sub(r"^\d{4,8}[-_\s]*", "", s)
    return cleaned.strip() or s


def _split_honor_date_chunks(begin_d: str, end_d: str, max_span: int = 31) -> List[Tuple[str, str]]:
    """切分荣耀报表查询日期区间为 yyyy-MM-dd 分片。"""
    try:
        s_dt = datetime.strptime(begin_d[:10], "%Y-%m-%d").date()
        e_dt = datetime.strptime(end_d[:10], "%Y-%m-%d").date()
    except ValueError:
        return [(begin_d[:10], end_d[:10])]
    if s_dt > e_dt:
        s_dt, e_dt = e_dt, s_dt
    chunks: List[Tuple[str, str]] = []
    cur = s_dt
    step = max(1, int(max_span))
    while cur <= e_dt:
        chunk_end = min(cur + timedelta(days=step - 1), e_dt)
        chunks.append((cur.strftime("%Y-%m-%d"), chunk_end.strftime("%Y-%m-%d")))
        cur = chunk_end + timedelta(days=1)
    return chunks


def _get_honor_access_token(
    client: httpx.Client,
    client_id: str,
    client_secret: str,
    *,
    force_refresh: bool = False,
    use_cache: bool = True,
) -> str:
    """使用 OAuth 2.0 client_credentials 向荣耀 IAM 换取 Bearer Access Token（默认缓存 58 分钟）。"""
    cid = (client_id or "").strip()
    csec = (client_secret or "").strip()
    if not cid or not csec:
        raise ValueError("荣耀商推账号缺少 Client ID (api_id) 或 Client Secret (api_key)")

    now_mono = time.monotonic()
    if use_cache and not force_refresh:
        with _TOKEN_CACHE_LOCK:
            cached = _TOKEN_CACHE.get(cid)
            if cached and cached[1] > now_mono:
                return cached[0]

    resp = client.post(
        HONOR_TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": cid,
            "client_secret": csec,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"荣耀 OAuth 鉴权失败 (HTTP {resp.status_code}): {resp.text[:200]}")
    try:
        payload = resp.json()
    except Exception:
        raise RuntimeError(f"荣耀 OAuth 鉴权返回非 JSON 响应 (HTTP {resp.status_code})")

    token = str(payload.get("access_token") or "").strip()
    if not token:
        err_desc = payload.get("error_description") or payload.get("error") or payload.get("message") or "未知鉴权错误"
        raise RuntimeError(f"荣耀 OAuth 鉴权未返回 access_token: {err_desc}")

    expires_in = int(payload.get("expires_in") or 3600)
    if use_cache:
        with _TOKEN_CACHE_LOCK:
            _TOKEN_CACHE[cid] = (token, time.monotonic() + max(60, expires_in - 120))
    return token


def _parse_rate_limit_wait_seconds(code: Any, message: str, attempt: int) -> Optional[float]:
    """识别荣耀商推业务频控码（如 105501）或限流提示，返回需退避等待的秒数。"""
    msg = str(message or "").strip()
    is_rl = str(code or "") == "105501" or any(k in msg for k in ("最大请求次数", "频繁", "限流", "rate limit", "too many requests"))
    if not is_rl:
        return None
    m = re.search(r"请在\s*(\d+)\s*秒后重试", msg)
    hint = int(m.group(1)) if m else 0
    return max(1.2 * (attempt + 1), float(hint) + 0.6)


def _honor_request(
    client: httpx.Client,
    path: str,
    access_token: str,
    json_body: Optional[Dict[str, Any]] = None,
    *,
    sub_advertiser_id: str = "",
) -> Dict[str, Any]:
    """统一调用荣耀商推 OpenAPI（POST JSON + Bearer Token + x-request-id，内置 429/105501 频控退避重试）。"""
    last_err = ""
    for attempt in range(5):
        headers = {
            "Authorization": f"Bearer {access_token}",
            "x-request-id": str(uuid.uuid4()),
            "Content-Type": "application/json",
        }
        if sub_advertiser_id:
            headers["sub-advertiser-id"] = str(sub_advertiser_id).strip()

        resp = client.post(path, json=(json_body or {}), headers=headers)
        if resp.status_code == 429:
            last_err = f"HTTP 429 频控限制 ({path})"
            if attempt < 4:
                time.sleep(1.0 * (2 ** min(attempt, 2)))
                continue
            raise RuntimeError(last_err)

        if resp.status_code >= 500 and attempt < 4:
            last_err = f"HTTP {resp.status_code} ({path})"
            time.sleep(0.8 * (attempt + 1))
            continue

        try:
            payload = resp.json()
        except Exception:
            resp.raise_for_status()
            raise RuntimeError(f"荣耀接口 {path} 返回非 JSON 响应 (HTTP {resp.status_code})")

        if resp.status_code >= 400:
            raise RuntimeError(f"荣耀接口 {path} HTTP {resp.status_code}: {payload.get('message') or payload.get('msg') or ''}")

        code = payload.get("code")
        msg = payload.get("message") or payload.get("msg") or "未知错误"
        if code not in (0, "0"):
            wait_s = _parse_rate_limit_wait_seconds(code, msg, attempt)
            if wait_s is not None and attempt < 4:
                last_err = f"荣耀接口 {path} 频控 (code={code}): {msg}"
                time.sleep(min(wait_s, 6.0))
                continue
            raise RuntimeError(f"荣耀接口 {path} 错误 (code={code}): {msg}")
        return payload

    raise RuntimeError(last_err or f"荣耀接口 {path} 调用失败")


def _fetch_honor_agency_balance(client: httpx.Client, access_token: str) -> Optional[Dict[str, Any]]:
    """查询服务商/代理账户总余额（/openapi/v2_1/account/balance/query，单位：元 -> 分）。"""
    res = _honor_request(client, "/openapi/v2_1/account/balance/query", access_token, {})
    data = res.get("data") or {}
    if not isinstance(data, dict):
        return None
    cash_fen = _yuan_to_fen(data.get("cashBalance"))
    disc_fen = _yuan_to_fen(data.get("virtualBalance")) + _yuan_to_fen(data.get("rebateBalance"))
    return {
        "advertiser_id": str(data.get("advertiserId") or "").strip(),
        "cash_balance_fen": cash_fen,
        "discount_balance_fen": disc_fen,
        "total_balance_fen": _yuan_to_fen(data.get("totalBalance")) or (cash_fen + disc_fen),
        "update_time": str(data.get("updateTime") or "").strip(),
    }


def _fetch_honor_account_info(
    client: httpx.Client,
    access_token: str,
    owner_id: str,
) -> Dict[str, Any]:
    """查询服务商主体基础信息（/openapi/v2_1/account/info/list）。"""
    if not owner_id:
        return {}
    res = _honor_request(
        client,
        "/openapi/v2_1/account/info/list",
        access_token,
        {"advertiserIds": [str(owner_id).strip()]},
    )
    items = ((res.get("data") or {}).get("data")) or []
    if not items:
        return {}
    first = items[0] or {}
    return {
        "advertiser_id": str(first.get("advertiserId") or owner_id).strip(),
        "advertiser_name": str(first.get("advertiserName") or "").strip(),
        "alias_name": str(first.get("aliasName") or "").strip(),
        "account_type": int(first.get("accountType") or 0),
    }


def _fetch_honor_customers(client: httpx.Client, access_token: str, *, pace_sec: float = 0.0) -> Tuple[List[Dict[str, Any]], int]:
    """分页拉取服务商名下子客账户列表（/openapi/v2_1/account/customer/list）。"""
    customers: List[Dict[str, Any]] = []
    seen_ids = set()
    total_count = 0

    for page_idx in range(1, 51):
        if page_idx > 1 and pace_sec > 0:
            time.sleep(pace_sec)
        res = _honor_request(
            client,
            "/openapi/v2_1/account/customer/list",
            access_token,
            {"pageIndex": page_idx, "pageSize": 100},
        )
        data = res.get("data") or {}
        if data.get("totalCount") is not None:
            total_count = int(data.get("totalCount") or 0)
        items = data.get("data") or []
        for it in items:
            adv_id = str(it.get("advertiserId") or "").strip()
            if not adv_id or adv_id in seen_ids:
                continue
            seen_ids.add(adv_id)
            cash_fen = _micro_to_fen(it.get("cashBalance"))
            disc_fen = _micro_to_fen(it.get("inventedBalance")) + _micro_to_fen(it.get("rebateBalance"))
            total_fen = _micro_to_fen(it.get("totalBalance")) or (cash_fen + disc_fen)
            customers.append({
                "advertiser_id": adv_id,
                "enterprise_name": str(it.get("enterpriseName") or "").strip(),
                "alias": str(it.get("alias") or "").strip(),
                "account_status": int(it.get("accountStatus") if it.get("accountStatus") is not None else 1),
                "bind_status": int(it.get("bindStatus") if it.get("bindStatus") is not None else 1),
                "cash_balance_fen": cash_fen,
                "discount_balance_fen": disc_fen,
                "total_balance_fen": total_fen,
                "cost_today_fen": _micro_to_fen(it.get("accountCostToday")),
                "cost_yday_fen": _micro_to_fen(it.get("accountCostYday")),
            })
        if not items or len(items) < 100 or (total_count and len(seen_ids) >= total_count):
            break

    return customers, (total_count or len(customers))


def _fetch_honor_sub_customer_report(
    client: httpx.Client,
    access_token: str,
    begin_d: str,
    end_d: str,
    *,
    pace_sec: float = 0.0,
) -> List[Dict[str, Any]]:
    """分页拉取服务商子客按日分应用消耗报表（/openapi/v2_2/support/ad-report/sub-customer，金额单位微元）。"""
    rows: List[Dict[str, Any]] = []
    for c_start, c_end in _split_honor_date_chunks(begin_d, end_d, max_span=31):
        for page_idx in range(1, 51):
            if page_idx > 1 and pace_sec > 0:
                time.sleep(pace_sec)
            res = _honor_request(
                client,
                "/openapi/v2_2/support/ad-report/sub-customer",
                access_token,
                {
                    "startTime": c_start,
                    "endTime": c_end,
                    "pageIndex": page_idx,
                    "pageSize": 200,
                    "indexScreenList": [
                        "appName",
                        "packageName",
                        "finishDownload",
                        "activate",
                        "register",
                    ],
                },
            )
            page_items = res.get("data") or []
            total_cnt = int(res.get("totalCount") or 0)
            for it in page_items:
                m = it.get("metrics") or {}
                stat_date = str(it.get("staticTime") or "").strip()[:10]
                if not stat_date:
                    continue
                rows.append({
                    "stat_date": stat_date,
                    "sub_owner_id": str(m.get("advertiserId") or "").strip(),
                    "remark_name": str(m.get("remarkName") or "").strip(),
                    "enterprise_name": str(m.get("enterpriseName") or "").strip(),
                    "app_name": str(m.get("appName") or "").strip(),
                    "package_name": str(m.get("packageName") or "").strip(),
                    "cost_fen": _micro_to_fen(m.get("adBilling")),
                    "expose": int(float(m.get("impression") or 0)),
                    "click": int(float(m.get("click") or 0)),
                    "download": int(float(m.get("finishDownload") or 0)),
                    "convert_active": int(float(m.get("activate") or 0)),
                    "convert_register": int(float(m.get("register") or 0)),
                })
            if not page_items or len(page_items) < 200 or (total_cnt and page_idx * 200 >= total_cnt):
                break
    return rows


def _fetch_honor_sub_binding_app(
    client: httpx.Client,
    access_token: str,
    sub_advertiser_id: str,
) -> Dict[str, str]:
    """查询单个子客绑定在线应用（/openapi/v2_1/tools/app/binding/list），用于补全无消耗子客的包名。"""
    res = _honor_request(
        client,
        "/openapi/v2_1/tools/app/binding/list",
        access_token,
        {"pageIndex": 1, "pageSize": 10},
        sub_advertiser_id=sub_advertiser_id,
    )
    items = ((res.get("data") or {}).get("data")) or []
    if not items:
        return {}
    first = items[0] or {}
    return {
        "package_name": str(first.get("packageName") or "").strip(),
        "app_name": str(first.get("appName") or "").strip(),
        "app_id": str(first.get("appId") or "").strip(),
    }


def _fetch_honor_sub_ad_groups(
    client: httpx.Client,
    access_token: str,
    sub_advertiser_id: str,
) -> List[Dict[str, Any]]:
    """分页拉取单个荣耀子客下的广告分组列表（/openapi/v2_1/promotion/ad-group/page）。"""
    groups: List[Dict[str, Any]] = []
    for page_idx in range(1, 6):
        res = _honor_request(
            client,
            "/openapi/v2_1/promotion/ad-group/page",
            access_token,
            {"pageIndex": page_idx, "pageSize": 100},
            sub_advertiser_id=sub_advertiser_id,
        )
        data = res.get("data") or {}
        items = data.get("adGroupList") or []
        groups.extend(items)
        total = int(data.get("totalCount") or 0)
        if not items or len(items) < 100 or (total and len(groups) >= total):
            break
    return groups


def _is_honor_group_active(group: Dict[str, Any]) -> bool:
    try:
        st = int(group.get("availableStatus") or 0)
    except (ValueError, TypeError):
        return False
    return st in (3, 6)


def _group_bid_fen(group: Dict[str, Any]) -> int:
    """提取荣耀广告组有效目标出价（优先二阶段 ocpxSbp，其次一阶段 adBid，单位微元->分）。"""
    return _micro_to_fen(group.get("ocpxSbp")) or _micro_to_fen(group.get("adBid"))


def _extract_honor_bid_summary(
    groups: List[Dict[str, Any]],
    *,
    fallback_pkg: str = "",
    fallback_app_id: str = "",
) -> Optional[Dict[str, Any]]:
    """从荣耀广告分组列表汇总目标转化出价与二阶段浅层转化目标。"""
    valid = [g for g in (groups or []) if _group_bid_fen(g) > 0]
    if not valid:
        return None

    active = [g for g in valid if _is_honor_group_active(g)]
    chosen = active or valid
    chosen_sorted = sorted(
        chosen,
        key=lambda g: (
            str(g.get("userUpdateDateTime") or g.get("updateDateTime") or ""),
            str(g.get("adGroupId") or ""),
        ),
        reverse=True,
    )
    top = chosen_sorted[0]
    prices = [_group_bid_fen(g) for g in chosen_sorted]
    target_fen = _group_bid_fen(top)
    min_fen = min(prices)
    max_fen = max(prices)
    bid_display = f"¥{min_fen / 100:.2f}" if min_fen == max_fen else f"¥{min_fen / 100:.2f}~¥{max_fen / 100:.2f}"

    try:
        conv_type = int(top.get("convType") or 0)
    except (ValueError, TypeError):
        conv_type = 0
    try:
        deep_conv_type = int(top.get("deepConvType") or 0)
    except (ValueError, TypeError):
        deep_conv_type = 0

    conv_name = _HONOR_CONV_TYPE_NAMES.get(conv_type, "")
    if not conv_name and int(top.get("payType") or 0) in (0, 1, 2):
        conv_name = {0: "CPM", 1: "CPC", 2: "CPD"}.get(int(top.get("payType") or 0), "")
    deep_name = _HONOR_DEEP_CONV_TYPE_NAMES.get(deep_conv_type, "")
    deep_fen = _micro_to_fen(top.get("ocpxDeepPrice"))

    compact_groups = []
    for g in chosen_sorted[:12]:
        try:
            g_conv = int(g.get("convType") or 0)
        except (ValueError, TypeError):
            g_conv = 0
        try:
            g_st = int(g.get("availableStatus") or 0)
        except (ValueError, TypeError):
            g_st = 0
        compact_groups.append({
            "id": str(g.get("adGroupId") or ""),
            "name": str(g.get("adGroupName") or ""),
            "bid_fen": _group_bid_fen(g),
            "ocpc": _HONOR_CONV_TYPE_NAMES.get(g_conv, conv_name),
            "status": _HONOR_GROUP_STATUS_NAMES.get(g_st, str(g_st) if g_st else "-"),
        })

    return {
        "package_name": fallback_pkg,
        "app_id": fallback_app_id,
        "target_bid_fen": target_fen,
        "min_bid_fen": min_fen,
        "max_bid_fen": max_fen,
        "ocpc_type": conv_type,
        "ocpc_type_name": conv_name,
        "deep_ocpc_type_name": deep_name,
        "deep_bid_fen": deep_fen,
        "active_group_count": len(active),
        "total_group_count": len(valid),
        "bid_display": bid_display,
        "sample_group_name": str(top.get("adGroupName") or "").strip(),
        "groups_json": json.dumps(compact_groups, ensure_ascii=False),
    }


def _upsert_honor_bid_row(
    conn,
    acc_id: int,
    sub_owner_id: str,
    summary: Dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO ad_spend_bids (
            channel, account_id, sub_owner_id, package_name, app_id,
            target_bid_fen, min_bid_fen, max_bid_fen, ocpc_type, ocpc_type_name,
            deep_ocpc_type_name, deep_bid_fen, active_group_count, total_group_count,
            bid_display, sample_group_name, groups_json,
            scene_supported, scene_msg, scene_checked_at, synced_at, updated_at
        ) VALUES ('rongyao', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, '', '', ?, ?)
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
            sub_owner_id,
            summary.get("package_name") or "",
            summary.get("app_id") or "",
            int(summary["target_bid_fen"]),
            int(summary["min_bid_fen"]),
            int(summary["max_bid_fen"]),
            int(summary["ocpc_type"]),
            summary["ocpc_type_name"],
            summary["deep_ocpc_type_name"],
            int(summary["deep_bid_fen"]),
            int(summary["active_group_count"]),
            int(summary["total_group_count"]),
            summary["bid_display"],
            summary["sample_group_name"],
            summary["groups_json"],
            now,
            now,
        ),
    )


def sync_honor_account(
    conn,
    acc: Dict[str, Any],
    begin_d: str,
    end_d: str,
    *,
    include_today: bool = True,
    matcher: Optional[Dict[str, Any]] = None,
    sync_bids: bool = True,
    actor: str = "honor_spend_sync",
    max_workers: int = 2,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """同步单个荣耀商推代理账户：代理余额 + 子客余额 + 按日消耗 + 目标转化出价。"""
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
    owner_id = str(acc.get("owner_id") or "").strip()
    client_id = str(acc.get("api_id") or "").strip()
    client_secret = decrypt_text(acc.get("api_key_enc") or "")
    if not client_id or not client_secret:
        raise RuntimeError(f"荣耀账号 {acc_name} 缺少 Client ID 或 Client Secret")

    if matcher is None:
        matcher = _build_local_app_matcher(conn, "rongyao")

    close_client = http_client is None
    client = http_client or httpx.Client(
        base_url=HONOR_API_BASE,
        timeout=25.0,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(8, max_workers * 3), max_keepalive_connections=max(4, max_workers)),
    )

    try:
        access_token = _get_honor_access_token(
            client,
            client_id,
            client_secret,
            use_cache=(http_client is None),
        )
        try:
            agency_bal = _fetch_honor_agency_balance(client, access_token)
        except Exception:
            agency_bal = None

        try:
            agency_info = _fetch_honor_account_info(client, access_token, owner_id)
        except Exception:
            agency_info = {}

        pace_sec = 0.25 if http_client is None else 0.0
        customers, total_customer_cnt = _fetch_honor_customers(client, access_token, pace_sec=pace_sec)
        report_rows = _fetch_honor_sub_customer_report(client, access_token, begin_d, end_d, pace_sec=pace_sec)

        # 建立报表推导的 sub_owner_id -> (package_name, app_name) 主映射
        rep_pkg_by_sub: Dict[str, Tuple[str, str]] = {}
        active_sub_ids_set = set()
        for r in report_rows:
            sid = r["sub_owner_id"]
            if not sid:
                continue
            if r["cost_fen"] > 0:
                active_sub_ids_set.add(sid)
            if r["package_name"] and sid not in rep_pkg_by_sub:
                rep_pkg_by_sub[sid] = (r["package_name"], r["app_name"])

        cust_by_id: Dict[str, Dict[str, Any]] = {c["advertiser_id"]: c for c in customers}

        # 对报表未覆盖到包名、但当前仍有余额的活跃子客，补充一次 binding/list 解析真实包名（限前 30 户控制耗时）
        bind_candidates = [
            c["advertiser_id"]
            for c in customers
            if c["advertiser_id"] not in rep_pkg_by_sub and (c["total_balance_fen"] > 0 or c["cost_today_fen"] > 0 or c["cost_yday_fen"] > 0)
        ][:30]

        bind_info_map: Dict[str, Dict[str, str]] = {}
        if bind_candidates:
            if http_client is not None or len(bind_candidates) <= 1 or max_workers <= 1:
                for sid in bind_candidates:
                    try:
                        b = _fetch_honor_sub_binding_app(client, access_token, sid)
                        if b:
                            bind_info_map[sid] = b
                    except Exception:
                        pass
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futs = {pool.submit(_fetch_honor_sub_binding_app, client, access_token, sid): sid for sid in bind_candidates}
                    for fut in as_completed(futs):
                        sid = futs[fut]
                        try:
                            b = fut.result()
                            if b:
                                bind_info_map[sid] = b
                        except Exception:
                            pass

        # 对区间内有消耗的活跃子客拉取广告组转化出价
        bid_results: Dict[str, Dict[str, Any]] = {}
        if sync_bids and active_sub_ids_set:
            bid_targets = sorted(active_sub_ids_set)[:120]

            def _fetch_one_bid(sid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
                try:
                    groups = _fetch_honor_sub_ad_groups(client, access_token, sid)
                    fb_pkg = rep_pkg_by_sub.get(sid, ("", ""))[0] or (bind_info_map.get(sid) or {}).get("package_name", "")
                    fb_aid = (bind_info_map.get(sid) or {}).get("app_id", "")
                    return sid, _extract_honor_bid_summary(groups, fallback_pkg=fb_pkg, fallback_app_id=fb_aid)
                except Exception:
                    return sid, None

            if http_client is not None or len(bid_targets) <= 1 or max_workers <= 1:
                for sid in bid_targets:
                    _, bsum = _fetch_one_bid(sid)
                    if bsum:
                        bid_results[sid] = bsum
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    for sid, bsum in pool.map(_fetch_one_bid, bid_targets):
                        if bsum:
                            bid_results[sid] = bsum
    finally:
        if close_client:
            client.close()

    now = utcnow_iso()
    today_str = _now_cn_date()
    sub_bal_total_fen = 0

    # 1. 写入/更新子客余额表 ad_spend_sub_balances
    for cust in customers:
        sid = cust["advertiser_id"]
        if owner_id and sid == owner_id:
            continue
        sub_label = cust["alias"] or cust["enterprise_name"] or sid
        real_co = cust["enterprise_name"]
        rep_pkg, rep_app = rep_pkg_by_sub.get(sid, ("", ""))
        b_app = bind_info_map.get(sid) or {}
        pkg_hint = rep_pkg or b_app.get("package_name") or ""
        app_hint = rep_app or b_app.get("app_name") or _extract_honor_app_name(cust["alias"])
        m = _resolve_match(matcher, sid, sub_label, pkg_hint, app_hint, real_co)
        sub_bal_total_fen += int(cust["total_balance_fen"] or 0)
        # 荣耀 accountStatus 1=正常, 其他状态映射为非 2
        st_mapped = 2 if cust["account_status"] == 1 else int(cust["account_status"] or 0)

        conn.execute(
            """
            INSERT INTO ad_spend_sub_balances (
                channel, account_id, sub_owner_id, sub_owner_name, company_name,
                package_name, matched_app_name, entity_id, entity_name,
                cash_balance_fen, discount_balance_fen, total_balance_fen, account_status,
                synced_at, updated_at
            ) VALUES ('rongyao', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                sid,
                sub_label,
                real_co or m["company_name"],
                m["package_name"],
                m["matched_app_name"],
                m["entity_id"],
                m["entity_name"] or real_co,
                int(cust["cash_balance_fen"]),
                int(cust["discount_balance_fen"]),
                int(cust["total_balance_fen"]),
                st_mapped,
                now,
                now,
            ),
        )

    if owner_id:
        conn.execute(
            "DELETE FROM ad_spend_sub_balances WHERE channel = 'rongyao' AND account_id = ? AND sub_owner_id = ?",
            (acc_id, owner_id),
        )
    if len(customers) >= int(total_customer_cnt or 0):
        conn.execute(
            "DELETE FROM ad_spend_sub_balances WHERE channel = 'rongyao' AND account_id = ? AND synced_at != ?",
            (acc_id, now),
        )

    # 2. 按 (stat_date, sub_owner_id, package_name) 聚合消耗明细写入 ad_spend_daily
    agg_rows: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    non_empty_pkg_dates: set = set()
    for r in report_rows:
        stat_date = r["stat_date"]
        if stat_date == today_str and not include_today:
            continue
        cost_fen = int(r["cost_fen"] or 0)
        expose = int(r["expose"] or 0)
        click = int(r["click"] or 0)
        download = int(r["download"] or 0)
        if cost_fen == 0 and expose == 0 and click == 0 and download == 0:
            continue

        sid = r["sub_owner_id"]
        cust = cust_by_id.get(sid) or {}
        sub_label = r["remark_name"] or cust.get("alias") or r["enterprise_name"] or sid
        real_co = r["enterprise_name"] or cust.get("enterprise_name") or ""
        pkg = r["package_name"] or (bind_info_map.get(sid) or {}).get("package_name") or ""
        raw_app = r["app_name"] or _extract_honor_app_name(sub_label)
        if pkg:
            non_empty_pkg_dates.add((stat_date, sid))

        key = (stat_date, sid, pkg)
        slot = agg_rows.get(key)
        if slot is None:
            slot = {
                "stat_date": stat_date,
                "is_realtime": 1 if stat_date == today_str else 0,
                "sub_owner_id": sid,
                "sub_owner_name": sub_label,
                "company_name": real_co,
                "raw_app_name": raw_app,
                "package_name": pkg,
                "balance_fen": int(cust.get("total_balance_fen") or 0),
                "cost_fen": 0,
                "expose": 0,
                "click": 0,
                "download": 0,
                "convert_active": 0,
                "convert_register": 0,
            }
            agg_rows[key] = slot
        slot["cost_fen"] += cost_fen
        slot["expose"] += expose
        slot["click"] += click
        slot["download"] += download
        slot["convert_active"] += int(r["convert_active"] or 0)
        slot["convert_register"] += int(r["convert_register"] or 0)

    for stat_date, sid in non_empty_pkg_dates:
        conn.execute(
            "DELETE FROM ad_spend_daily WHERE channel = 'rongyao' AND account_id = ? AND stat_date = ? AND sub_owner_id = ? AND package_name = ''",
            (acc_id, stat_date, sid),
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
            ) VALUES ('rongyao', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
            ON CONFLICT(channel, account_id, stat_date, sub_owner_id, package_name) DO UPDATE SET
                account_name = excluded.account_name,
                is_realtime = excluded.is_realtime,
                sub_owner_name = excluded.sub_owner_name,
                company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE ad_spend_daily.company_name END,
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
                json.dumps({"source": "honor_mapi_v2"}, ensure_ascii=False),
                now,
                now,
                now,
            ),
        )

    # 3. 写入广告组出价表 ad_spend_bids
    bids_updated = 0
    for sid, bsum in bid_results.items():
        _upsert_honor_bid_row(conn, acc_id, sid, bsum, now)
        bids_updated += 1

    # 4. 更新代理账户主表余额与最近同步摘要
    cash_fen = int((agency_bal or {}).get("cash_balance_fen") or 0)
    disc_fen = int((agency_bal or {}).get("discount_balance_fen") or 0)
    ag_tot_fen = cash_fen + disc_fen
    agency_co_note = agency_info.get("advertiser_name") or ""
    summary_parts = [f"{len(customers)}个子客", f"结算{upserted_settled}条(¥{total_settled_fen / 100:.2f})"]
    if upserted_today:
        summary_parts.append(f"今日{upserted_today}条(¥{total_today_fen / 100:.2f})")
    if agency_bal is not None:
        summary_parts.append(f"代理余额¥{ag_tot_fen / 100:.2f}")
    if sub_bal_total_fen > 0:
        summary_parts.append(f"子户余额¥{sub_bal_total_fen / 100:.2f}")
    if bids_updated:
        summary_parts.append(f"出价{bids_updated}户")
    summary_txt = " · ".join(summary_parts)

    existing_notes = (acc.get("notes") or "").strip()
    new_notes = existing_notes or agency_co_note

    conn.execute(
        """
        UPDATE ad_spend_accounts
        SET customer_count = ?,
            notes = ?,
            cash_balance_fen = ?,
            discount_balance_fen = ?,
            balance_synced_at = ?,
            last_sync_at = ?,
            last_status = '成功',
            last_error = '',
            last_summary = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            max(total_customer_cnt, len(customers)),
            new_notes,
            cash_fen,
            disc_fen,
            now if agency_bal is not None else (acc.get("balance_synced_at") or ""),
            now,
            summary_txt,
            now,
            acc_id,
        ),
    )

    write_audit_log(
        conn,
        actor,
        "ad_spend",
        acc_id,
        f"rongyao:{acc_name}",
        "sync",
        {},
        {
            "settled_rows": upserted_settled,
            "today_rows": upserted_today,
            "customers": len(customers),
            "bids_updated": bids_updated,
        },
        summary=f"荣耀推广同步完成：{summary_txt}",
    )
    conn.commit()
    return {
        "ok": True,
        "account_id": acc_id,
        "account_name": acc_name,
        "channel": "rongyao",
        "settled_rows": upserted_settled,
        "today_rows": upserted_today,
        "total_cost_yuan": round((total_settled_fen + total_today_fen) / 100.0, 2),
        "agency_balance_yuan": round(ag_tot_fen / 100.0, 2),
        "sub_balance_yuan": round(sub_bal_total_fen / 100.0, 2),
        "bids_updated": bids_updated,
        "summary": summary_txt,
    }


def sync_honor_target_bids(
    conn,
    *,
    account_id: Optional[int] = None,
    days: int = 30,
    max_workers: int = 2,
    actor: str = "honor_bid_sync",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """批量拉取近 N 天活跃荣耀子客广告组目标转化出价与转化目标，写入 ad_spend_bids。"""
    from backend.services.ad_spend import ensure_spend_bids_table

    ensure_spend_bids_table(conn)
    cutoff = (datetime.now(_CN_TZ).date() - timedelta(days=max(1, int(days or 30)) - 1)).strftime("%Y-%m-%d")

    clauses = [
        "d.channel = 'rongyao'",
        "d.stat_date >= ?",
        "d.cost_fen > 0",
        "d.sub_owner_id != ''",
        "a.api_id != ''",
        "a.api_key_enc != ''",
    ]
    params: List[Any] = [cutoff]
    if account_id is not None:
        clauses.append("d.account_id = ?")
        params.append(account_id)

    rows = conn.execute(
        f"""
        SELECT d.account_id, d.sub_owner_id, MAX(d.package_name) AS package_name,
               a.api_id, a.api_key_enc
        FROM ad_spend_daily d
        JOIN ad_spend_accounts a ON a.id = d.account_id
        WHERE {' AND '.join(clauses)}
        GROUP BY d.account_id, d.sub_owner_id
        ORDER BY MAX(d.stat_date) DESC, SUM(d.cost_fen) DESC
        """,
        params,
    ).fetchall()

    targets = []
    for r in rows:
        csec = decrypt_text(r["api_key_enc"] or "")
        if not csec or not (r["api_id"] or "").strip():
            continue
        targets.append({
            "account_id": int(r["account_id"]),
            "sub_owner_id": str(r["sub_owner_id"]).strip(),
            "package_name": str(r["package_name"] or "").strip(),
            "client_id": str(r["api_id"]).strip(),
            "client_secret": csec,
        })

    if not targets:
        return {"total_targets": 0, "updated": 0, "no_bid": 0, "failed": 0}

    close_client = http_client is None
    client = http_client or httpx.Client(
        base_url=HONOR_API_BASE,
        timeout=25.0,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(8, max_workers * 2), max_keepalive_connections=max_workers),
    )

    acc_tokens: Dict[int, str] = {}
    fetched: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]] = []
    try:
        for t in targets:
            aid = t["account_id"]
            if aid not in acc_tokens:
                try:
                    acc_tokens[aid] = _get_honor_access_token(
                        client,
                        t["client_id"],
                        t["client_secret"],
                        use_cache=(http_client is None),
                    )
                except Exception as exc:
                    acc_tokens[aid] = f"__ERR__:{exc}"

        def _worker(t: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
            tok = acc_tokens.get(t["account_id"], "")
            if not tok or tok.startswith("__ERR__:"):
                return t, None, tok[8:] if tok.startswith("__ERR__:") else "缺少有效 Token"
            try:
                groups = _fetch_honor_sub_ad_groups(client, tok, t["sub_owner_id"])
                return t, _extract_honor_bid_summary(groups, fallback_pkg=t["package_name"]), ""
            except Exception as exc:
                return t, None, str(exc)[:200]

        if http_client is not None or len(targets) <= 1 or max_workers <= 1:
            for t in targets:
                fetched.append(_worker(t))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for res in pool.map(_worker, targets):
                    fetched.append(res)
    finally:
        if close_client:
            client.close()

    now = utcnow_iso()
    updated = 0
    no_bid = 0
    failed = 0
    for t, summary, err in fetched:
        if err:
            failed += 1
            continue
        if not summary:
            no_bid += 1
            continue
        _upsert_honor_bid_row(conn, t["account_id"], t["sub_owner_id"], summary, now)
        updated += 1

    write_audit_log(
        conn,
        actor,
        "ad_spend_bids",
        account_id,
        f"rongyao:{account_id or 'all'}",
        "sync_bids",
        {},
        {"total_targets": len(targets), "updated": updated, "no_bid": no_bid, "failed": failed},
        summary=f"同步荣耀广告组目标转化出价：目标 {len(targets)}，更新 {updated}，无出价 {no_bid}，失败 {failed}",
    )
    conn.commit()
    return {"total_targets": len(targets), "updated": updated, "no_bid": no_bid, "failed": failed}
