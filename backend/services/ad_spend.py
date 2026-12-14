# -*- coding: utf-8 -*-
"""分渠道广告消耗采集与本地应用匹配引擎（首期接入 OPPO 营销平台 Omni API v3/v2，预留多渠道扩展）。"""

import base64
import csv
import hashlib
import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.db import write_audit_log
from backend.security import decrypt_text, encrypt_text, utcnow_iso

OPPO_OMNI_BASE = "https://sapi.ads.heytapmobi.com"
SPEND_CHANNELS = ("oppo", "vivo", "huawei", "rongyao", "xiaomi")
SPEND_CHANNEL_LABELS = {
    "oppo": "OPPO",
    "vivo": "vivo",
    "huawei": "华为",
    "rongyao": "荣耀",
    "xiaomi": "小米",
}

_CN_TZ = timezone(timedelta(hours=8))


def now_cn_date() -> str:
    return datetime.now(_CN_TZ).strftime("%Y-%m-%d")


def _fmt_dt_int_to_str(dt_val: Any) -> str:
    s = str(dt_val or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _make_oppo_omni_token(owner_id: str, api_id: str, api_key: str, ts: Optional[int] = None) -> str:
    """按 OPPO 营销开放平台规范生成 Bearer Token：base64(ownerId,apiId,timestamp,sha1(apiId+apiKey+timestamp))。"""
    ts_str = str(int(ts if ts is not None else time.time()))
    raw_sign = f"{api_id}{api_key}{ts_str}".encode("utf-8")
    sign = hashlib.sha1(raw_sign).hexdigest()
    token_plain = f"{owner_id},{api_id},{ts_str},{sign}".encode("utf-8")
    return base64.b64encode(token_plain).decode("utf-8")


def _extract_app_name_from_owner(owner_name: str) -> str:
    """从代理子账户名（如 'AD-CAD免费手机看图-商店01' / '550009电子邮箱免费邮件'）中提取干净应用名。"""
    s = (owner_name or "").strip()
    if not s:
        return ""
    s = re.sub(r"^(?:ADS?|WB|KY|YP|HL|XM|RY|VV|HW|CSJ)[-_—\s]+", "", s, flags=re.I)
    s = re.sub(r"^\d{4,8}[-_\s]*", "", s)
    s = re.sub(
        r"(?:[-_](?:商店\d*|信息流\d*|联盟\d*|搜索\d*|快应用\d*|主包\d*|马甲\d*|\d{1,3}))+$",
        "",
        s,
        flags=re.I,
    )
    return s.strip() or (owner_name or "").strip()


def load_channel_listing_status_map(
    conn,
    channels: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Dict[Tuple[str, str], str]]:
    """按严格渠道隔离加载各渠道最新台账状态索引（永不跨渠道借用）。"""
    by_ch_pkg: Dict[Tuple[str, str], str] = {}
    by_ch_name: Dict[Tuple[str, str], str] = {}

    allowed = tuple(c.strip().lower() for c in channels if c and c.strip()) if channels is not None else None
    if allowed is not None and not allowed:
        return {"by_ch_pkg": by_ch_pkg, "by_ch_name": by_ch_name}

    ch_clauses = ["listing_status != ''", "channel != ''"]
    ch_params: List[Any] = []
    if allowed is not None:
        ph = ",".join("?" for _ in allowed)
        ch_clauses.append(f"LOWER(channel) IN ({ph})")
        ch_params.extend(allowed)

    for r in conn.execute(
        f"""
        SELECT LOWER(channel) AS ch, LOWER(TRIM(package_name)) AS pkg,
               LOWER(TRIM(app_name)) AS aname, listing_status
        FROM app_listings
        WHERE {' AND '.join(ch_clauses)}
        ORDER BY updated_at DESC, id DESC
        """,
        ch_params,
    ).fetchall():
        ch = (r["ch"] or "").strip()
        st = (r["listing_status"] or "").strip()
        pkg = (r["pkg"] or "").strip()
        aname = (r["aname"] or "").strip()
        if not ch or not st:
            continue
        if pkg and (ch, pkg) not in by_ch_pkg:
            by_ch_pkg[(ch, pkg)] = st
        if aname and (ch, aname) not in by_ch_name:
            by_ch_name[(ch, aname)] = st

    if allowed is None or "oppo" in allowed:
        has_oppo = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='oppo_app_snapshots'"
        ).fetchone()
        if has_oppo:
            for r in conn.execute(
                """
                SELECT LOWER(TRIM(package_name)) AS pkg, LOWER(TRIM(app_name)) AS aname,
                       online_status, audit_status_name
                FROM oppo_app_snapshots
                WHERE package_name != '' OR app_name != ''
                ORDER BY id DESC
                """
            ).fetchall():
                st = "已上架" if r["online_status"] == "在架" else (r["online_status"] or r["audit_status_name"] or "").strip()
                if not st:
                    continue
                pkg = (r["pkg"] or "").strip()
                aname = (r["aname"] or "").strip()
                if pkg and ("oppo", pkg) not in by_ch_pkg:
                    by_ch_pkg[("oppo", pkg)] = st
                if aname and ("oppo", aname) not in by_ch_name:
                    by_ch_name[("oppo", aname)] = st

    has_ch_snaps = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_app_snapshots'"
    ).fetchone()
    if has_ch_snaps:
        snap_clauses = ["listing_status != ''", "platform != ''"]
        snap_params: List[Any] = []
        if allowed is not None:
            ph = ",".join("?" for _ in allowed)
            snap_clauses.append(f"LOWER(platform) IN ({ph})")
            snap_params.extend(allowed)
        for r in conn.execute(
            f"""
            SELECT LOWER(platform) AS ch, LOWER(TRIM(package_name)) AS pkg,
                   LOWER(TRIM(app_name)) AS aname, listing_status
            FROM channel_app_snapshots
            WHERE {' AND '.join(snap_clauses)}
            ORDER BY updated_at DESC, id DESC
            """,
            snap_params,
        ).fetchall():
            ch = (r["ch"] or "").strip()
            st = (r["listing_status"] or "").strip()
            pkg = (r["pkg"] or "").strip()
            aname = (r["aname"] or "").strip()
            if not ch or not st:
                continue
            if pkg and (ch, pkg) not in by_ch_pkg:
                by_ch_pkg[(ch, pkg)] = st
            if aname and (ch, aname) not in by_ch_name:
                by_ch_name[(ch, aname)] = st

    return {"by_ch_pkg": by_ch_pkg, "by_ch_name": by_ch_name}


def resolve_channel_listing_status(
    status_map: Dict[str, Dict[Tuple[str, str], str]],
    channel: str,
    package_name: str,
    app_name: str = "",
) -> str:
    """严格按当前渠道查询台账状态：有包名只按同渠道包名查，绝不跨渠道或跨包借用。"""
    ch = (channel or "").strip().lower()
    if not ch:
        return ""
    pkg = (package_name or "").strip().lower()
    if pkg:
        return status_map.get("by_ch_pkg", {}).get((ch, pkg), "")
    name = (app_name or "").strip().lower()
    if name:
        return status_map.get("by_ch_name", {}).get((ch, name), "")
    return ""


def repair_spend_daily_listing_statuses(conn) -> Dict[str, Any]:
    """幂等清洗 ad_spend_daily 中跨渠道串用或过期的 listing_status。"""
    status_map = load_channel_listing_status_map(conn)
    rows = conn.execute(
        """
        SELECT id, channel, package_name, matched_app_name, raw_app_name, listing_status
        FROM ad_spend_daily
        """
    ).fetchall()
    updates: List[Tuple[str, int]] = []
    stats_by_ch: Dict[str, Dict[str, int]] = {}
    for r in rows:
        ch = (r["channel"] or "").strip().lower()
        old_st = (r["listing_status"] or "").strip()
        app_lbl = (r["matched_app_name"] or r["raw_app_name"] or "").strip()
        new_st = resolve_channel_listing_status(status_map, ch, r["package_name"] or "", app_lbl)
        if old_st != new_st:
            updates.append((new_st, int(r["id"])))
            bucket = stats_by_ch.setdefault(ch or "unknown", {"cleared": 0, "updated": 0})
            if not new_st:
                bucket["cleared"] += 1
            else:
                bucket["updated"] += 1

    if updates:
        conn.executemany("UPDATE ad_spend_daily SET listing_status = ? WHERE id = ?", updates)
    return {
        "scanned": len(rows),
        "total_changed": len(updates),
        "by_channel": stats_by_ch,
    }


def _build_local_app_matcher(conn, channel: str = "oppo") -> Dict[str, Any]:
    """构建本地台账与历史投放映射表；app_name/entity 等可跨渠道补齐，但 listing_status 严格限定当前渠道。"""
    ch_lower = (channel or "oppo").strip().lower()
    by_pkg: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[str, Dict[str, Any]] = {}
    by_sub_owner: Dict[str, Dict[str, Any]] = {}

    # 1. 台账 app_listings（优先同渠道最新记录；非同渠道绝不继承 listing_status）
    rows = conn.execute(
        """
        SELECT a.app_name, a.package_name, a.app_code, a.listing_status, a.entity_id,
               LOWER(COALESCE(a.channel, '')) AS row_channel,
               COALESCE(NULLIF(e.short_name, ''), e.full_name, a.raw_company, '') AS entity_name,
               CASE WHEN LOWER(COALESCE(a.channel, '')) = ? THEN 0 ELSE 1 END AS prio
        FROM app_listings a
        LEFT JOIN entities e ON a.entity_id = e.id
        WHERE a.package_name != '' OR a.app_name != ''
        ORDER BY prio ASC, a.updated_at DESC, a.id DESC
        """,
        (ch_lower,),
    ).fetchall()
    for r in rows:
        same_ch = (r["row_channel"] or "").strip() == ch_lower
        st = (r["listing_status"] or "").strip() if same_ch else ""
        info = {
            "app_name": (r["app_name"] or "").strip(),
            "package_name": (r["package_name"] or "").strip(),
            "app_code": (r["app_code"] or "").strip(),
            "listing_status": st,
            "has_channel_status": same_ch and bool(st),
            "entity_id": r["entity_id"],
            "entity_name": (r["entity_name"] or "").strip(),
        }
        pkg_k = info["package_name"].lower()
        name_k = info["app_name"].lower()
        if pkg_k and pkg_k not in by_pkg:
            by_pkg[pkg_k] = info
        if name_k and name_k not in by_name:
            by_name[name_k] = info

    # 2. 补充 OPPO 实时快照库
    if ch_lower == "oppo":
        snaps = conn.execute(
            """
            SELECT s.app_name, s.package_name, s.extracted_app_code, s.online_status, s.audit_status_name,
                   s.entity_id, COALESCE(NULLIF(e.short_name, ''), e.full_name, '') AS entity_name
            FROM oppo_app_snapshots s
            LEFT JOIN entities e ON s.entity_id = e.id
            WHERE s.package_name != ''
            ORDER BY s.id DESC
            """
        ).fetchall()
        for s in snaps:
            pkg = (s["package_name"] or "").strip()
            pkg_k = pkg.lower()
            st = ("已上架" if s["online_status"] == "在架" else (s["online_status"] or s["audit_status_name"] or "")).strip()
            if pkg_k not in by_pkg:
                by_pkg[pkg_k] = {
                    "app_name": (s["app_name"] or "").strip(),
                    "package_name": pkg,
                    "app_code": (s["extracted_app_code"] or "").strip(),
                    "listing_status": st,
                    "has_channel_status": bool(st),
                    "entity_id": s["entity_id"],
                    "entity_name": (s["entity_name"] or "").strip(),
                }
            elif st and not by_pkg[pkg_k].get("has_channel_status"):
                by_pkg[pkg_k]["listing_status"] = st
                by_pkg[pkg_k]["has_channel_status"] = True
            name_k = (s["app_name"] or "").strip().lower()
            if name_k and name_k not in by_name:
                by_name[name_k] = by_pkg[pkg_k]
            elif name_k and st and not by_name[name_k].get("has_channel_status"):
                by_name[name_k] = {**by_name[name_k], "listing_status": st, "has_channel_status": True}

    # 2B. 补充开放平台多渠道同步快照库 (vivo / huawei / rongyao / xiaomi)
    has_ch_snaps = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_app_snapshots'"
    ).fetchone()
    if has_ch_snaps:
        ch_snaps = conn.execute(
            """
            SELECT c.app_name, c.package_name, c.extracted_app_code, c.listing_status,
                   c.entity_id, COALESCE(NULLIF(e.short_name, ''), e.full_name, '') AS entity_name
            FROM channel_app_snapshots c
            LEFT JOIN entities e ON c.entity_id = e.id
            WHERE LOWER(c.platform) = ? AND c.package_name != ''
            ORDER BY c.updated_at DESC, c.id DESC
            """,
            (ch_lower,),
        ).fetchall()
        for s in ch_snaps:
            pkg = (s["package_name"] or "").strip()
            pkg_k = pkg.lower()
            st = (s["listing_status"] or "").strip()
            if pkg_k not in by_pkg:
                by_pkg[pkg_k] = {
                    "app_name": (s["app_name"] or "").strip(),
                    "package_name": pkg,
                    "app_code": (s["extracted_app_code"] or "").strip(),
                    "listing_status": st,
                    "has_channel_status": bool(st),
                    "entity_id": s["entity_id"],
                    "entity_name": (s["entity_name"] or "").strip(),
                }
            elif st and not by_pkg[pkg_k].get("has_channel_status"):
                by_pkg[pkg_k]["listing_status"] = st
                by_pkg[pkg_k]["has_channel_status"] = True
            name_k = (s["app_name"] or "").strip().lower()
            if name_k and name_k not in by_name:
                by_name[name_k] = by_pkg[pkg_k]
            elif name_k and st and not by_name[name_k].get("has_channel_status"):
                by_name[name_k] = {**by_name[name_k], "listing_status": st, "has_channel_status": True}

    # 3. 历史 ad_spend_daily 中的 sub_owner_id -> package_name/raw_app_name/company_name
    hist_rows = conn.execute(
        """
        SELECT sub_owner_id, package_name, raw_app_name, company_name, entity_id, entity_name
        FROM ad_spend_daily
        WHERE channel = ? AND sub_owner_id != '' AND (package_name != '' OR raw_app_name != '')
        ORDER BY stat_date DESC, id DESC
        """,
        (ch_lower,),
    ).fetchall()
    for h in hist_rows:
        oid = (h["sub_owner_id"] or "").strip()
        if oid and oid not in by_sub_owner:
            by_sub_owner[oid] = {
                "package_name": (h["package_name"] or "").strip(),
                "raw_app_name": (h["raw_app_name"] or "").strip(),
                "company_name": (h["company_name"] or "").strip(),
                "entity_id": h["entity_id"],
                "entity_name": (h["entity_name"] or "").strip(),
            }

    return {"channel": ch_lower, "by_pkg": by_pkg, "by_name": by_name, "by_sub_owner": by_sub_owner}


def _resolve_match(
    matcher: Dict[str, Any],
    sub_owner_id: str,
    sub_owner_name: str,
    pkg: str,
    raw_app_name: str,
    company_name: str,
) -> Dict[str, Any]:
    hist = matcher["by_sub_owner"].get(str(sub_owner_id)) or {}
    resolved_pkg = (pkg or hist.get("package_name") or "").strip()
    resolved_raw_name = (raw_app_name or hist.get("raw_app_name") or "").strip()
    resolved_company = (company_name or hist.get("company_name") or "").strip()
    owner_clean = _extract_app_name_from_owner(sub_owner_name)

    local = None
    if resolved_pkg:
        local = matcher["by_pkg"].get(resolved_pkg.lower())
    if not local and resolved_raw_name:
        local = matcher["by_name"].get(resolved_raw_name.lower())
    if not local and owner_clean:
        local = matcher["by_name"].get(owner_clean.lower())

    if local:
        local_pkg = (local.get("package_name") or "").strip()
        pkg_matches = (not resolved_pkg) or (not local_pkg) or (resolved_pkg.lower() == local_pkg.lower())
        listing_st = (local.get("listing_status") or "") if (local.get("has_channel_status") and pkg_matches) else ""
        return {
            "package_name": resolved_pkg or local_pkg,
            "raw_app_name": resolved_raw_name or owner_clean,
            "matched_app_name": resolved_raw_name or local.get("app_name") or owner_clean or sub_owner_name,
            "entity_id": local.get("entity_id"),
            "entity_name": local.get("entity_name") or resolved_company,
            "app_code": local.get("app_code") or "",
            "listing_status": listing_st,
            "company_name": resolved_company,
        }

    return {
        "package_name": resolved_pkg,
        "raw_app_name": resolved_raw_name,
        "matched_app_name": resolved_raw_name or owner_clean or sub_owner_name,
        "entity_id": hist.get("entity_id"),
        "entity_name": hist.get("entity_name") or resolved_company,
        "app_code": "",
        "listing_status": "",
        "company_name": resolved_company,
    }


def _fetch_oppo_account_remote(
    acc: Dict[str, Any],
    begin_date: str,
    end_date: str,
    include_today: bool,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """仅执行 OPPO Omni API HTTP 只读拉取（不持有 SQLite 锁）。"""
    owner_id = (acc["owner_id"] or "").strip()
    api_id = (acc["api_id"] or "").strip()
    api_key = decrypt_text(acc["api_key_enc"] or "")
    if not owner_id or not api_id or not api_key:
        raise ValueError(f"账号 {acc.get('account_name') or owner_id} 缺少 ownerId / apiId / apiKey")

    tok = _make_oppo_omni_token(owner_id, api_id, api_key)
    auth_headers = {"Authorization": f"Bearer {tok}"}

    begin_int = int(begin_date.replace("-", ""))
    end_int = int(end_date.replace("-", ""))

    close_client = http_client is None
    client = http_client or httpx.Client(base_url=OPPO_OMNI_BASE, timeout=25.0)
    try:
        # 1. 分日分应用消耗与效果明细 (queryAgencyEffect)
        effect_items: List[Dict[str, Any]] = []
        page = 1
        while page <= 50:
            resp = client.post(
                "/v3/data/common/agency/query/queryAgencyEffect",
                json={
                    "beginTime": begin_int,
                    "endTime": end_int,
                    "timeLevel": "DAY",
                    "paraMap": {"groupByColumn": "owner_id,package_name"},
                    "page": page,
                    "pageCount": 200,
                },
                headers=auth_headers,
            )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") not in (0, "0"):
                raise RuntimeError(f"queryAgencyEffect 错误 (code={payload.get('code')}): {payload.get('msg')}")
            data = payload.get("data") or {}
            items = data.get("items") or []
            effect_items.extend(items)
            total_cnt = int(data.get("totalCount") or 0)
            if not items or len(effect_items) >= total_cnt:
                break
            page += 1

        # 2. 补充主体公司名称映射 (queryOwnerCost)
        company_by_owner: Dict[str, str] = {}
        page = 1
        seen_cost = 0
        while page <= 20:
            resp = client.post(
                "/v3/data/common/agency/query/queryOwnerCost",
                json={
                    "beginTime": begin_int,
                    "endTime": end_int,
                    "timeLevel": "DAY",
                    "paraMap": {"groupByColumn": "owner_id"},
                    "page": page,
                    "pageCount": 200,
                },
                headers=auth_headers,
            )
            if resp.status_code != 200:
                break
            payload = resp.json()
            if payload.get("code") not in (0, "0"):
                break
            data = payload.get("data") or {}
            c_items = data.get("items") or []
            seen_cost += len(c_items)
            for it in c_items:
                oid = str(it.get("owner_id") or "").strip()
                cname = str(it.get("company_name") or "").strip()
                if oid and cname:
                    company_by_owner[oid] = cname
            total_cnt = int(data.get("totalCount") or 0)
            if not c_items or seen_cost >= total_cnt:
                break
            page += 1

        # 3. 今日实时消耗 & 实时客户总数与子户余额 (customer/list)
        customer_total = int(acc.get("customer_count") or 0)
        today_customers_map: Dict[str, Dict[str, Any]] = {}
        sub_balances_map: Dict[str, Dict[str, Any]] = {}
        customer_list_complete = False
        acc_owner_id = str(acc.get("owner_id") or "").strip()
        if include_today:
            page = 1
            seen_cust = 0
            fetch_ok = True
            while page <= 20:
                resp = client.post(
                    "/v2/communal/agency/customer/list",
                    data={"page": page, "pageCount": 200},
                    headers={**auth_headers, "Content-Type": "application/x-www-form-urlencoded"},
                )
                if resp.status_code != 200:
                    fetch_ok = False
                    break
                payload = resp.json()
                if payload.get("code") not in (0, "0"):
                    fetch_ok = False
                    break
                data = payload.get("data") or {}
                customer_total = int(data.get("totalCount") or customer_total)
                c_items = data.get("items") or []
                seen_cust += len(c_items)
                for it in c_items:
                    today_cost = int(it.get("todayTotalCost") or 0)
                    sub_oid = str(it.get("ownerId") or "").strip()
                    if not sub_oid:
                        continue
                    if today_cost > 0:
                        today_customers_map[sub_oid] = it
                    # 守卫：二代户自身绝不混入子账户余额表
                    if acc_owner_id and sub_oid == acc_owner_id:
                        continue
                    sub_balances_map[sub_oid] = it
                if not c_items or seen_cust >= customer_total:
                    break
                page += 1
            else:
                fetch_ok = seen_cust >= customer_total
            customer_list_complete = fetch_ok

        # 4. 二代/代理户自身可用余额 (/v2/communal/agency/balance)
        agency_balance: Optional[Dict[str, int]] = None
        try:
            bal_resp = client.post(
                "/v2/communal/agency/balance",
                data={},
                headers={**auth_headers, "Content-Type": "application/x-www-form-urlencoded"},
            )
            if bal_resp.status_code == 200:
                bal_payload = bal_resp.json()
                if bal_payload.get("code") in (0, "0") and isinstance(bal_payload.get("data"), dict):
                    bdata = bal_payload["data"]
                    cash_b = max(0, int(bdata.get("cashBal") or 0))
                    rebate_b = max(0, int(bdata.get("rebateBal") or 0))
                    vir_b = max(0, int(bdata.get("virBal") or 0))
                    tot_b = max(0, int(bdata.get("totalBalance") or 0))
                    disc_b = max(0, tot_b - cash_b) if tot_b >= cash_b else (rebate_b + vir_b)
                    if tot_b == 0 and (cash_b > 0 or disc_b > 0):
                        tot_b = cash_b + disc_b
                    agency_balance = {
                        "cash_balance_fen": cash_b,
                        "discount_balance_fen": disc_b,
                        "total_balance_fen": tot_b,
                    }
        except Exception:
            pass

        today_customers = list(today_customers_map.values())
        sub_balances = list(sub_balances_map.values())
    finally:
        if close_client:
            client.close()

    return {
        "effect_items": effect_items,
        "company_by_owner": company_by_owner,
        "customer_total": customer_total,
        "today_customers": today_customers,
        "sub_balances": sub_balances,
        "customer_list_complete": customer_list_complete,
        "agency_balance": agency_balance,
    }


def _persist_oppo_account_data(
    conn,
    acc: Dict[str, Any],
    fetched: Dict[str, Any],
    *,
    matcher: Dict[str, Dict[str, Any]],
    actor: str = "spend_sync",
) -> Dict[str, Any]:
    """将抓取的 OPPO 结算消耗与今日实时消耗写入 ad_spend_daily 并更新账号摘要。"""
    now = utcnow_iso()
    today_str = now_cn_date()
    acc_id = acc["id"]
    acc_name = acc["account_name"]
    channel = acc.get("channel") or "oppo"
    company_by_owner = fetched["company_by_owner"]

    settled_dates: set = set()
    upserted_settled = 0
    matched_pkgs: set = set()
    total_settled_fen = 0

    for it in fetched["effect_items"]:
        cost_fen = int(it.get("cost") or 0)
        expose = int(it.get("expose") or 0)
        click = int(it.get("click") or 0)
        download = int(it.get("download") or 0)
        if cost_fen == 0 and expose == 0 and click == 0 and download == 0:
            continue

        stat_date = _fmt_dt_int_to_str(it.get("dt") or it.get("fdate"))
        if not stat_date:
            continue
        settled_dates.add(stat_date)

        sub_oid = str(it.get("owner_id") or "").strip()
        sub_oname = str(it.get("owner_name") or "").strip()
        pkg = str(it.get("package_name") or it.get("instant_package_name") or "").strip()
        raw_app = str(it.get("app_name") or it.get("instant_app_name") or "").strip()
        cname = company_by_owner.get(sub_oid, "")

        # 学习本次 sub_owner_id -> pkg/raw_app 映射以便今日实时行立即命中
        if sub_oid and (pkg or raw_app):
            matcher["by_sub_owner"][sub_oid] = {
                "package_name": pkg or (matcher["by_sub_owner"].get(sub_oid) or {}).get("package_name", ""),
                "raw_app_name": raw_app or (matcher["by_sub_owner"].get(sub_oid) or {}).get("raw_app_name", ""),
                "company_name": cname or (matcher["by_sub_owner"].get(sub_oid) or {}).get("company_name", ""),
                "entity_id": (matcher["by_sub_owner"].get(sub_oid) or {}).get("entity_id"),
                "entity_name": (matcher["by_sub_owner"].get(sub_oid) or {}).get("entity_name", ""),
            }

        m = _resolve_match(matcher, sub_oid, sub_oname, pkg, raw_app, cname)
        if m["package_name"]:
            matched_pkgs.add(m["package_name"])
        total_settled_fen += cost_fen

        conn.execute(
            """
            INSERT INTO ad_spend_daily (
                channel, account_id, account_name, stat_date, is_realtime,
                sub_owner_id, sub_owner_name, company_name, raw_app_name, package_name,
                matched_app_name, entity_id, entity_name, app_code, listing_status,
                cost_fen, expose, click, download, convert_active, convert_register, convert_retention,
                balance_fen, extra_json, synced_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            ON CONFLICT(channel, account_id, stat_date, sub_owner_id, package_name) DO UPDATE SET
                account_name = excluded.account_name,
                is_realtime = 0,
                sub_owner_name = excluded.sub_owner_name,
                company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE ad_spend_daily.company_name END,
                raw_app_name = CASE WHEN excluded.raw_app_name != '' THEN excluded.raw_app_name ELSE ad_spend_daily.raw_app_name END,
                matched_app_name = excluded.matched_app_name,
                entity_id = COALESCE(excluded.entity_id, ad_spend_daily.entity_id),
                entity_name = CASE WHEN excluded.entity_name != '' THEN excluded.entity_name ELSE ad_spend_daily.entity_name END,
                app_code = CASE WHEN excluded.app_code != '' THEN excluded.app_code ELSE ad_spend_daily.app_code END,
                listing_status = excluded.listing_status,
                cost_fen = excluded.cost_fen,
                expose = excluded.expose,
                click = excluded.click,
                download = excluded.download,
                convert_active = excluded.convert_active,
                convert_register = excluded.convert_register,
                convert_retention = excluded.convert_retention,
                extra_json = excluded.extra_json,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                channel, acc_id, acc_name, stat_date,
                sub_oid, sub_oname, m["company_name"], m["raw_app_name"], m["package_name"],
                m["matched_app_name"], m["entity_id"], m["entity_name"], m["app_code"], m["listing_status"],
                cost_fen, expose, click, download,
                int(it.get("convert_active") or 0),
                int(it.get("convert_register") or 0),
                int(it.get("convert_retention") or 0),
                json.dumps({
                    "flow_scene": it.get("flow_scene", ""),
                    "extension_flow": it.get("extension_flow", ""),
                    "convert_register_price": it.get("convert_register_price", 0),
                    "convert_active_price": it.get("convert_active_price", 0),
                    "download_price": it.get("download_price", 0),
                }, ensure_ascii=False),
                now, now, now,
            ),
        )
        upserted_settled += 1

    # 若今日结算数据尚未出炉（today_str not in settled_dates），写入 customer/list 今日实时消耗
    upserted_today = 0
    total_today_fen = 0
    if today_str not in settled_dates and fetched["today_customers"]:
        # 清理该账号今日旧实时行再写入最新快照，确保不会与退回/清零子账号残留冲突
        conn.execute(
            "DELETE FROM ad_spend_daily WHERE channel = ? AND account_id = ? AND stat_date = ? AND is_realtime = 1",
            (channel, acc_id, today_str),
        )
        for cu in fetched["today_customers"]:
            sub_oid = str(cu.get("ownerId") or "").strip()
            sub_oname = str(cu.get("ownerName") or "").strip()
            cost_fen = int(cu.get("todayTotalCost") or 0)
            bal_fen = int(cu.get("totalBalance") or 0)
            if cost_fen <= 0:
                continue
            total_today_fen += cost_fen
            cname = company_by_owner.get(sub_oid, "")
            m = _resolve_match(matcher, sub_oid, sub_oname, "", "", cname)
            if m["package_name"]:
                matched_pkgs.add(m["package_name"])
            conn.execute(
                """
                INSERT INTO ad_spend_daily (
                    channel, account_id, account_name, stat_date, is_realtime,
                    sub_owner_id, sub_owner_name, company_name, raw_app_name, package_name,
                    matched_app_name, entity_id, entity_name, app_code, listing_status,
                    cost_fen, expose, click, download, convert_active, convert_register, convert_retention,
                    balance_fen, extra_json, synced_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, ?, ?, ?, ?, ?)
                ON CONFLICT(channel, account_id, stat_date, sub_owner_id, package_name) DO UPDATE SET
                    account_name = excluded.account_name,
                    sub_owner_name = excluded.sub_owner_name,
                    matched_app_name = excluded.matched_app_name,
                    entity_id = COALESCE(excluded.entity_id, ad_spend_daily.entity_id),
                    entity_name = CASE WHEN excluded.entity_name != '' THEN excluded.entity_name ELSE ad_spend_daily.entity_name END,
                    app_code = CASE WHEN excluded.app_code != '' THEN excluded.app_code ELSE ad_spend_daily.app_code END,
                    listing_status = excluded.listing_status,
                    cost_fen = excluded.cost_fen,
                    balance_fen = excluded.balance_fen,
                    synced_at = excluded.synced_at,
                    updated_at = excluded.updated_at
                """,
                (
                    channel, acc_id, acc_name, today_str,
                    sub_oid, sub_oname, m["company_name"], m["raw_app_name"], m["package_name"],
                    m["matched_app_name"], m["entity_id"], m["entity_name"], m["app_code"], m["listing_status"],
                    cost_fen, bal_fen,
                    json.dumps({"cash_cost": cu.get("cashCost", 0), "rebate_cost": cu.get("rebateCost", 0)}, ensure_ascii=False),
                    now, now, now,
                ),
            )
            upserted_today += 1
    elif today_str in settled_dates:
        # 已有今日官方结算明细时删除 realtime 占位行避免重复计算
        conn.execute(
            "DELETE FROM ad_spend_daily WHERE channel = ? AND account_id = ? AND stat_date = ? AND is_realtime = 1",
            (channel, acc_id, today_str),
        )

    # 同步写入子账户余额明细表 (ad_spend_sub_balances)
    ensure_spend_balance_schema(conn)
    acc_owner_row = conn.execute("SELECT owner_id FROM ad_spend_accounts WHERE id = ?", (acc_id,)).fetchone()
    acc_owner_id = str((acc_owner_row["owner_id"] if acc_owner_row else "") or "").strip()
    sub_bals = fetched.get("sub_balances") or []
    customer_list_complete = bool(fetched.get("customer_list_complete"))
    for cu in sub_bals:
        sub_oid = str(cu.get("ownerId") or "").strip()
        if not sub_oid or (acc_owner_id and sub_oid == acc_owner_id):
            continue
        sub_oname = str(cu.get("ownerName") or "").strip()
        tot_bal = max(0, int(cu.get("totalBalance") or 0))
        cash_raw = cu.get("cashBal") if cu.get("cashBal") is not None else cu.get("cashBalance")
        cash_bal = max(0, int(cash_raw or 0))
        rebate_raw = cu.get("rebateBal") if cu.get("rebateBal") is not None else cu.get("rebateBalance")
        vir_raw = cu.get("virBal")
        if rebate_raw is not None or vir_raw is not None:
            rebate_bal = max(0, int(rebate_raw or 0)) + max(0, int(vir_raw or 0))
        else:
            rebate_bal = max(0, tot_bal - cash_bal)
        if tot_bal > 0 and cash_bal + rebate_bal != tot_bal:
            if cash_bal <= tot_bal:
                rebate_bal = tot_bal - cash_bal
            else:
                cash_bal = tot_bal
                rebate_bal = 0
        elif cash_bal == 0 and rebate_bal == 0 and tot_bal > 0:
            cash_bal = tot_bal
        cname = company_by_owner.get(sub_oid, "")
        m = _resolve_match(matcher, sub_oid, sub_oname, "", "", cname)
        conn.execute(
            """
            INSERT INTO ad_spend_sub_balances (
                channel, account_id, sub_owner_id, sub_owner_name, company_name,
                package_name, matched_app_name, entity_id, entity_name,
                cash_balance_fen, discount_balance_fen, total_balance_fen, account_status,
                synced_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, ?, ?)
            ON CONFLICT(channel, account_id, sub_owner_id) DO UPDATE SET
                sub_owner_name = excluded.sub_owner_name,
                company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE ad_spend_sub_balances.company_name END,
                package_name = CASE WHEN excluded.package_name != '' THEN excluded.package_name ELSE ad_spend_sub_balances.package_name END,
                matched_app_name = CASE WHEN excluded.matched_app_name != '' THEN excluded.matched_app_name ELSE ad_spend_sub_balances.matched_app_name END,
                entity_id = COALESCE(excluded.entity_id, ad_spend_sub_balances.entity_id),
                entity_name = CASE WHEN excluded.entity_name != '' THEN excluded.entity_name ELSE ad_spend_sub_balances.entity_name END,
                cash_balance_fen = excluded.cash_balance_fen,
                discount_balance_fen = excluded.discount_balance_fen,
                total_balance_fen = excluded.total_balance_fen,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                channel,
                acc_id,
                sub_oid,
                sub_oname,
                m["company_name"] or cname,
                m["package_name"],
                m["matched_app_name"],
                m["entity_id"],
                m["entity_name"],
                cash_bal,
                rebate_bal,
                tot_bal,
                now,
                now,
            ),
        )
    if acc_owner_id:
        conn.execute(
            "DELETE FROM ad_spend_sub_balances WHERE channel = ? AND account_id = ? AND sub_owner_id = ?",
            (channel, acc_id, acc_owner_id),
        )
    if customer_list_complete:
        conn.execute(
            "DELETE FROM ad_spend_sub_balances WHERE channel = ? AND account_id = ? AND synced_at != ?",
            (channel, acc_id, now),
        )

    cust_total = fetched["customer_total"]
    agency_bal = fetched.get("agency_balance")
    summary_txt = (
        f"客户 {cust_total} | 结算 {upserted_settled} 条 (¥{total_settled_fen / 100:,.2f}) | "
        f"今日实时 {upserted_today} 条 (¥{total_today_fen / 100:,.2f})"
    )
    if isinstance(agency_bal, dict):
        conn.execute(
            """
            UPDATE ad_spend_accounts SET
                customer_count = CASE WHEN ? > 0 THEN ? ELSE customer_count END,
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
                cust_total,
                cust_total,
                int(agency_bal.get("cash_balance_fen") or 0),
                int(agency_bal.get("discount_balance_fen") or 0),
                now,
                now,
                summary_txt,
                now,
                acc_id,
            ),
        )
    else:
        conn.execute(
            """
            UPDATE ad_spend_accounts SET
                customer_count = CASE WHEN ? > 0 THEN ? ELSE customer_count END,
                last_sync_at = ?,
                last_status = '成功',
                last_error = '',
                last_summary = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (cust_total, cust_total, now, summary_txt, now, acc_id),
        )
    write_audit_log(
        conn,
        actor,
        "ad_spend",
        acc_id,
        f"{channel}:{acc_name}",
        "sync",
        {},
        {"settled_rows": upserted_settled, "today_rows": upserted_today, "summary": summary_txt},
        now,
    )
    conn.commit()
    return {
        "ok": True,
        "account_id": acc_id,
        "account_name": acc_name,
        "channel": channel,
        "customer_count": cust_total,
        "settled_rows": upserted_settled,
        "today_rows": upserted_today,
        "settled_cost_yuan": round(total_settled_fen / 100.0, 2),
        "today_cost_yuan": round(total_today_fen / 100.0, 2),
        "summary": summary_txt,
    }


def sync_spend_accounts(
    conn,
    *,
    channel: str = "",
    account_id: Optional[int] = None,
    start_date: str = "",
    end_date: str = "",
    days: int = 7,
    include_today: bool = True,
    only_enabled: bool = False,
    sync_bids: bool = True,
    actor: str = "spend_sync",
    http_client: Optional[httpx.Client] = None,
    allowed_channels: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Any]:
    """同步一个或多个消耗账号（默认拉取近 7 天结算 + 今日实时消耗）。"""
    clauses = ["owner_id != ''", "api_id != ''", "api_key_enc != ''"]
    params: List[Any] = []
    if allowed_channels is not None:
        if not allowed_channels:
            return {"total_accounts": 0, "succeeded": 0, "failed": 0, "results": []}
        placeholders = ",".join("?" for _ in allowed_channels)
        clauses.append(f"channel IN ({placeholders})")
        params.extend(list(allowed_channels))
    if channel.strip():
        clauses.append("channel = ?")
        params.append(channel.strip().lower())
    if account_id is not None:
        clauses.append("id = ?")
        params.append(account_id)
    if only_enabled:
        clauses.append("enabled = 1")

    accounts = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM ad_spend_accounts WHERE {' AND '.join(clauses)} ORDER BY id ASC",
            params,
        ).fetchall()
    ]
    if not accounts:
        return {"total_accounts": 0, "succeeded": 0, "failed": 0, "results": []}

    today = datetime.now(_CN_TZ).date()
    d = max(1, min(int(days or 7), 31))
    end_d = end_date.strip() or today.strftime("%Y-%m-%d")
    begin_d = start_date.strip() or (today - timedelta(days=d - 1)).strftime("%Y-%m-%d")

    oppo_accs = [a for a in accounts if (a.get("channel") or "oppo") == "oppo"]
    vivo_accs = [a for a in accounts if (a.get("channel") or "oppo") == "vivo"]
    honor_accs = [a for a in accounts if (a.get("channel") or "oppo") == "rongyao"]
    other_accs = [a for a in accounts if (a.get("channel") or "oppo") not in ("oppo", "vivo", "rongyao")]

    results: List[Dict[str, Any]] = []
    fetched_map: Dict[int, Dict[str, Any]] = {}
    errors_map: Dict[int, str] = {}

    if http_client is not None or len(oppo_accs) <= 1:
        for acc in oppo_accs:
            try:
                fetched_map[acc["id"]] = _fetch_oppo_account_remote(acc, begin_d, end_d, include_today, http_client=http_client)
            except Exception as exc:
                errors_map[acc["id"]] = str(exc)[:300]
    else:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {pool.submit(_fetch_oppo_account_remote, acc, begin_d, end_d, include_today): acc for acc in oppo_accs}
            for fut in as_completed(futs):
                acc = futs[fut]
                try:
                    fetched_map[acc["id"]] = fut.result()
                except Exception as exc:
                    errors_map[acc["id"]] = str(exc)[:300]

    matcher_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
    ok_cnt = 0
    err_cnt = 0
    now = utcnow_iso()

    for acc in oppo_accs:
        aid = acc["id"]
        if aid in errors_map:
            err_msg = errors_map[aid]
            conn.execute(
                "UPDATE ad_spend_accounts SET last_sync_at = ?, last_status = '异常', last_error = ?, updated_at = ? WHERE id = ?",
                (now, err_msg, now, aid),
            )
            conn.commit()
            err_cnt += 1
            results.append({"ok": False, "account_id": aid, "account_name": acc["account_name"], "channel": acc["channel"], "error": err_msg})
        elif aid in fetched_map:
            ch = acc.get("channel") or "oppo"
            if ch not in matcher_cache:
                matcher_cache[ch] = _build_local_app_matcher(conn, ch)
            res = _persist_oppo_account_data(conn, acc, fetched_map[aid], matcher=matcher_cache[ch], actor=actor)
            ok_cnt += 1
            results.append(res)

    if vivo_accs:
        from backend.services.vivo_spend import sync_vivo_account

        if "vivo" not in matcher_cache:
            matcher_cache["vivo"] = _build_local_app_matcher(conn, "vivo")
        for acc in vivo_accs:
            aid = acc["id"]
            try:
                res = sync_vivo_account(
                    conn,
                    acc,
                    begin_d,
                    end_d,
                    include_today=include_today,
                    matcher=matcher_cache["vivo"],
                    sync_bids=sync_bids,
                    actor=actor,
                    http_client=http_client,
                )
                ok_cnt += 1
                results.append(res)
            except Exception as exc:
                err_msg = str(exc)[:300]
                conn.execute(
                    "UPDATE ad_spend_accounts SET last_sync_at = ?, last_status = '异常', last_error = ?, updated_at = ? WHERE id = ?",
                    (now, err_msg, now, aid),
                )
                conn.commit()
                err_cnt += 1
                results.append({"ok": False, "account_id": aid, "account_name": acc["account_name"], "channel": "vivo", "error": err_msg})

    if honor_accs:
        from backend.services.honor_spend import sync_honor_account

        if "rongyao" not in matcher_cache:
            matcher_cache["rongyao"] = _build_local_app_matcher(conn, "rongyao")
        for acc in honor_accs:
            aid = acc["id"]
            try:
                res = sync_honor_account(
                    conn,
                    acc,
                    begin_d,
                    end_d,
                    include_today=include_today,
                    matcher=matcher_cache["rongyao"],
                    sync_bids=sync_bids,
                    actor=actor,
                    http_client=http_client,
                )
                ok_cnt += 1
                results.append(res)
            except Exception as exc:
                err_msg = str(exc)[:300]
                conn.execute(
                    "UPDATE ad_spend_accounts SET last_sync_at = ?, last_status = '异常', last_error = ?, updated_at = ? WHERE id = ?",
                    (now, err_msg, now, aid),
                )
                conn.commit()
                err_cnt += 1
                results.append({"ok": False, "account_id": aid, "account_name": acc["account_name"], "channel": "rongyao", "error": err_msg})

    for acc in other_accs:
        err_cnt += 1
        msg = f"{SPEND_CHANNEL_LABELS.get(acc['channel'], acc['channel'])} 消耗 API 暂未开放接入"
        results.append({"ok": False, "account_id": acc["id"], "account_name": acc["account_name"], "channel": acc["channel"], "error": msg})

    bid_sync: Optional[Dict[str, Any]] = None
    if sync_bids and oppo_accs and ok_cnt > 0:
        bid_sync = sync_oppo_target_bids(
            conn,
            account_id=account_id,
            days=d,
            actor=f"{actor}:bids",
            http_client=http_client,
        )

    return {
        "date_range": {"start_date": begin_d, "end_date": end_d},
        "total_accounts": len(accounts),
        "succeeded": ok_cnt,
        "failed": err_cnt,
        "results": results,
        "bid_sync": bid_sync,
    }


_OPPO_OCPC_TYPE_NAMES = {
    1: "激活",
    2: "下载",
    3: "点击",
    5: "留存",
    7: "回传注册",
    10: "付费",
}


def ensure_spend_balance_schema(conn) -> None:
    """幂等确保代理总余额字段与 ad_spend_sub_balances 表存在。"""
    existing_acc = {row["name"] for row in conn.execute("PRAGMA table_info(ad_spend_accounts)").fetchall()}
    for col_name, col_def in (
        ("cash_balance_fen", "INTEGER NOT NULL DEFAULT 0"),
        ("discount_balance_fen", "INTEGER NOT NULL DEFAULT 0"),
        ("balance_synced_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col_name not in existing_acc:
            conn.execute(f"ALTER TABLE ad_spend_accounts ADD COLUMN {col_name} {col_def}")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ad_spend_sub_balances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL DEFAULT 'vivo',
            account_id INTEGER NOT NULL REFERENCES ad_spend_accounts(id) ON DELETE CASCADE,
            sub_owner_id TEXT NOT NULL,
            sub_owner_name TEXT NOT NULL DEFAULT '',
            company_name TEXT NOT NULL DEFAULT '',
            package_name TEXT NOT NULL DEFAULT '',
            matched_app_name TEXT NOT NULL DEFAULT '',
            entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
            entity_name TEXT NOT NULL DEFAULT '',
            cash_balance_fen INTEGER NOT NULL DEFAULT 0,
            discount_balance_fen INTEGER NOT NULL DEFAULT 0,
            total_balance_fen INTEGER NOT NULL DEFAULT 0,
            account_status INTEGER NOT NULL DEFAULT 2,
            synced_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            UNIQUE(channel, account_id, sub_owner_id)
        );
        CREATE INDEX IF NOT EXISTS idx_spend_sub_bal_ch_acc ON ad_spend_sub_balances(channel, account_id);
        CREATE INDEX IF NOT EXISTS idx_spend_sub_bal_total ON ad_spend_sub_balances(channel, total_balance_fen DESC);
        """
    )


def ensure_spend_bids_table(conn) -> None:
    """幂等确保 ad_spend_bids 表、字段及索引存在。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ad_spend_bids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL DEFAULT 'oppo',
            account_id INTEGER NOT NULL REFERENCES ad_spend_accounts(id) ON DELETE CASCADE,
            sub_owner_id TEXT NOT NULL,
            package_name TEXT NOT NULL DEFAULT '',
            app_id TEXT NOT NULL DEFAULT '',
            target_bid_fen INTEGER NOT NULL DEFAULT 0,
            min_bid_fen INTEGER NOT NULL DEFAULT 0,
            max_bid_fen INTEGER NOT NULL DEFAULT 0,
            ocpc_type INTEGER NOT NULL DEFAULT 0,
            ocpc_type_name TEXT NOT NULL DEFAULT '',
            deep_ocpc_type_name TEXT NOT NULL DEFAULT '',
            deep_bid_fen INTEGER NOT NULL DEFAULT 0,
            active_group_count INTEGER NOT NULL DEFAULT 0,
            total_group_count INTEGER NOT NULL DEFAULT 0,
            bid_display TEXT NOT NULL DEFAULT '',
            sample_group_name TEXT NOT NULL DEFAULT '',
            groups_json TEXT NOT NULL DEFAULT '[]',
            scene_supported INTEGER NOT NULL DEFAULT -1,
            scene_msg TEXT NOT NULL DEFAULT '',
            scene_checked_at TEXT NOT NULL DEFAULT '',
            synced_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(channel, account_id, sub_owner_id)
        );
        CREATE INDEX IF NOT EXISTS idx_spend_bids_acc_sub ON ad_spend_bids(channel, account_id, sub_owner_id);
        CREATE INDEX IF NOT EXISTS idx_spend_bids_pkg ON ad_spend_bids(channel, package_name);
        """
    )
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(ad_spend_bids)").fetchall()}
    for col_name, col_def in (
        ("scene_supported", "INTEGER NOT NULL DEFAULT -1"),
        ("scene_msg", "TEXT NOT NULL DEFAULT ''"),
        ("scene_checked_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col_name not in existing:
            conn.execute(f"ALTER TABLE ad_spend_bids ADD COLUMN {col_name} {col_def}")


def _parse_positive_int_fen(val: Any) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    if not s or s == "-":
        return 0
    try:
        n = int(float(s))
        return n if n > 0 else 0
    except (ValueError, TypeError):
        return 0


def _is_group_active(g: Dict[str, Any]) -> bool:
    show_name = str(g.get("showStatusName") or "").strip()
    if any(k in show_name for k in ("启动", "投放")):
        return True
    try:
        if g.get("showStatus") is not None and int(g.get("showStatus")) in (0, 1):
            return True
    except (ValueError, TypeError):
        pass
    try:
        if g.get("status") is not None and int(g.get("status")) == 0:
            return True
    except (ValueError, TypeError):
        pass
    return False


def _extract_bid_summary_from_groups(records: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """从 /v3/group/page 返回的广告组列表提取官方目标转化出价（单位：分）及浅层转化目标。"""
    valid_groups = [
        g for g in (records or [])
        if int(g.get("deleteFlag") or 0) == 0 and _parse_positive_int_fen(g.get("ocpcPrice")) > 0
    ]
    if not valid_groups:
        return None

    active_groups = [g for g in valid_groups if _is_group_active(g)]
    chosen = active_groups or valid_groups
    chosen_sorted = sorted(
        chosen,
        key=lambda g: (int(g.get("updateTime") or 0), int(g.get("adGroupId") or 0)),
        reverse=True,
    )
    top = chosen_sorted[0]
    target_fen = _parse_positive_int_fen(top.get("ocpcPrice"))
    prices = [_parse_positive_int_fen(g.get("ocpcPrice")) for g in chosen_sorted]
    min_fen = min(prices)
    max_fen = max(prices)
    bid_display = f"¥{min_fen / 100:.2f}" if min_fen == max_fen else f"¥{min_fen / 100:.2f}~¥{max_fen / 100:.2f}"

    ocpc_type = int(top.get("ocpcType") or 0)
    ocpc_name = str(top.get("ocpcTypeName") or "").strip() or _OPPO_OCPC_TYPE_NAMES.get(ocpc_type, "")
    deep_name = str(top.get("deepOcpcTypeName") or "").strip()
    deep_fen = _parse_positive_int_fen(top.get("deepOcpcPrice"))

    compact_groups = []
    for g in chosen_sorted[:12]:
        compact_groups.append({
            "id": g.get("adGroupId"),
            "name": str(g.get("adGroupName") or ""),
            "bid_fen": _parse_positive_int_fen(g.get("ocpcPrice")),
            "ocpc": str(g.get("ocpcTypeName") or "").strip() or ocpc_name,
            "status": str(g.get("showStatusName") or g.get("statusName") or "").strip(),
        })

    return {
        "app_id": str(top.get("appId") or "").strip(),
        "target_bid_fen": target_fen,
        "min_bid_fen": min_fen,
        "max_bid_fen": max_fen,
        "ocpc_type": ocpc_type,
        "ocpc_type_name": ocpc_name,
        "deep_ocpc_type_name": deep_name,
        "deep_bid_fen": deep_fen,
        "active_group_count": len(active_groups),
        "total_group_count": len(valid_groups),
        "bid_display": bid_display,
        "sample_group_name": str(top.get("adGroupName") or "").strip(),
        "groups_json": json.dumps(compact_groups, ensure_ascii=False),
    }


def _fetch_oppo_sub_owner_groups(
    client: httpx.Client,
    owner_id: str,
    api_id: str,
    api_key: str,
    sub_owner_id: str,
) -> List[Dict[str, Any]]:
    """调用 OPPO Omni API /v3/group/page 只读拉取指定子账户的广告组配置。"""
    records: List[Dict[str, Any]] = []
    for page in range(1, 4):
        resp_json: Optional[Dict[str, Any]] = None
        for attempt in range(3):
            tok = _make_oppo_omni_token(owner_id, api_id, api_key)
            resp = client.post(
                "/v3/group/page",
                data={
                    "ownerId": str(sub_owner_id),
                    "deleteFlag": 0,
                    "page": page,
                    "limit": 100,
                    "needStats": 0,
                },
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            if resp.status_code == 429:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                resp.raise_for_status()
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") in (429, "429"):
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                raise RuntimeError(f"/v3/group/page 频次受限: {payload.get('msg')}")
            if payload.get("code") not in (0, "0"):
                raise RuntimeError(f"/v3/group/page 错误 (code={payload.get('code')}): {payload.get('msg')}")
            resp_json = payload
            break

        data = (resp_json or {}).get("data") or {}
        page_items = data.get("records") or data.get("items") or []
        records.extend(page_items)
        total = int(data.get("total") or data.get("totalCount") or 0)
        if not page_items or len(records) >= total:
            break
    return records


def _fetch_oppo_app_scene_info(
    client: httpx.Client,
    owner_id: str,
    api_id: str,
    api_key: str,
    sub_owner_id: str,
    app_id: str,
    flow_scene: int = 13,
) -> Tuple[int, str]:
    """调用 OPPO Omni API /v2/communal/group/appInfo 检查应用在流量场景下的投放限制。

    返回 (scene_supported, scene_msg):
      - scene_supported=1: 接口返回 data.status == 0（可投放）
      - scene_supported=0: 接口返回 data.status != 0（存在限制，scene_msg 为具体原因）
      - scene_supported=-1: 暂未检测到或接口异常
    """
    if not app_id:
        return -1, ""
    for attempt in range(3):
        tok = _make_oppo_omni_token(owner_id, api_id, api_key)
        resp = client.post(
            "/v2/communal/group/appInfo",
            data={
                "ownerId": str(sub_owner_id),
                "appId": str(app_id),
                "flowScene": int(flow_scene),
            },
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp.status_code == 429:
            if attempt < 2:
                time.sleep(1.0 * (2 ** attempt))
                continue
            return -1, ""
        if resp.status_code >= 400:
            return -1, ""
        payload = resp.json()
        if payload.get("code") in (429, "429"):
            if attempt < 2:
                time.sleep(1.0 * (2 ** attempt))
                continue
            return -1, ""
        if payload.get("code") not in (0, "0"):
            return -1, str(payload.get("msg") or "").strip()
        data = payload.get("data") or {}
        if not isinstance(data, dict) or data.get("status") is None:
            return -1, ""
        try:
            st = int(data.get("status"))
        except (ValueError, TypeError):
            return -1, ""
        msg = str(data.get("msg") or "").strip()
        return (1 if st == 0 else 0), msg
    return -1, ""


def sync_oppo_target_bids(
    conn,
    *,
    account_id: Optional[int] = None,
    days: int = 30,
    max_workers: int = 6,
    actor: str = "spend_bid_sync",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """批量拉取近 N 天活跃 OPPO 广告主子账户后台设置的官方「目标转化出价」并写入 ad_spend_bids。"""
    ensure_spend_bids_table(conn)
    cutoff = (datetime.now(_CN_TZ).date() - timedelta(days=max(1, int(days or 30)) - 1)).strftime("%Y-%m-%d")

    clauses = [
        "d.channel = 'oppo'",
        "d.stat_date >= ?",
        "d.cost_fen > 0",
        "d.sub_owner_id != ''",
        "a.owner_id != ''",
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
               a.owner_id, a.api_id, a.api_key_enc
        FROM ad_spend_daily d
        JOIN ad_spend_accounts a ON a.id = d.account_id
        WHERE {' AND '.join(clauses)}
        GROUP BY d.account_id, d.sub_owner_id
        ORDER BY MAX(d.stat_date) DESC, SUM(d.cost_fen) DESC
        """,
        params,
    ).fetchall()

    targets: List[Dict[str, Any]] = []
    for r in rows:
        api_key = decrypt_text(r["api_key_enc"] or "")
        if not api_key:
            continue
        targets.append({
            "account_id": int(r["account_id"]),
            "sub_owner_id": str(r["sub_owner_id"]).strip(),
            "package_name": str(r["package_name"] or "").strip(),
            "owner_id": str(r["owner_id"]).strip(),
            "api_id": str(r["api_id"]).strip(),
            "api_key": api_key,
        })

    if not targets:
        return {"total_targets": 0, "updated": 0, "no_bid": 0, "failed": 0}

    close_client = http_client is None
    client = http_client or httpx.Client(
        base_url=OPPO_OMNI_BASE,
        timeout=20.0,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(8, max_workers * 2), max_keepalive_connections=max_workers),
    )

    fetched: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]] = []
    try:
        def _worker(t: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
            try:
                recs = _fetch_oppo_sub_owner_groups(
                    client, t["owner_id"], t["api_id"], t["api_key"], t["sub_owner_id"]
                )
                summary = _extract_bid_summary_from_groups(recs)
                if summary:
                    sc_ok, sc_msg, sc_at = -1, "", ""
                    if summary.get("app_id"):
                        try:
                            sc_ok, sc_msg = _fetch_oppo_app_scene_info(
                                client,
                                t["owner_id"],
                                t["api_id"],
                                t["api_key"],
                                t["sub_owner_id"],
                                summary["app_id"],
                            )
                            if sc_ok in (0, 1):
                                sc_at = utcnow_iso()
                        except Exception:
                            sc_ok, sc_msg, sc_at = -1, "", ""
                    summary["scene_supported"] = sc_ok
                    summary["scene_msg"] = sc_msg
                    summary["scene_checked_at"] = sc_at
                return t, summary, ""
            except Exception as exc:
                return t, None, str(exc)[:200]

        if http_client is not None or len(targets) <= 1 or max_workers <= 1:
            for t in targets:
                fetched.append(_worker(t))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [pool.submit(_worker, t) for t in targets]
                for fut in as_completed(futs):
                    fetched.append(fut.result())
    finally:
        if close_client:
            client.close()

    now = utcnow_iso()
    updated = 0
    no_bid = 0
    failed = 0
    scene_restricted = 0
    for t, summary, err in fetched:
        if err:
            failed += 1
            continue
        if not summary:
            no_bid += 1
            continue
        if summary.get("scene_supported") == 0:
            scene_restricted += 1
        conn.execute(
            """
            INSERT INTO ad_spend_bids (
                channel, account_id, sub_owner_id, package_name, app_id,
                target_bid_fen, min_bid_fen, max_bid_fen, ocpc_type, ocpc_type_name,
                deep_ocpc_type_name, deep_bid_fen, active_group_count, total_group_count,
                bid_display, sample_group_name, groups_json,
                scene_supported, scene_msg, scene_checked_at, synced_at, updated_at
            ) VALUES ('oppo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                scene_supported = CASE WHEN excluded.scene_checked_at != '' THEN excluded.scene_supported ELSE ad_spend_bids.scene_supported END,
                scene_msg = CASE WHEN excluded.scene_checked_at != '' THEN excluded.scene_msg ELSE ad_spend_bids.scene_msg END,
                scene_checked_at = CASE WHEN excluded.scene_checked_at != '' THEN excluded.scene_checked_at ELSE ad_spend_bids.scene_checked_at END,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                t["account_id"], t["sub_owner_id"], t["package_name"], summary["app_id"],
                summary["target_bid_fen"], summary["min_bid_fen"], summary["max_bid_fen"],
                summary["ocpc_type"], summary["ocpc_type_name"],
                summary["deep_ocpc_type_name"], summary["deep_bid_fen"],
                summary["active_group_count"], summary["total_group_count"],
                summary["bid_display"], summary["sample_group_name"], summary["groups_json"],
                summary.get("scene_supported", -1), summary.get("scene_msg", ""), summary.get("scene_checked_at", ""),
                now, now,
            ),
        )
        updated += 1

    write_audit_log(
        conn,
        actor,
        "ad_spend_bids",
        account_id,
        f"oppo:{account_id or 'all'}",
        "sync_bids",
        {},
        {"total_targets": len(targets), "updated": updated, "no_bid": no_bid, "failed": failed, "scene_restricted": scene_restricted},
        summary=f"同步 OPPO 官方目标转化出价：目标 {len(targets)}，更新 {updated}，无有效出价 {no_bid}，场景受限 {scene_restricted}，失败 {failed}",
    )
    conn.commit()
    return {"total_targets": len(targets), "updated": updated, "no_bid": no_bid, "failed": failed, "scene_restricted": scene_restricted}


def upsert_spend_account(
    conn,
    *,
    channel: str,
    account_name: str,
    owner_id: str,
    api_id: str,
    api_key: str,
    customer_count: int = 0,
    notes: str = "",
    enabled: bool = True,
    poll_interval_minutes: int = 120,
) -> int:
    """加密写入或更新一条分渠道消耗账号配置，返回 account_id。"""
    ch = (channel or "oppo").strip().lower()
    if ch not in SPEND_CHANNELS:
        raise ValueError(f"不支持的渠道: {channel}")
    oid = owner_id.strip()
    aid = api_id.strip()
    if not oid or not aid:
        raise ValueError("ownerId 和 apiId 不能为空")

    existing = conn.execute(
        "SELECT id, api_key_enc FROM ad_spend_accounts WHERE channel = ? AND owner_id = ?",
        (ch, oid),
    ).fetchone()
    enc = encrypt_text(api_key.strip()) if api_key.strip() else (existing["api_key_enc"] if existing else "")
    if not enc:
        raise ValueError("首次接入必须填写 apiKey")

    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO ad_spend_accounts (
            channel, account_name, owner_id, api_id, api_key_enc,
            customer_count, notes, enabled, poll_interval_minutes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(channel, owner_id) DO UPDATE SET
            account_name = excluded.account_name,
            api_id = excluded.api_id,
            api_key_enc = excluded.api_key_enc,
            customer_count = CASE WHEN excluded.customer_count > 0 THEN excluded.customer_count ELSE ad_spend_accounts.customer_count END,
            notes = excluded.notes,
            enabled = excluded.enabled,
            poll_interval_minutes = excluded.poll_interval_minutes,
            updated_at = excluded.updated_at
        """,
        (ch, account_name.strip() or oid, oid, aid, enc, max(0, int(customer_count or 0)), notes.strip(), 1 if enabled else 0, max(15, int(poll_interval_minutes or 120)), now, now),
    )
    row = conn.execute("SELECT id FROM ad_spend_accounts WHERE channel = ? AND owner_id = ?", (ch, oid)).fetchone()
    return int(row["id"])


def bulk_import_accounts_csv(conn, csv_text: str, *, channel: str = "oppo", actor: str = "spend_import") -> Dict[str, Any]:
    """解析标准 CSV（账号名,配置状态,ownerId,apiId,apiKey,客户数,备注）批量加密导入。"""
    cleaned = (csv_text or "").strip().lstrip("\ufeff")
    if not cleaned:
        raise ValueError("CSV 内容不能为空")

    reader = csv.reader(io.StringIO(cleaned))
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("未解析到有效数据行")

    header = [c.strip().lower() for c in rows[0]]
    has_header = any(k in header for k in ("ownerid", "owner_id", "账号名", "apiid", "api_id"))
    data_rows = rows[1:] if has_header else rows

    imported = 0
    ids: List[int] = []
    for cols in data_rows:
        if len(cols) < 5:
            continue
        acc_name = cols[0].strip()
        cfg_status = cols[1].strip()
        owner_id = cols[2].strip()
        api_id = cols[3].strip()
        api_key = cols[4].strip()
        cust_cnt = int(cols[5].strip()) if len(cols) > 5 and cols[5].strip().isdigit() else 0
        notes = cols[6].strip() if len(cols) > 6 else ""
        if not owner_id or not api_id or not api_key:
            continue
        enabled = "不可用" not in cfg_status and "停用" not in cfg_status
        acc_id = upsert_spend_account(
            conn,
            channel=channel,
            account_name=acc_name,
            owner_id=owner_id,
            api_id=api_id,
            api_key=api_key,
            customer_count=cust_cnt,
            notes=notes,
            enabled=enabled,
        )
        ids.append(acc_id)
        imported += 1

    write_audit_log(conn, actor, "ad_spend", None, f"{channel}_bulk_import", "import", {}, {"imported": imported}, utcnow_iso())
    conn.commit()
    return {"imported": imported, "account_ids": ids}
