# -*- coding: utf-8 -*-
"""分渠道广告消耗报表与账号管理路由。"""

import csv
import html
import io
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import openpyxl
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from backend.db import get_connection, write_audit_log
from backend.deps import get_db, require_permission
from backend.permissions import get_user_spend_channels
from backend.security import decrypt_text, utcnow_iso
from backend.services.excel_io import write_styled_sheet
from backend.services.ad_spend import (
    SPEND_CHANNEL_LABELS,
    SPEND_CHANNELS,
    bulk_import_accounts_csv,
    load_channel_listing_status_map,
    now_cn_date,
    resolve_channel_listing_status,
    sync_oppo_target_bids,
    sync_spend_accounts,
    upsert_spend_account,
)
from backend.services.honor_spend import sync_honor_target_bids
from backend.services.vivo_spend import (
    create_vivo_authorize_url,
    exchange_vivo_oauth_code,
    format_vivo_account_meta,
    get_vivo_oauth_app_config,
    save_vivo_oauth_app_config,
    sync_vivo_target_bids,
)

router = APIRouter(prefix="/api/spend", tags=["spend"])

_CN_TZ = timezone(timedelta(hours=8))
_SPEND_CACHE_TTL_SEC = 7200
_SPEND_CACHE_VERSION: str = ""
_SPEND_SUMMARY_CACHE: Dict[tuple, tuple[float, Dict[str, Any]]] = {}


def invalidate_spend_cache() -> None:
    """清空消耗报表内存缓存（在同步或导入/删除账号后调用）。"""
    global _SPEND_CACHE_VERSION
    _SPEND_SUMMARY_CACHE.clear()
    _SPEND_CACHE_VERSION = ""


def _get_spend_data_version(conn, has_acc_bal: bool, has_sub_bal_tbl: bool) -> str:
    """生成消耗与余额底座的轻量版本指纹；任意账号或明细变更即自动使全量缓存失效。"""
    if has_acc_bal:
        acc_row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(cash_balance_fen + discount_balance_fen), 0) AS bal, COALESCE(MAX(updated_at), '') AS u, COALESCE(MAX(balance_synced_at), '') AS bs, COALESCE(MAX(last_sync_at), '') AS ls FROM ad_spend_accounts"
        ).fetchone()
    else:
        acc_row = conn.execute(
            "SELECT COUNT(*) AS c, 0 AS bal, COALESCE(MAX(updated_at), '') AS u, '' AS bs, COALESCE(MAX(last_sync_at), '') AS ls FROM ad_spend_accounts"
        ).fetchone()
    if has_sub_bal_tbl:
        sub_row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(total_balance_fen), 0) AS bal, COALESCE(MAX(updated_at), '') AS u, COALESCE(MAX(synced_at), '') AS s FROM ad_spend_sub_balances"
        ).fetchone()
        sub_part = f"{sub_row['c']}:{sub_row['bal']}:{sub_row['u']}:{sub_row['s']}"
    else:
        sub_part = "0:0::"
    daily_row = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(cost_fen), 0) AS cost, COALESCE(MAX(updated_at), '') AS u FROM ad_spend_daily"
    ).fetchone()
    acc_part = f"{acc_row['c']}:{acc_row['bal']}:{acc_row['u']}:{acc_row['bs']}:{acc_row['ls']}"
    daily_part = f"{daily_row['c']}:{daily_row['cost']}:{daily_row['u']}"
    return f"{acc_part}|{sub_part}|{daily_part}"


def _get_allowed_channels_tuple(user: Dict[str, Any]) -> Tuple[str, ...]:
    """获取当前用户允许访问的消耗渠道元组。"""
    return tuple(get_user_spend_channels(user))


def _assert_channel_allowed(user: Dict[str, Any], channel: str, *, allow_empty: bool = True) -> str:
    """校验用户是否具备指定消耗渠道权限；无权则抛出 403。"""
    ch = (channel or "").strip().lower()
    allowed = _get_allowed_channels_tuple(user)
    if not ch:
        if allow_empty:
            return ""
        raise HTTPException(status_code=403, detail="权限不足：请指定有效的已授权渠道")
    if ch not in allowed:
        ch_label = SPEND_CHANNEL_LABELS.get(ch, ch)
        raise HTTPException(status_code=403, detail=f"权限不足：当前账号无权查看或操作「{ch_label}」渠道消耗数据")
    return ch


def _assert_account_allowed(conn, user: Dict[str, Any], account_id: int) -> Dict[str, Any]:
    """校验目标代理账号是否存在且属于用户已授权渠道。"""
    row = conn.execute("SELECT * FROM ad_spend_accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    ch = (row["channel"] or "oppo").strip().lower()
    _assert_channel_allowed(user, ch, allow_empty=False)
    return dict(row)


def _channel_in_clause(col: str, allowed_channels: Optional[Tuple[str, ...]]) -> Tuple[str, List[Any]]:
    """生成渠道 IN 条件片段。"""
    if allowed_channels is None:
        return "1=1", []
    if not allowed_channels:
        return "1=0", []
    placeholders = ",".join("?" for _ in allowed_channels)
    return f"{col} IN ({placeholders})", list(allowed_channels)


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return s[:4] + "****" + s[-4:]


def _default_range(start_date: str, end_date: str, group_by: str = "app") -> tuple[str, str, str, str]:
    today = datetime.now(_CN_TZ).date()
    today_s = today.strftime("%Y-%m-%d")
    yest_s = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    gb = (group_by or "app").strip().lower()
    s_in = start_date.strip()
    e_in = end_date.strip()
    if s_in or e_in:
        end_s = e_in or (today_s if gb == "detail" else yest_s)
        start_s = s_in or (end_s if gb == "detail" else (today - timedelta(days=7)).strftime("%Y-%m-%d"))
    elif gb == "detail":
        # 按日明细默认展示今天单天
        start_s, end_s = today_s, today_s
    elif gb == "app":
        # 应用汇总不含今天实时，默认展示近 7 天已结算（昨天往前 7 天）
        start_s, end_s = (today - timedelta(days=7)).strftime("%Y-%m-%d"), yest_s
    else:
        start_s, end_s = (today - timedelta(days=6)).strftime("%Y-%m-%d"), today_s
    return start_s, end_s, today_s, yest_s


def _build_where(
    channel: str,
    start_s: str,
    end_s: str,
    account_id: Optional[int],
    q: str,
    allowed_channels: Optional[Tuple[str, ...]] = None,
) -> tuple[str, List[Any]]:
    clauses = ["stat_date >= ?", "stat_date <= ?"]
    params: List[Any] = [start_s, end_s]
    if allowed_channels is not None:
        in_sql, in_params = _channel_in_clause("channel", allowed_channels)
        clauses.append(in_sql)
        params.extend(in_params)
    if channel.strip():
        clauses.append("channel = ?")
        params.append(channel.strip().lower())
    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(account_id)
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append(
            "(matched_app_name LIKE ? OR raw_app_name LIKE ? OR package_name LIKE ? OR entity_name LIKE ? OR company_name LIKE ? OR sub_owner_name LIKE ? OR account_name LIKE ?)"
        )
        params.extend([like] * 7)
    return "WHERE " + " AND ".join(clauses), params


def _load_spend_bids_map(
    conn,
    channel: str = "",
    allowed_channels: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Any]:
    """加载广告组后台设置的真实目标转化出价索引（按 account+sub_owner_id 与 package_name）。"""
    by_acc_sub: Dict[tuple, Dict[str, Any]] = {}
    by_pkg: Dict[tuple, List[Dict[str, Any]]] = {}
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ad_spend_bids'"
    ).fetchone()
    if not has_tbl:
        return {"by_acc_sub": by_acc_sub, "by_pkg": by_pkg}

    clauses = ["1=1"]
    params: List[Any] = []
    if allowed_channels is not None:
        in_sql, in_params = _channel_in_clause("channel", allowed_channels)
        clauses.append(in_sql)
        params.extend(in_params)
    if channel.strip():
        clauses.append("channel = ?")
        params.append(channel.strip().lower())
    sql = f"SELECT * FROM ad_spend_bids WHERE {' AND '.join(clauses)} ORDER BY active_group_count DESC, synced_at DESC, id DESC"
    for r in conn.execute(sql, params).fetchall():
        d = dict(r)
        ch = (d.get("channel") or "oppo").strip().lower()
        sub_oid = str(d.get("sub_owner_id") or "").strip()
        by_acc_sub[(ch, int(d["account_id"]), sub_oid)] = d
        pkg = (d.get("package_name") or "").strip().lower()
        if pkg:
            by_pkg.setdefault((ch, pkg), []).append(d)
    return {"by_acc_sub": by_acc_sub, "by_pkg": by_pkg}


def _format_bid_tooltip(cands: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for c in cands[:4]:
        try:
            groups = json.loads(c.get("groups_json") or "[]")
        except Exception:
            groups = []
        for g in groups[:3]:
            fen = int(g.get("bid_fen") or 0)
            lines.append(f"{g.get('name') or '-'}：¥{fen / 100:.2f}（{g.get('ocpc') or '-'} · {g.get('status') or '-'}）")
    synced = max((str(c.get("synced_at") or "") for c in cands), default="")
    if synced:
        lines.append(f"出价同步时间：{synced}")
    return "\n".join(lines)


def _resolve_bid_info(
    bids_map: Dict[str, Any],
    channel: str,
    pairs_or_single: str,
    package_name: str,
) -> Dict[str, Any]:
    ch = (channel or "oppo").strip().lower()
    cands: List[Dict[str, Any]] = []
    seen_ids = set()
    for token in (pairs_or_single or "").split(","):
        if ":" not in token:
            continue
        acc_s, sub_id = token.split(":", 1)
        try:
            acc_i = int(acc_s.strip())
        except ValueError:
            continue
        hit = bids_map["by_acc_sub"].get((ch, acc_i, sub_id.strip()))
        if hit and hit["id"] not in seen_ids:
            seen_ids.add(hit["id"])
            cands.append(hit)

    if not cands and (package_name or "").strip():
        for hit in bids_map["by_pkg"].get((ch, package_name.strip().lower()), []):
            if hit["id"] not in seen_ids:
                seen_ids.add(hit["id"])
                cands.append(hit)

    if not cands:
        return {
            "convert_bid_yuan": 0.0,
            "convert_bid_display": "-",
            "shallow_convert_name": "-",
            "active_group_count": 0,
            "bid_groups_tip": "",
        }

    active_cands = [c for c in cands if int(c.get("active_group_count") or 0) > 0]
    pool = active_cands or cands
    pool.sort(key=lambda c: (int(c.get("active_group_count") or 0), str(c.get("synced_at") or "")), reverse=True)
    primary = pool[0]

    positive_bids = [c for c in pool if int(c.get("target_bid_fen") or 0) > 0]
    if positive_bids:
        min_fen = min(int(c.get("min_bid_fen") or c.get("target_bid_fen") or 0) for c in positive_bids)
        max_fen = max(int(c.get("max_bid_fen") or c.get("target_bid_fen") or 0) for c in positive_bids)
        target_fen = int(primary.get("target_bid_fen") or 0) or min_fen
        bid_display = f"¥{min_fen / 100:.2f}" if min_fen == max_fen else f"¥{min_fen / 100:.2f}~¥{max_fen / 100:.2f}"
    else:
        target_fen = 0
        bid_display = "-"
    shallow = str(primary.get("ocpc_type_name") or "").strip() or "-"
    active_cnt = sum(int(c.get("active_group_count") or 0) for c in cands)
    return {
        "convert_bid_yuan": round(target_fen / 100.0, 2),
        "convert_bid_display": bid_display if target_fen > 0 else "-",
        "shallow_convert_name": shallow,
        "active_group_count": active_cnt,
        "bid_groups_tip": _format_bid_tooltip(pool),
    }


def _attach_live_channel_listing_status(
    conn,
    items: List[Dict[str, Any]],
    allowed_chs: Tuple[str, ...],
) -> List[Dict[str, Any]]:
    """为消耗报表列表行实时回查严格同渠道的最新台账状态（绝不跨渠道串用或受历史快照滞后影响）。"""
    if not items:
        return items
    status_map = load_channel_listing_status_map(conn, channels=allowed_chs)
    out: List[Dict[str, Any]] = []
    for it in items:
        row = dict(it)
        row["listing_status"] = resolve_channel_listing_status(
            status_map,
            row.get("channel") or "",
            row.get("package_name") or "",
            row.get("app_name") or "",
        )
        out.append(row)
    return out


def _compute_spend_summary(
    channel: str,
    start_date: str,
    end_date: str,
    account_id: Optional[int],
    q: str,
    group_by: str,
    sort_by: str,
    conn,
    allowed_channels: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Any]:
    """分渠道消耗报表内部聚合计算（支持后台预热、受鉴权接口复用与按用户渠道范围隔离）。"""
    global _SPEND_CACHE_VERSION
    gb = (group_by or "app").strip().lower()
    sb = (sort_by or "cost_desc").strip().lower()
    start_s, end_s, today_s, yest_s = _default_range(start_date, end_date, gb)
    ch = channel.strip().lower()
    allowed_chs: Tuple[str, ...] = tuple(allowed_channels) if allowed_channels is not None else tuple(SPEND_CHANNELS)

    has_sub_bal_tbl = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ad_spend_sub_balances'").fetchone()
    )
    acc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ad_spend_accounts)").fetchall()}
    has_acc_bal = "cash_balance_fen" in acc_cols
    data_version = _get_spend_data_version(conn, has_acc_bal, has_sub_bal_tbl)
    if data_version != _SPEND_CACHE_VERSION:
        _SPEND_SUMMARY_CACHE.clear()
        _SPEND_CACHE_VERSION = data_version

    cache_key = (allowed_chs, ch, gb, start_s, end_s, account_id, q.strip(), sb)
    cached = _SPEND_SUMMARY_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _SPEND_CACHE_TTL_SEC:
        payload = dict(cached[1])
        payload["cache_meta"] = {**(cached[1].get("cache_meta") or {}), "from_cache": True}
        if gb in ("app", "detail"):
            payload["items"] = _attach_live_channel_listing_status(conn, payload.get("items") or [], allowed_chs)
        return payload

    where_sql, params = _build_where(ch, start_s, end_s, account_id, q, allowed_channels=allowed_chs)

    ch_in_plain, ch_in_params = _channel_in_clause("channel", allowed_chs)

    # 1. 各渠道对比卡片与全渠道余额底座（严格按代理户 & 去重子户自下而上聚合，防重复与口径错位）
    sub_bal_by_acc: Dict[int, Dict[str, int]] = {}
    if has_sub_bal_tbl:
        ch_in_b, ch_in_b_params = _channel_in_clause("b.channel", allowed_chs)
        for r in conn.execute(
            f"""
            WITH dedup_sub AS (
                SELECT
                    b.channel,
                    b.account_id,
                    b.sub_owner_id,
                    b.cash_balance_fen,
                    b.discount_balance_fen,
                    b.total_balance_fen,
                    ROW_NUMBER() OVER (
                        PARTITION BY b.channel, b.sub_owner_id
                        ORDER BY COALESCE(b.synced_at, '') DESC, COALESCE(b.updated_at, '') DESC, b.total_balance_fen DESC, b.account_id ASC
                    ) AS rn
                FROM ad_spend_sub_balances b
                JOIN ad_spend_accounts a ON a.id = b.account_id
                WHERE {ch_in_b}
                  AND (COALESCE(a.owner_id, '') = '' OR b.sub_owner_id != a.owner_id)
            )
            SELECT
                account_id,
                channel,
                COUNT(*) AS cnt,
                SUM(CASE WHEN total_balance_fen > 0 THEN 1 ELSE 0 END) AS pos_cnt,
                COALESCE(SUM(cash_balance_fen), 0) AS cash_fen,
                COALESCE(SUM(discount_balance_fen), 0) AS disc_fen,
                COALESCE(SUM(total_balance_fen), 0) AS tot_fen
            FROM dedup_sub
            WHERE rn = 1
            GROUP BY account_id, channel
            """,
            ch_in_b_params,
        ).fetchall():
            sub_bal_by_acc[int(r["account_id"])] = {
                "cnt": int(r["cnt"] or 0),
                "pos_cnt": int(r["pos_cnt"] or 0),
                "cash_fen": int(r["cash_fen"] or 0),
                "disc_fen": int(r["disc_fen"] or 0),
                "tot_fen": int(r["tot_fen"] or 0),
            }

    acc_bal_cols_sql = (
        "cash_balance_fen, discount_balance_fen, balance_synced_at"
        if has_acc_bal
        else "0 AS cash_balance_fen, 0 AS discount_balance_fen, '' AS balance_synced_at"
    )
    acc_cnt_map: Dict[str, int] = {}
    acc_bal_by_ch: Dict[str, int] = {}
    sub_bal_by_ch_agg: Dict[str, Dict[str, int]] = {}
    acc_bal_raw: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(
        f"SELECT id, channel, {acc_bal_cols_sql} FROM ad_spend_accounts WHERE {ch_in_plain}",
        ch_in_params,
    ).fetchall():
        aid = int(r["id"])
        ch_name = str(r["channel"] or "").strip().lower()
        ag_c = int(r["cash_balance_fen"] or 0)
        ag_d = int(r["discount_balance_fen"] or 0)
        ag_t = ag_c + ag_d
        sb_stat = sub_bal_by_acc.get(aid, {"cnt": 0, "pos_cnt": 0, "cash_fen": 0, "disc_fen": 0, "tot_fen": 0})
        acc_bal_raw[aid] = {
            "channel": ch_name,
            "ag_cash_fen": ag_c,
            "ag_disc_fen": ag_d,
            "ag_tot_fen": ag_t,
            "balance_synced_at": str(r["balance_synced_at"] or ""),
            **sb_stat,
        }
        acc_cnt_map[ch_name] = acc_cnt_map.get(ch_name, 0) + 1
        acc_bal_by_ch[ch_name] = acc_bal_by_ch.get(ch_name, 0) + ag_t
        ch_sub = sub_bal_by_ch_agg.setdefault(ch_name, {"tot_fen": 0, "cnt": 0, "pos_cnt": 0})
        ch_sub["tot_fen"] += sb_stat["tot_fen"]
        ch_sub["cnt"] += sb_stat["cnt"]
        ch_sub["pos_cnt"] += sb_stat["pos_cnt"]

    ch_bucket: Dict[str, Dict[str, Any]] = {
        c: {
            "channel": c,
            "label": SPEND_CHANNEL_LABELS[c],
            "account_count": acc_cnt_map.get(c, 0),
            "cost_yuan": 0.0,
            "today_cost_yuan": 0.0,
            "yesterday_cost_yuan": 0.0,
            "app_count": 0,
            "download": 0,
            "agency_balance_yuan": round(acc_bal_by_ch.get(c, 0) / 100.0, 2),
            "sub_balance_yuan": round((sub_bal_by_ch_agg.get(c, {}).get("tot_fen", 0)) / 100.0, 2),
            "total_balance_yuan": round((acc_bal_by_ch.get(c, 0) + sub_bal_by_ch_agg.get(c, {}).get("tot_fen", 0)) / 100.0, 2),
            "sub_balance_count": sub_bal_by_ch_agg.get(c, {}).get("cnt", 0),
            "sub_positive_count": sub_bal_by_ch_agg.get(c, {}).get("pos_cnt", 0),
        }
        for c in allowed_chs
    }
    ch_rows = conn.execute(
        f"""
        SELECT channel,
               SUM(cost_fen) AS cost_fen,
               SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END) AS today_fen,
               SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END) AS yest_fen,
               COUNT(DISTINCT CASE WHEN cost_fen > 0 THEN COALESCE(NULLIF(package_name, ''), NULLIF(matched_app_name, ''), sub_owner_id) END) AS app_cnt,
               SUM(download) AS dl
        FROM ad_spend_daily
        WHERE stat_date >= ? AND stat_date <= ? AND {ch_in_plain}
        GROUP BY channel
        """,
        [today_s, yest_s, start_s, end_s] + ch_in_params,
    ).fetchall()
    for r in ch_rows:
        c = r["channel"]
        if c in ch_bucket:
            ch_bucket[c]["cost_yuan"] = round((r["cost_fen"] or 0) / 100.0, 2)
            ch_bucket[c]["today_cost_yuan"] = round((r["today_fen"] or 0) / 100.0, 2)
            ch_bucket[c]["yesterday_cost_yuan"] = round((r["yest_fen"] or 0) / 100.0, 2)
            ch_bucket[c]["app_count"] = int(r["app_cnt"] or 0)
            ch_bucket[c]["download"] = int(r["dl"] or 0)

    # 2. 筛选条件下的总 KPI + 稳定昨日/今日全量消耗与代理/子账户余额统计（严格限定在 allowed_chs）
    kpi_row = conn.execute(
        f"""
        SELECT COALESCE(SUM(cost_fen), 0) AS total_fen,
               COALESCE(SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END), 0) AS today_fen,
               COALESCE(SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END), 0) AS yest_fen,
               COUNT(DISTINCT CASE WHEN cost_fen > 0 THEN COALESCE(NULLIF(package_name, ''), NULLIF(matched_app_name, ''), sub_owner_id) END) AS active_apps,
               COUNT(DISTINCT CASE WHEN entity_id IS NOT NULL AND package_name != '' THEN package_name END) AS matched_apps,
               COALESCE(SUM(expose), 0) AS expose,
               COALESCE(SUM(click), 0) AS click,
               COALESCE(SUM(download), 0) AS download,
               COALESCE(SUM(convert_register), 0) AS convert_register
        FROM ad_spend_daily
        {where_sql}
        """,
        [today_s, yest_s] + params,
    ).fetchone()

    all_day_clauses = ["stat_date IN (?, ?)", ch_in_plain]
    all_day_params: List[Any] = [yest_s, today_s] + ch_in_params
    if ch:
        all_day_clauses.append("channel = ?")
        all_day_params.append(ch)
    if account_id is not None:
        all_day_clauses.append("account_id = ?")
        all_day_params.append(account_id)
    if q.strip():
        like_q = f"%{q.strip()}%"
        all_day_clauses.append(
            "(matched_app_name LIKE ? OR raw_app_name LIKE ? OR package_name LIKE ? OR entity_name LIKE ? OR company_name LIKE ? OR sub_owner_name LIKE ? OR account_name LIKE ?)"
        )
        all_day_params.extend([like_q] * 7)
    all_day_row = conn.execute(
        f"""
        SELECT COALESCE(SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END), 0) AS yest_all_fen,
               COALESCE(SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END), 0) AS today_all_fen
        FROM ad_spend_daily
        WHERE {" AND ".join(all_day_clauses)}
        """,
        [yest_s, today_s] + all_day_params,
    ).fetchone()

    ag_cash_fen = 0
    ag_disc_fen = 0
    sub_cash_fen = 0
    sub_disc_fen = 0
    sub_tot_fen = 0
    sub_bal_cnt = 0
    sub_pos_cnt = 0
    agency_account_count = 0
    for aid, info in acc_bal_raw.items():
        if ch and info["channel"] != ch:
            continue
        if account_id is not None and aid != account_id:
            continue
        agency_account_count += 1
        ag_cash_fen += info["ag_cash_fen"]
        ag_disc_fen += info["ag_disc_fen"]
        sub_cash_fen += info["cash_fen"]
        sub_disc_fen += info["disc_fen"]
        sub_tot_fen += info["tot_fen"]
        sub_bal_cnt += info["cnt"]
        sub_pos_cnt += info["pos_cnt"]

    kpi = {
        "total_cost_yuan": round((kpi_row["total_fen"] or 0) / 100.0, 2),
        "today_cost_yuan": round((kpi_row["today_fen"] or 0) / 100.0, 2),
        "yesterday_cost_yuan": round((kpi_row["yest_fen"] or 0) / 100.0, 2),
        "yesterday_all_cost_yuan": round((all_day_row["yest_all_fen"] or 0) / 100.0, 2),
        "today_all_cost_yuan": round((all_day_row["today_all_fen"] or 0) / 100.0, 2),
        "agency_cash_balance_yuan": round(ag_cash_fen / 100.0, 2),
        "agency_discount_balance_yuan": round(ag_disc_fen / 100.0, 2),
        "agency_total_balance_yuan": round((ag_cash_fen + ag_disc_fen) / 100.0, 2),
        "sub_cash_balance_yuan": round(sub_cash_fen / 100.0, 2),
        "sub_discount_balance_yuan": round(sub_disc_fen / 100.0, 2),
        "sub_total_balance_yuan": round(sub_tot_fen / 100.0, 2),
        "grand_total_balance_yuan": round((ag_cash_fen + ag_disc_fen + sub_tot_fen) / 100.0, 2),
        "agency_account_count": agency_account_count,
        "sub_balance_account_count": sub_bal_cnt,
        "sub_positive_balance_count": sub_pos_cnt,
        "active_apps": int(kpi_row["active_apps"] or 0),
        "matched_apps": int(kpi_row["matched_apps"] or 0),
        "expose": int(kpi_row["expose"] or 0),
        "click": int(kpi_row["click"] or 0),
        "download": int(kpi_row["download"] or 0),
        "convert_register": int(kpi_row["convert_register"] or 0),
    }

    # 3. 每日趋势（最新日期排在最上方）
    by_date = [
        {
            "stat_date": r["stat_date"],
            "is_realtime": bool(r["is_rt"]),
            "cost_yuan": round((r["cost_fen"] or 0) / 100.0, 2),
            "app_count": int(r["app_cnt"] or 0),
            "expose": int(r["expose"] or 0),
            "click": int(r["click"] or 0),
            "download": int(r["dl"] or 0),
        }
        for r in conn.execute(
            f"""
            SELECT stat_date, MAX(is_realtime) AS is_rt,
                   SUM(cost_fen) AS cost_fen,
                   COUNT(DISTINCT CASE WHEN cost_fen > 0 THEN COALESCE(NULLIF(package_name, ''), NULLIF(matched_app_name, ''), sub_owner_id) END) AS app_cnt,
                   SUM(expose) AS expose, SUM(click) AS click, SUM(download) AS dl
            FROM ad_spend_daily
            {where_sql}
            GROUP BY stat_date
            ORDER BY stat_date DESC
            """,
            params,
        ).fetchall()
    ]

    # 4. 代理账号汇总（始终列出已授权渠道下的账号以便筛选与状态监测；连续区间关联避免全表扫描）
    ch_in_a, ch_in_a_params = _channel_in_clause("a.channel", allowed_chs)
    acc_clauses = [ch_in_a]
    acc_params: List[Any] = list(ch_in_a_params)
    if ch:
        acc_clauses.append("a.channel = ?")
        acc_params.append(ch)
    min_d = min(start_s, yest_s)
    max_d = max(end_s, today_s)
    acc_bal_select = (
        "a.cash_balance_fen, a.discount_balance_fen, a.balance_synced_at,"
        if has_acc_bal
        else "0 AS cash_balance_fen, 0 AS discount_balance_fen, '' AS balance_synced_at,"
    )
    by_account = []
    for r in conn.execute(
        f"""
        SELECT a.id, a.channel, a.account_name, a.owner_id, a.customer_count, a.notes, a.enabled,
               a.last_sync_at, a.last_status, a.last_error, a.last_summary,
               {acc_bal_select}
               COALESCE(SUM(CASE WHEN d.stat_date >= ? AND d.stat_date <= ? THEN d.cost_fen ELSE 0 END), 0) AS cost_fen,
               COALESCE(SUM(CASE WHEN d.stat_date = ? THEN d.cost_fen ELSE 0 END), 0) AS today_fen,
               COALESCE(SUM(CASE WHEN d.stat_date = ? THEN d.cost_fen ELSE 0 END), 0) AS yest_fen,
               COALESCE(SUM(CASE WHEN d.stat_date >= ? AND d.stat_date <= ? THEN d.download ELSE 0 END), 0) AS dl,
               COUNT(DISTINCT CASE WHEN d.stat_date >= ? AND d.stat_date <= ? AND d.cost_fen > 0
                                   THEN COALESCE(NULLIF(d.package_name, ''), NULLIF(d.matched_app_name, ''), d.sub_owner_id) END) AS app_cnt
        FROM ad_spend_accounts a
        LEFT JOIN ad_spend_daily d ON d.account_id = a.id AND d.stat_date >= ? AND d.stat_date <= ?
        WHERE {" AND ".join(acc_clauses)}
        GROUP BY a.id
        ORDER BY cost_fen DESC, a.id ASC
        """,
        [start_s, end_s, today_s, yest_s, start_s, end_s, start_s, end_s, min_d, max_d] + acc_params,
    ).fetchall():
        sb_stat = sub_bal_by_acc.get(int(r["id"]), {"cnt": 0, "pos_cnt": 0, "tot_fen": 0})
        sb_tot = sb_stat["tot_fen"]
        sb_cnt = sb_stat["cnt"]
        sb_pos_cnt = sb_stat["pos_cnt"]
        ag_c = int(r["cash_balance_fen"] or 0)
        ag_d = int(r["discount_balance_fen"] or 0)
        ag_t = ag_c + ag_d
        bal_synced_at = str(r["balance_synced_at"] or "")
        by_account.append({
            "account_id": r["id"],
            "channel": r["channel"],
            "channel_label": SPEND_CHANNEL_LABELS.get(r["channel"], r["channel"]),
            "account_name": r["account_name"],
            "owner_id": r["owner_id"],
            "customer_count": int(r["customer_count"] or 0),
            "notes": r["notes"] or "",
            "enabled": bool(r["enabled"]),
            "last_sync_at": r["last_sync_at"] or "",
            "last_status": r["last_status"] or "未同步",
            "last_error": r["last_error"] or "",
            "last_summary": r["last_summary"] or "",
            "cash_balance_yuan": round(ag_c / 100.0, 2),
            "discount_balance_yuan": round(ag_d / 100.0, 2),
            "agency_balance_yuan": round(ag_t / 100.0, 2),
            "balance_synced_at": bal_synced_at,
            "has_agency_balance": bool(ag_t > 0 or bal_synced_at.strip() != ""),
            "sub_balance_yuan": round(sb_tot / 100.0, 2),
            "total_balance_yuan": round((ag_t + sb_tot) / 100.0, 2),
            "sub_balance_count": sb_cnt,
            "sub_positive_count": sb_pos_cnt,
            "cost_yuan": round((r["cost_fen"] or 0) / 100.0, 2),
            "today_cost_yuan": round((r["today_fen"] or 0) / 100.0, 2),
            "yesterday_cost_yuan": round((r["yest_fen"] or 0) / 100.0, 2),
            "download": int(r["dl"] or 0),
            "app_count": int(r["app_cnt"] or 0),
        })

    # 5. 主列表 items（app / detail / account / balance）
    items: List[Dict[str, Any]] = []
    py_sort_keys = (
        "bid_desc", "bid_asc", "app_asc", "app_desc",
        "balance_desc", "balance_asc", "cash_desc", "cash_asc",
        "total_balance_desc", "total_balance_asc", "sub_balance_desc", "sub_balance_asc",
    )
    bids_map = (
        _load_spend_bids_map(conn, ch, allowed_channels=allowed_chs)
        if gb in ("app", "detail", "balance")
        else {"by_acc_sub": {}, "by_pkg": {}}
    )
    sub_bal_detail_map: Dict[tuple, Dict[str, int]] = {}
    if gb == "detail" and has_sub_bal_tbl:
        ch_in_d, ch_in_d_params = _channel_in_clause("b.channel", allowed_chs)
        sd_clauses = [ch_in_d, "(COALESCE(a.owner_id, '') = '' OR b.sub_owner_id != a.owner_id)"]
        sd_params: List[Any] = list(ch_in_d_params)
        if ch:
            sd_clauses.append("b.channel = ?")
            sd_params.append(ch)
        if account_id is not None:
            sd_clauses.append("b.account_id = ?")
            sd_params.append(account_id)
        for br in conn.execute(
            f"""
            SELECT b.channel, b.account_id, b.sub_owner_id,
                   b.cash_balance_fen, b.discount_balance_fen, b.total_balance_fen
            FROM ad_spend_sub_balances b
            JOIN ad_spend_accounts a ON a.id = b.account_id
            WHERE {' AND '.join(sd_clauses)}
            """,
            sd_params,
        ).fetchall():
            sub_bal_detail_map[(str(br["channel"] or "").strip().lower(), int(br["account_id"]), str(br["sub_owner_id"] or "").strip())] = {
                "cash_fen": int(br["cash_balance_fen"] or 0),
                "disc_fen": int(br["discount_balance_fen"] or 0),
                "tot_fen": int(br["total_balance_fen"] or 0),
            }

    effective_start = start_s
    effective_end = (yest_s if end_s >= today_s else end_s) if gb == "app" else end_s
    empty_settled = gb == "app" and effective_start > effective_end

    if gb == "account":
        items = list(by_account)
        acc_sorters = {
            "cost_desc": (lambda x: (x["cost_yuan"], -x["account_id"]), True),
            "cost_asc": (lambda x: (x["cost_yuan"], x["account_id"]), False),
            "today_desc": (lambda x: (x["today_cost_yuan"], x["cost_yuan"]), True),
            "today_asc": (lambda x: (x["today_cost_yuan"], x["cost_yuan"]), False),
            "yest_desc": (lambda x: (x["yesterday_cost_yuan"], x["cost_yuan"]), True),
            "yest_asc": (lambda x: (x["yesterday_cost_yuan"], x["cost_yuan"]), False),
            "balance_desc": (lambda x: (x["agency_balance_yuan"], x["sub_balance_yuan"]), True),
            "balance_asc": (lambda x: (x["agency_balance_yuan"], x["sub_balance_yuan"]), False),
            "total_balance_desc": (lambda x: (x["total_balance_yuan"], x["agency_balance_yuan"], x["sub_balance_yuan"]), True),
            "total_balance_asc": (lambda x: (x["total_balance_yuan"], x["agency_balance_yuan"], x["sub_balance_yuan"]), False),
            "sub_balance_desc": (lambda x: (x["sub_balance_yuan"], x["total_balance_yuan"]), True),
            "sub_balance_asc": (lambda x: (x["sub_balance_yuan"], x["total_balance_yuan"]), False),
            "customer_desc": (lambda x: (x["customer_count"], x["cost_yuan"]), True),
            "customer_asc": (lambda x: (x["customer_count"], x["cost_yuan"]), False),
            "apps_desc": (lambda x: (x["app_count"], x["cost_yuan"]), True),
            "apps_asc": (lambda x: (x["app_count"], x["cost_yuan"]), False),
        }
        key_fn, rev = acc_sorters.get(sb, acc_sorters["cost_desc"])
        items.sort(key=key_fn, reverse=rev)
    elif gb == "balance":
        if has_sub_bal_tbl:
            ch_in_bal, ch_in_bal_params = _channel_in_clause("b.channel", allowed_chs)
            bal_clauses = [ch_in_bal, "(COALESCE(a.owner_id, '') = '' OR b.sub_owner_id != a.owner_id)"]
            bal_params: List[Any] = list(ch_in_bal_params)
            if ch:
                bal_clauses.append("b.channel = ?")
                bal_params.append(ch)
            if account_id is not None:
                bal_clauses.append("b.account_id = ?")
                bal_params.append(account_id)
            if q.strip():
                like_b = f"%{q.strip()}%"
                bal_clauses.append(
                    "(b.sub_owner_name LIKE ? OR b.sub_owner_id LIKE ? OR b.company_name LIKE ? OR b.entity_name LIKE ? OR b.matched_app_name LIKE ? OR b.package_name LIKE ? OR a.account_name LIKE ?)"
                )
                bal_params.extend([like_b] * 7)

            min_bd = min(start_s, yest_s)
            max_bd = max(end_s, today_s)
            bal_rows = conn.execute(
                f"""
                WITH dedup_bal AS (
                    SELECT b.*, a.account_name,
                           ROW_NUMBER() OVER (
                               PARTITION BY b.channel, b.sub_owner_id
                               ORDER BY COALESCE(b.synced_at, '') DESC, COALESCE(b.updated_at, '') DESC, b.total_balance_fen DESC, b.account_id ASC
                           ) AS rn
                    FROM ad_spend_sub_balances b
                    JOIN ad_spend_accounts a ON a.id = b.account_id
                    WHERE {' AND '.join(bal_clauses)}
                )
                SELECT b.channel, b.account_id, b.account_name,
                       b.sub_owner_id, b.sub_owner_name, b.company_name,
                       b.package_name, b.matched_app_name, b.entity_id, b.entity_name,
                       b.cash_balance_fen, b.discount_balance_fen, b.total_balance_fen,
                       b.account_status, b.synced_at,
                       COALESCE(SUM(CASE WHEN d.stat_date = ? THEN d.cost_fen ELSE 0 END), 0) AS yest_fen,
                       COALESCE(SUM(CASE WHEN d.stat_date = ? THEN d.cost_fen ELSE 0 END), 0) AS today_fen,
                       COALESCE(SUM(CASE WHEN d.stat_date >= ? AND d.stat_date <= ? THEN d.cost_fen ELSE 0 END), 0) AS range_fen
                FROM dedup_bal b
                LEFT JOIN ad_spend_daily d
                  ON d.channel = b.channel AND d.account_id = b.account_id AND d.sub_owner_id = b.sub_owner_id
                 AND d.stat_date >= ? AND d.stat_date <= ?
                WHERE b.rn = 1
                GROUP BY b.id
                """,
                bal_params + [yest_s, today_s, start_s, end_s, min_bd, max_bd],
            ).fetchall()

            for r in bal_rows:
                bid_info = _resolve_bid_info(
                    bids_map,
                    r["channel"],
                    f"{r['account_id']}:{r['sub_owner_id']}",
                    r["package_name"] or "",
                )
                items.append({
                    "channel": r["channel"],
                    "channel_label": SPEND_CHANNEL_LABELS.get(r["channel"], r["channel"]),
                    "account_id": r["account_id"],
                    "account_name": r["account_name"],
                    "sub_owner_id": r["sub_owner_id"],
                    "sub_owner_name": r["sub_owner_name"],
                    "company_name": r["company_name"] or "",
                    "entity_id": r["entity_id"],
                    "entity_name": r["entity_name"] or r["company_name"] or "",
                    "package_name": r["package_name"] or "",
                    "app_name": r["matched_app_name"] or r["sub_owner_name"] or "-",
                    "cash_balance_yuan": round((r["cash_balance_fen"] or 0) / 100.0, 2),
                    "discount_balance_yuan": round((r["discount_balance_fen"] or 0) / 100.0, 2),
                    "total_balance_yuan": round((r["total_balance_fen"] or 0) / 100.0, 2),
                    "yesterday_cost_yuan": round((r["yest_fen"] or 0) / 100.0, 2),
                    "today_cost_yuan": round((r["today_fen"] or 0) / 100.0, 2),
                    "cost_yuan": round((r["range_fen"] or 0) / 100.0, 2),
                    "convert_bid_yuan": bid_info["convert_bid_yuan"],
                    "convert_bid_display": bid_info["convert_bid_display"],
                    "shallow_convert_name": bid_info["shallow_convert_name"],
                    "synced_at": r["synced_at"] or "",
                })
            bal_sorters = {
                "balance_desc": (lambda x: (x["total_balance_yuan"], x["yesterday_cost_yuan"]), True),
                "balance_asc": (lambda x: (x["total_balance_yuan"], x["yesterday_cost_yuan"]), False),
                "cash_desc": (lambda x: (x["cash_balance_yuan"], x["total_balance_yuan"]), True),
                "cash_asc": (lambda x: (x["cash_balance_yuan"], x["total_balance_yuan"]), False),
                "yest_desc": (lambda x: (x["yesterday_cost_yuan"], x["total_balance_yuan"]), True),
                "yest_asc": (lambda x: (x["yesterday_cost_yuan"], x["total_balance_yuan"]), False),
                "today_desc": (lambda x: (x["today_cost_yuan"], x["total_balance_yuan"]), True),
                "today_asc": (lambda x: (x["today_cost_yuan"], x["total_balance_yuan"]), False),
                "cost_desc": (lambda x: (x["total_balance_yuan"], x["cost_yuan"]), True),
                "cost_asc": (lambda x: (x["cost_yuan"], x["total_balance_yuan"]), False),
                "app_asc": (lambda x: (x["app_name"] or ""), False),
                "app_desc": (lambda x: (x["app_name"] or ""), True),
            }
            b_key_fn, b_rev = bal_sorters.get(sb, bal_sorters["balance_desc"])
            items.sort(key=b_key_fn, reverse=b_rev)
            items = items[:500]
    elif gb == "detail":
        det_orders = {
            "cost_asc": "ORDER BY cost_fen ASC, stat_date DESC, id DESC",
            "latest": "ORDER BY stat_date DESC, cost_fen DESC, id DESC",
            "date_desc": "ORDER BY stat_date DESC, cost_fen DESC, id DESC",
            "date_asc": "ORDER BY stat_date ASC, cost_fen DESC, id DESC",
        }
        order_sql = det_orders.get(sb, "ORDER BY cost_fen DESC, stat_date DESC, id DESC")
        det_limit = 800 if sb in py_sort_keys else 500
        rows = conn.execute(
            f"""
            SELECT id, channel, account_id, account_name, stat_date, is_realtime,
                   sub_owner_id, sub_owner_name, company_name, raw_app_name, package_name,
                   matched_app_name, entity_id, entity_name, app_code, listing_status,
                   cost_fen, expose, click, download, convert_active, convert_register, balance_fen
            FROM ad_spend_daily
            {where_sql}
            {order_sql}
            LIMIT {det_limit}
            """,
            params,
        ).fetchall()
        for r in rows:
            cy = round((r["cost_fen"] or 0) / 100.0, 2)
            reg = int(r["convert_register"] or 0)
            bid_info = _resolve_bid_info(
                bids_map,
                r["channel"],
                f"{r['account_id']}:{r['sub_owner_id']}",
                r["package_name"] or "",
            )
            sub_oid = str(r["sub_owner_id"] or "").strip()
            bal_hit = sub_bal_detail_map.get((str(r["channel"] or "").strip().lower(), int(r["account_id"]), sub_oid))
            if bal_hit:
                cash_fen_val = bal_hit["cash_fen"]
                disc_fen_val = bal_hit["disc_fen"]
                sub_fen_val = bal_hit["tot_fen"]
            else:
                cash_fen_val = 0
                disc_fen_val = 0
                sub_fen_val = int(r["balance_fen"] or 0)
            items.append({
                "id": r["id"],
                "channel": r["channel"],
                "channel_label": SPEND_CHANNEL_LABELS.get(r["channel"], r["channel"]),
                "account_id": r["account_id"],
                "account_name": r["account_name"],
                "stat_date": r["stat_date"],
                "is_realtime": bool(r["is_realtime"]),
                "sub_owner_id": r["sub_owner_id"],
                "sub_owner_name": r["sub_owner_name"],
                "app_name": r["matched_app_name"] or r["raw_app_name"] or r["sub_owner_name"],
                "package_name": r["package_name"] or "",
                "entity_id": r["entity_id"],
                "entity_name": r["entity_name"] or r["company_name"] or "",
                "app_code": r["app_code"] or "",
                "listing_status": r["listing_status"] or "",
                "cost_yuan": cy,
                "cash_balance_yuan": round(cash_fen_val / 100.0, 2),
                "discount_balance_yuan": round(disc_fen_val / 100.0, 2),
                "sub_balance_yuan": round(sub_fen_val / 100.0, 2),
                "total_balance_yuan": round(sub_fen_val / 100.0, 2),
                "has_sub_balance": bool(bal_hit is not None or int(r["balance_fen"] or 0) > 0),
                "convert_bid_yuan": bid_info["convert_bid_yuan"],
                "convert_bid_display": bid_info["convert_bid_display"],
                "shallow_convert_name": bid_info["shallow_convert_name"],
                "active_group_count": bid_info["active_group_count"],
                "bid_groups_tip": bid_info["bid_groups_tip"],
                "convert_register": reg,
            })
        if sb in ("bid_desc", "bid_asc"):
            items.sort(key=lambda x: (x["convert_bid_yuan"], x["cost_yuan"]), reverse=(sb == "bid_desc"))
        elif sb in ("app_asc", "app_desc"):
            items.sort(key=lambda x: (x["app_name"] or ""), reverse=(sb == "app_desc"))
        elif sb in ("balance_desc", "balance_asc"):
            items.sort(key=lambda x: (x["sub_balance_yuan"], x["cost_yuan"]), reverse=(sb == "balance_desc"))
        elif sb in ("cash_desc", "cash_asc"):
            items.sort(key=lambda x: (x["cash_balance_yuan"], x["sub_balance_yuan"], x["cost_yuan"]), reverse=(sb == "cash_desc"))
        items = items[:500]
    else:
        # group_by == "app"（应用汇总严格不含今天实时：is_realtime = 0 AND stat_date < today_s）
        app_where_sql = f"{where_sql} AND is_realtime = 0 AND stat_date < ?"
        app_params = params + [today_s]
        app_orders = {
            "cost_asc": "ORDER BY total_fen ASC, latest_date DESC",
            "latest": "ORDER BY latest_date DESC, total_fen DESC",
            "date_desc": "ORDER BY latest_date DESC, total_fen DESC",
            "date_asc": "ORDER BY latest_date ASC, total_fen DESC",
            "yest_desc": "ORDER BY yest_fen DESC, total_fen DESC",
            "yest_asc": "ORDER BY yest_fen ASC, total_fen DESC",
        }
        order_sql = app_orders.get(sb, "ORDER BY total_fen DESC, latest_date DESC")
        app_limit = 1000 if sb in py_sort_keys else 400
        rows = conn.execute(
            f"""
            SELECT channel,
                   COALESCE(NULLIF(package_name, ''), NULLIF(matched_app_name, ''), sub_owner_id) AS app_key,
                   MAX(COALESCE(NULLIF(matched_app_name, ''), NULLIF(raw_app_name, ''), sub_owner_name)) AS app_name,
                   MAX(package_name) AS package_name,
                   MAX(entity_id) AS entity_id,
                   MAX(COALESCE(NULLIF(entity_name, ''), company_name)) AS entity_name,
                   MAX(app_code) AS app_code,
                   MAX(listing_status) AS listing_status,
                   GROUP_CONCAT(DISTINCT account_name) AS accounts,
                   GROUP_CONCAT(DISTINCT CASE WHEN sub_owner_id != '' THEN CAST(account_id AS TEXT) || ':' || sub_owner_id END) AS acc_sub_pairs,
                   SUM(cost_fen) AS total_fen,
                   SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END) AS yest_fen,
                   SUM(expose) AS expose,
                   SUM(click) AS click,
                   SUM(download) AS dl,
                   SUM(convert_register) AS reg,
                   MAX(stat_date) AS latest_date
            FROM ad_spend_daily
            {app_where_sql}
            GROUP BY channel, app_key
            {order_sql}
            LIMIT {app_limit}
            """,
            [yest_s] + app_params,
        ).fetchall()
        for r in rows:
            cy = round((r["total_fen"] or 0) / 100.0, 2)
            reg = int(r["reg"] or 0)
            bid_info = _resolve_bid_info(
                bids_map,
                r["channel"],
                r["acc_sub_pairs"] or "",
                r["package_name"] or "",
            )
            items.append({
                "channel": r["channel"],
                "channel_label": SPEND_CHANNEL_LABELS.get(r["channel"], r["channel"]),
                "app_key": r["app_key"],
                "app_name": r["app_name"] or "-",
                "package_name": r["package_name"] or "",
                "entity_id": r["entity_id"],
                "entity_name": r["entity_name"] or "",
                "app_code": r["app_code"] or "",
                "listing_status": r["listing_status"] or "",
                "accounts": (r["accounts"] or "").replace(",", " / "),
                "cost_yuan": cy,
                "today_cost_yuan": 0.0,
                "yesterday_cost_yuan": round((r["yest_fen"] or 0) / 100.0, 2),
                "convert_bid_yuan": bid_info["convert_bid_yuan"],
                "convert_bid_display": bid_info["convert_bid_display"],
                "shallow_convert_name": bid_info["shallow_convert_name"],
                "active_group_count": bid_info["active_group_count"],
                "bid_groups_tip": bid_info["bid_groups_tip"],
                "convert_register": reg,
                "latest_date": r["latest_date"] or "",
                "has_realtime": False,
            })
        if sb in ("bid_desc", "bid_asc"):
            items.sort(key=lambda x: (x["convert_bid_yuan"], x["cost_yuan"]), reverse=(sb == "bid_desc"))
        elif sb in ("app_asc", "app_desc"):
            items.sort(key=lambda x: (x["app_name"] or ""), reverse=(sb == "app_desc"))
        items = items[:400]

    last_spend_row = conn.execute(
        f"SELECT MAX(last_sync_at) AS mx FROM ad_spend_accounts WHERE {ch_in_plain}",
        ch_in_params,
    ).fetchone()
    has_bids_tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ad_spend_bids'").fetchone()
    last_bids_at = ""
    if has_bids_tbl:
        b_row = conn.execute(
            f"SELECT MAX(synced_at) AS mx FROM ad_spend_bids WHERE {ch_in_plain}",
            ch_in_params,
        ).fetchone()
        last_bids_at = (b_row["mx"] or "") if b_row else ""

    result = {
        "date_range": {
            "start_date": start_s,
            "end_date": end_s,
            "effective_start": effective_start,
            "effective_end": effective_end,
            "excludes_today_realtime": gb == "app",
            "empty_settled": empty_settled,
            "today": today_s,
            "yesterday": yest_s,
        },
        "cache_meta": {
            "from_cache": False,
            "data_version": data_version,
            "ttl_seconds": _SPEND_CACHE_TTL_SEC,
            "spend_interval_hours": 2,
            "meta_interval_hours": 24,
            "last_spend_sync_at": (last_spend_row["mx"] or "") if last_spend_row else "",
            "last_bids_sync_at": last_bids_at,
        },
        "allowed_channels": list(allowed_chs),
        "kpi": kpi,
        "by_channel": [ch_bucket[c] for c in allowed_chs],
        "by_date": by_date,
        "by_account": by_account,
        "total_items": len(items),
        "items": items,
    }
    _SPEND_SUMMARY_CACHE[cache_key] = (time.monotonic(), result)
    if gb in ("app", "detail"):
        out = dict(result)
        out["items"] = _attach_live_channel_listing_status(conn, result.get("items") or [], allowed_chs)
        return out
    return result


def warmup_default_spend_cache(conn) -> None:
    """预热默认消耗报表视图缓存，确保授权管理员首屏切换秒开。"""
    channels = ["oppo"]
    try:
        for ch in ("vivo", "rongyao"):
            if conn.execute("SELECT 1 FROM ad_spend_accounts WHERE channel = ? LIMIT 1", (ch,)).fetchone():
                channels.append(ch)
    except Exception:
        pass
    for ch in channels:
        for gb in ("app", "detail", "balance", "account"):
            try:
                _compute_spend_summary(channel=ch, start_date="", end_date="", account_id=None, q="", group_by=gb, sort_by="cost_desc", conn=conn)
            except Exception:
                pass


def _parse_optional_int(val: Optional[str], field_name: str = "account_id") -> Optional[int]:
    """容错解析可选整数查询参数：空字符串/None 返回 None，非法字符返回 400。"""
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field_name} 参数格式无效")


@router.get("/summary")
def get_spend_summary(
    channel: str = Query(""),
    start_date: str = Query(""),
    end_date: str = Query(""),
    account_id: Optional[str] = Query(None),
    q: str = Query(""),
    group_by: str = Query("app"),
    sort_by: str = Query("cost_desc"),
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """分渠道消耗报表总览（需消耗报表管理权限，按用户已授权渠道范围隔离）。"""
    parsed_account_id = _parse_optional_int(account_id, "account_id")
    ch = _assert_channel_allowed(user, channel, allow_empty=True)
    if parsed_account_id is not None:
        _assert_account_allowed(conn, user, parsed_account_id)
    allowed_chs = _get_allowed_channels_tuple(user)
    return _compute_spend_summary(ch, start_date, end_date, parsed_account_id, q, group_by, sort_by, conn, allowed_channels=allowed_chs)


@router.get("/app-trend")
def get_app_spend_trend(
    channel: str = Query("oppo"),
    package_name: str = Query(""),
    app_name: str = Query(""),
    start_date: str = Query(""),
    end_date: str = Query(""),
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """查询单款应用在指定区间内分日分代理账号消耗明细（按日期最新倒序）。"""
    ch = _assert_channel_allowed(user, channel, allow_empty=False)
    start_s, end_s, _, _ = _default_range(start_date, end_date)
    clauses = ["channel = ?", "stat_date >= ?", "stat_date <= ?"]
    params: List[Any] = [ch, start_s, end_s]
    if package_name.strip():
        clauses.append("package_name = ?")
        params.append(package_name.strip())
    elif app_name.strip():
        clauses.append("(matched_app_name = ? OR raw_app_name = ?)")
        params.extend([app_name.strip(), app_name.strip()])
    else:
        raise HTTPException(status_code=400, detail="请提供 package_name 或 app_name")

    rows = conn.execute(
        f"""
        SELECT stat_date, is_realtime, account_name, sub_owner_id, sub_owner_name,
               entity_name, company_name, cost_fen, expose, click, download, convert_register, synced_at
        FROM ad_spend_daily
        WHERE {" AND ".join(clauses)}
        ORDER BY stat_date DESC, cost_fen DESC
        LIMIT 200
        """,
        params,
    ).fetchall()
    items = []
    for r in rows:
        dl = int(r["download"] or 0)
        cy = round((r["cost_fen"] or 0) / 100.0, 2)
        items.append({
            "stat_date": r["stat_date"],
            "is_realtime": bool(r["is_realtime"]),
            "account_name": r["account_name"],
            "sub_owner_id": r["sub_owner_id"],
            "sub_owner_name": r["sub_owner_name"],
            "entity_name": r["entity_name"] or r["company_name"] or "",
            "cost_yuan": cy,
            "expose": int(r["expose"] or 0),
            "click": int(r["click"] or 0),
            "download": dl,
            "download_price_yuan": round(cy / dl, 2) if dl > 0 else 0.0,
            "convert_register": int(r["convert_register"] or 0),
            "synced_at": r["synced_at"],
        })
    return {"total": len(items), "items": items}


# ================= 管理员账号配置与实时同步接口 =================

class SpendAccountReq(BaseModel):
    channel: str = "oppo"
    account_name: str
    owner_id: str
    api_id: str
    api_key: str = ""
    customer_count: int = 0
    notes: str = ""
    enabled: bool = True
    poll_interval_minutes: int = 120
    sync_now: bool = False


class SpendBulkCsvReq(BaseModel):
    channel: str = "oppo"
    csv_text: str
    sync_now: bool = False


class SpendSyncReq(BaseModel):
    channel: str = ""
    account_id: Optional[int] = None
    start_date: str = ""
    end_date: str = ""
    days: int = 7
    include_today: bool = True
    sync_bids: bool = False


class SpendBidSyncReq(BaseModel):
    channel: str = ""
    account_id: Optional[int] = None
    days: int = 30


class VivoOAuthConfigReq(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    app_name: str = ""


class VivoOAuthExchangeReq(BaseModel):
    code: str
    state: str = ""
    sync_now: bool = True


def _render_vivo_oauth_html(
    *,
    title: str,
    badge_text: str,
    badge_ok: bool,
    heading: str,
    description: str,
    rows: List[tuple[str, str]],
) -> str:
    badge_bg = "rgba(40, 205, 65, 0.14)" if badge_ok else "rgba(0, 113, 227, 0.12)"
    badge_color = "#1d7a36" if badge_ok else "#0066cc"
    rows_html = "".join(
        f'<div class="kv-row"><span class="kv-k">{html.escape(k)}</span><span class="kv-v">{html.escape(v)}</span></div>'
        for k, v in rows
        if v
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} · APP 状态管理台</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px 16px;
      background: radial-gradient(circle at 18% 18%, rgba(0, 113, 227, 0.08), transparent 45%), #f5f5f7;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", "PingFang SC", "Hiragino Sans GB", "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", system-ui, sans-serif;
      color: #1d1d1f;
      -webkit-font-smoothing: antialiased;
    }}
    .card {{
      width: 100%;
      max-width: 480px;
      background: rgba(255, 255, 255, 0.94);
      border: 1px solid rgba(0, 0, 0, 0.08);
      border-radius: 20px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.10);
      padding: 28px 26px 24px;
    }}
    .pill {{
      display: inline-block;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      background: {badge_bg};
      color: {badge_color};
      margin-bottom: 12px;
    }}
    h1 {{
      margin: 0 0 8px;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
    }}
    p {{
      margin: 0 0 18px;
      font-size: 13.5px;
      line-height: 1.6;
      color: #6e6e73;
    }}
    .kv-box {{
      background: #fbfbfd;
      border: 1px solid rgba(0, 0, 0, 0.07);
      border-radius: 12px;
      padding: 10px 14px;
      margin-bottom: 20px;
    }}
    .kv-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 6px 0;
      font-size: 12.5px;
      border-bottom: 1px solid rgba(0, 0, 0, 0.05);
    }}
    .kv-row:last-child {{ border-bottom: none; }}
    .kv-k {{ color: #6e6e73; flex-shrink: 0; }}
    .kv-v {{ font-weight: 600; color: #1d1d1f; text-align: right; word-break: break-all; font-family: "SF Mono", Menlo, Consolas, monospace; }}
    .actions {{ display: flex; gap: 10px; flex-wrap: wrap; }}
    .btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      height: 36px;
      padding: 0 16px;
      border-radius: 10px;
      font-size: 13px;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
      border: 1px solid rgba(0, 0, 0, 0.12);
      background: #fff;
      color: #1d1d1f;
    }}
    .btn-primary {{
      background: #0071e3;
      border-color: #0071e3;
      color: #fff;
    }}
  </style>
</head>
<body>
  <div class="card">
    <span class="pill">{html.escape(badge_text)}</span>
    <h1>{html.escape(heading)}</h1>
    <p>{html.escape(description)}</p>
    {f'<div class="kv-box">{rows_html}</div>' if rows_html else ''}
    <div class="actions">
      <a class="btn btn-primary" href="../../../../#spend">返回消耗报表</a>
      <button class="btn" type="button" onclick="window.close()">关闭窗口</button>
    </div>
  </div>
</body>
</html>"""


@router.get("/accounts")
def list_spend_accounts(channel: str = Query(""), user: Dict[str, Any] = Depends(require_permission("spend")), conn=Depends(get_db)):
    ch = _assert_channel_allowed(user, channel, allow_empty=True)
    allowed_chs = _get_allowed_channels_tuple(user)
    in_sql, in_params = _channel_in_clause("channel", allowed_chs)
    clauses = [in_sql]
    params: List[Any] = list(in_params)
    if ch:
        clauses.append("channel = ?")
        params.append(ch)
    rows = conn.execute(
        f"SELECT * FROM ad_spend_accounts WHERE {' AND '.join(clauses)} ORDER BY id ASC",
        params,
    ).fetchall()
    items = []
    for r in rows:
        ch = (r["channel"] or "oppo").strip().lower()
        enc_val = r["api_key_enc"] or ""
        if ch == "vivo":
            vmeta = format_vivo_account_meta(enc_val)
            masked = vmeta["token_masked"]
            has_key = bool(masked or enc_val)
        else:
            raw_key = decrypt_text(enc_val)
            vmeta = {}
            masked = _mask_secret(raw_key)
            has_key = bool(raw_key)

        r_keys = set(r.keys())
        ag_cash_fen = int(r["cash_balance_fen"] or 0) if "cash_balance_fen" in r_keys else 0
        ag_disc_fen = int(r["discount_balance_fen"] or 0) if "discount_balance_fen" in r_keys else 0
        bal_synced_at = (r["balance_synced_at"] or "") if "balance_synced_at" in r_keys else ""

        items.append({
            "id": r["id"],
            "channel": ch,
            "channel_label": SPEND_CHANNEL_LABELS.get(ch, ch),
            "account_name": r["account_name"],
            "owner_id": r["owner_id"],
            "api_id": r["api_id"],
            "api_key_masked": masked,
            "has_key": has_key,
            "customer_count": int(r["customer_count"] or 0),
            "notes": r["notes"] or "",
            "enabled": bool(r["enabled"]),
            "poll_interval_minutes": int(r["poll_interval_minutes"] or 120),
            "last_sync_at": r["last_sync_at"] or "",
            "last_status": r["last_status"] or "未同步",
            "last_error": r["last_error"] or "",
            "last_summary": r["last_summary"] or "",
            "cash_balance_yuan": round(ag_cash_fen / 100.0, 2),
            "discount_balance_yuan": round(ag_disc_fen / 100.0, 2),
            "agency_balance_yuan": round((ag_cash_fen + ag_disc_fen) / 100.0, 2),
            "balance_synced_at": bal_synced_at,
            "token_expire_at": vmeta.get("token_expire_at", ""),
            "refresh_expire_at": vmeta.get("refresh_expire_at", ""),
            "account_level_label": vmeta.get("account_level_label", ""),
            "company_name": vmeta.get("company_name", ""),
        })
    return {"items": items}


@router.post("/accounts")
def save_spend_account(payload: SpendAccountReq, user: Dict[str, Any] = Depends(require_permission("spend")), conn=Depends(get_db)):
    admin = user["username"]
    ch = _assert_channel_allowed(user, payload.channel, allow_empty=False)
    try:
        acc_id = upsert_spend_account(
            conn,
            channel=ch,
            account_name=payload.account_name,
            owner_id=payload.owner_id,
            api_id=payload.api_id,
            api_key=payload.api_key,
            customer_count=payload.customer_count,
            notes=payload.notes,
            enabled=payload.enabled,
            poll_interval_minutes=payload.poll_interval_minutes,
        )
        write_audit_log(conn, admin, "ad_spend", acc_id, payload.account_name, "config", {}, {"channel": ch, "owner_id": payload.owner_id}, utcnow_iso())
        conn.commit()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    sync_res = None
    if payload.sync_now:
        sync_res = sync_spend_accounts(conn, account_id=acc_id, days=7, include_today=True, actor=f"spend_cfg:{admin}")
    invalidate_spend_cache()
    return {"ok": True, "account_id": acc_id, "sync_result": sync_res}


@router.post("/accounts/bulk-import")
def bulk_import_spend_accounts(payload: SpendBulkCsvReq, user: Dict[str, Any] = Depends(require_permission("spend")), conn=Depends(get_db)):
    admin = user["username"]
    ch = _assert_channel_allowed(user, payload.channel, allow_empty=False)
    try:
        res = bulk_import_accounts_csv(conn, payload.csv_text, channel=ch, actor=f"spend_import:{admin}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    sync_res = None
    if payload.sync_now and res["imported"] > 0:
        sync_res = sync_spend_accounts(conn, channel=ch, days=7, include_today=True, actor=f"spend_import:{admin}")
    invalidate_spend_cache()
    return {**res, "sync_result": sync_res}


@router.delete("/accounts/{account_id}")
def delete_spend_account(account_id: int, user: Dict[str, Any] = Depends(require_permission("spend")), conn=Depends(get_db)):
    admin = user["username"]
    row = _assert_account_allowed(conn, user, account_id)
    conn.execute("DELETE FROM ad_spend_accounts WHERE id = ?", (account_id,))
    write_audit_log(conn, admin, "ad_spend", account_id, row["account_name"], "delete", {}, {}, utcnow_iso())
    conn.commit()
    invalidate_spend_cache()
    return {"ok": True}


class SpendAccountPatchReq(BaseModel):
    account_name: str
    notes: Optional[str] = None


@router.patch("/accounts/{account_id}")
def rename_spend_account(
    account_id: int,
    payload: SpendAccountPatchReq,
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """自定义修改二次代理商/广告主账号展示名称（同步更新 ad_spend_daily 中的 account_name）。"""
    admin = user["username"]
    new_name = (payload.account_name or "").strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="账号名称不能为空")
    row = _assert_account_allowed(conn, user, account_id)
    old_name = row["account_name"] or ""
    new_notes = payload.notes.strip() if payload.notes is not None else (row["notes"] or "")
    now = utcnow_iso()
    conn.execute(
        "UPDATE ad_spend_accounts SET account_name = ?, notes = ?, updated_at = ? WHERE id = ?",
        (new_name, new_notes, now, account_id),
    )
    conn.execute(
        "UPDATE ad_spend_daily SET account_name = ?, updated_at = ? WHERE account_id = ?",
        (new_name, now, account_id),
    )
    write_audit_log(
        conn,
        admin,
        "ad_spend",
        account_id,
        f"{row['channel']}:{new_name}",
        "rename",
        {"account_name": old_name},
        {"account_name": new_name, "notes": new_notes},
        now,
    )
    conn.commit()
    invalidate_spend_cache()
    return {"ok": True, "account_id": account_id, "account_name": new_name, "notes": new_notes}


@router.post("/sync")
def trigger_spend_sync(payload: Optional[SpendSyncReq] = None, user: Dict[str, Any] = Depends(require_permission("spend")), conn=Depends(get_db)):
    admin = user["username"]
    p = payload or SpendSyncReq()
    allowed_chs = _get_allowed_channels_tuple(user)
    if p.account_id is not None:
        _assert_account_allowed(conn, user, p.account_id)
    ch = _assert_channel_allowed(user, p.channel, allow_empty=True)
    res = sync_spend_accounts(
        conn,
        channel=ch,
        account_id=p.account_id,
        start_date=p.start_date,
        end_date=p.end_date,
        days=p.days,
        include_today=p.include_today,
        only_enabled=False,
        sync_bids=p.sync_bids,
        actor=f"spend_run:{admin}",
        allowed_channels=allowed_chs,
    )
    invalidate_spend_cache()
    return res


@router.post("/sync-bids")
def trigger_spend_bid_sync(payload: Optional[SpendBidSyncReq] = None, user: Dict[str, Any] = Depends(require_permission("spend")), conn=Depends(get_db)):
    admin = user["username"]
    p = payload or SpendBidSyncReq()
    allowed_chs = _get_allowed_channels_tuple(user)
    target_ch = _assert_channel_allowed(user, p.channel, allow_empty=True)
    if p.account_id is not None:
        acc_row = _assert_account_allowed(conn, user, p.account_id)
        if not target_ch:
            target_ch = (acc_row.get("channel") or "").strip().lower()

    if target_ch == "vivo":
        res = sync_vivo_target_bids(conn, account_id=p.account_id, days=p.days, actor=f"spend_bids:{admin}")
    elif target_ch == "rongyao":
        res = sync_honor_target_bids(conn, account_id=p.account_id, days=p.days, actor=f"spend_bids:{admin}")
    elif target_ch == "oppo" or p.account_id is not None:
        res = sync_oppo_target_bids(conn, account_id=p.account_id, days=p.days, actor=f"spend_bids:{admin}")
    else:
        oppo_res = sync_oppo_target_bids(conn, account_id=None, days=p.days, actor=f"spend_bids:{admin}") if "oppo" in allowed_chs else {}
        vivo_res = sync_vivo_target_bids(conn, account_id=None, days=p.days, actor=f"spend_bids:{admin}") if "vivo" in allowed_chs else {}
        honor_res = sync_honor_target_bids(conn, account_id=None, days=p.days, actor=f"spend_bids:{admin}") if "rongyao" in allowed_chs else {}
        res = {
            "total_targets": int(oppo_res.get("total_targets", 0)) + int(vivo_res.get("total_targets", 0)) + int(honor_res.get("total_targets", 0)),
            "updated": int(oppo_res.get("updated", 0)) + int(vivo_res.get("updated", 0)) + int(honor_res.get("updated", 0)),
            "no_bid": int(oppo_res.get("no_bid", 0)) + int(vivo_res.get("no_bid", 0)) + int(honor_res.get("no_bid", 0)),
            "failed": int(oppo_res.get("failed", 0)) + int(vivo_res.get("failed", 0)) + int(honor_res.get("failed", 0)),
            "oppo": oppo_res,
            "vivo": vivo_res,
            "rongyao": honor_res,
        }
    invalidate_spend_cache()
    return res


@router.get("/vivo/oauth/config")
def get_vivo_oauth_config_api(
    state_label: str = Query(""),
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """获取 vivo 商业开放平台 OAuth 2.0 应用配置与一键授权链接。"""
    _assert_channel_allowed(user, "vivo", allow_empty=False)
    cfg = get_vivo_oauth_app_config(conn)
    auth_info = create_vivo_authorize_url(conn, state_label=state_label, actor=user["username"])
    return {
        "client_id": cfg["client_id"],
        "app_name": cfg["app_name"],
        "redirect_uri": cfg["redirect_uri"],
        "has_secret": cfg["has_secret"],
        "secret_masked": cfg["secret_masked"],
        "updated_at": cfg["updated_at"],
        "authorize_url": auth_info["authorize_url"],
        "state": auth_info["state"],
    }


@router.post("/vivo/oauth/config")
def save_vivo_oauth_config_api(
    payload: VivoOAuthConfigReq,
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """保存 vivo 商业开放平台独立应用 Client ID / Secret（Fernet 加密存储）与回调地址。"""
    _assert_channel_allowed(user, "vivo", allow_empty=False)
    try:
        cfg = save_vivo_oauth_app_config(
            conn,
            client_id=payload.client_id,
            client_secret=payload.client_secret,
            redirect_uri=payload.redirect_uri,
            app_name=payload.app_name,
            actor=user["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    auth_info = create_vivo_authorize_url(conn, actor=user["username"])
    return {
        "ok": True,
        "client_id": cfg["client_id"],
        "app_name": cfg["app_name"],
        "redirect_uri": cfg["redirect_uri"],
        "has_secret": cfg["has_secret"],
        "secret_masked": cfg["secret_masked"],
        "updated_at": cfg["updated_at"],
        "authorize_url": auth_info["authorize_url"],
        "state": auth_info["state"],
    }


@router.post("/vivo/oauth/exchange")
def exchange_vivo_oauth_code_api(
    payload: VivoOAuthExchangeReq,
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """手动提交 vivo OAuth 回调 code 换取长效 Token，并可选立即同步消耗与出价。"""
    _assert_channel_allowed(user, "vivo", allow_empty=False)
    admin = user["username"]
    try:
        auth_res = exchange_vivo_oauth_code(conn, payload.code, state=payload.state, actor=f"vivo_manual:{admin}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    sync_res = None
    if payload.sync_now and auth_res.get("account_id"):
        sync_res = sync_spend_accounts(
            conn,
            account_id=int(auth_res["account_id"]),
            days=7,
            include_today=True,
            sync_bids=True,
            actor=f"vivo_manual:{admin}",
        )
    invalidate_spend_cache()
    return {**auth_res, "sync_result": sync_res}


def _bg_sync_vivo_after_oauth(account_id: int) -> None:
    bg_conn = get_connection()
    try:
        sync_spend_accounts(
            bg_conn,
            account_id=account_id,
            days=7,
            include_today=True,
            sync_bids=True,
            actor="vivo_oauth_callback",
        )
        invalidate_spend_cache()
    except Exception:
        pass
    finally:
        bg_conn.close()


@router.get("/vivo/oauth/callback", response_class=HTMLResponse)
def vivo_oauth_callback(
    code: str = Query(""),
    state: str = Query(""),
    error: str = Query(""),
    error_description: str = Query(""),
    conn=Depends(get_db),
):
    """vivo 商业开放平台 OAuth 2.0 线上回调接口（公开地址，完成授权换票与后台首次拉取）。"""
    if error:
        desc = error_description or error
        return HTMLResponse(
            content=_render_vivo_oauth_html(
                title="vivo 授权未完成",
                badge_text="授权未通过",
                badge_ok=False,
                heading="vivo 商业开放平台授权取消或失败",
                description=f"开放平台返回信息：{desc}",
                rows=[("State", state)] if state else [],
            ),
            status_code=200,
        )

    if not (code or "").strip():
        cfg = get_vivo_oauth_app_config(conn)
        return HTMLResponse(
            content=_render_vivo_oauth_html(
                title="vivo OAuth 回调就绪",
                badge_text="回调地址已就绪",
                badge_ok=True,
                heading="vivo 商业开放平台 OAuth 2.0 回调接口运行正常",
                description="请登录「API 同步中心 → 推广平台 API」，保存应用 Secret 后点击「前往 vivo 商业开放平台一键授权」发起真实授权。",
                rows=[
                    ("应用名称", cfg["app_name"]),
                    ("Client ID", cfg["client_id"]),
                    ("Secret 状态", f"已配置 ({cfg['secret_masked']})" if cfg["has_secret"] else "未填写"),
                    ("回调地址", cfg["redirect_uri"]),
                ],
            ),
            status_code=200,
        )

    try:
        res = exchange_vivo_oauth_code(conn, code, state=state, actor="vivo_oauth_callback")
        invalidate_spend_cache()
    except Exception as exc:
        return HTMLResponse(
            content=_render_vivo_oauth_html(
                title="vivo 授权换票失败",
                badge_text="换票异常",
                badge_ok=False,
                heading="接收回调成功，但换取 Access Token 失败",
                description=str(exc),
                rows=[
                    ("回调 State", state or "-"),
                    ("授权码 Code", (code[:8] + "...") if len(code) > 8 else code),
                ],
            ),
            status_code=200,
        )

    if os.environ.get("APP_DISABLE_SCHEDULER") != "1" and res.get("account_id"):
        t = threading.Thread(target=_bg_sync_vivo_after_oauth, args=(int(res["account_id"]),), daemon=True)
        t.start()

    return HTMLResponse(
        content=_render_vivo_oauth_html(
            title="vivo 授权成功",
            badge_text="授权成功 · 已加密入库",
            badge_ok=True,
            heading=f"已成功接入 vivo 账号：{res['account_name']}",
            description="360 天 Access Token 与 365 天 Refresh Token 已加密保存，后台正在同步近 7 天消耗报表与广告计划目标转化出价，请返回「消耗报表 → vivo 渠道」查看。",
            rows=[
                ("授权账号", res["account_name"]),
                ("账户层级", res.get("account_level_label") or "-"),
                ("账户 UUID", res["owner_id"]),
                ("所属主体", res.get("company_name") or "-"),
                ("Access Token 有效期", res.get("token_expire_at") or "360天"),
                ("Refresh Token 有效期", res.get("refresh_expire_at") or "365天"),
            ],
        ),
        status_code=200,
    )


_SPEND_EXPORT_HEADERS = [
    "日期", "渠道", "代理账号", "子账户ID", "子账户名称", "主体名称", "应用名称", "包名",
    "AppCode", "台账状态", "消耗(元)", "子账户余额(元)", "目标转化出价(元)",
    "浅层转化目标", "数据口径", "曝光", "点击", "下载", "注册",
]


def _query_spend_export_rows(
    conn,
    ch: str,
    start_s: str,
    end_s: str,
    parsed_account_id: Optional[int],
    q: str,
    sort_by: str,
    allowed_chs: Tuple[str, ...],
) -> List[Dict[str, Any]]:
    """查询并格式化分日分应用消耗导出明细（供 CSV 与 .xlsx 共用）。"""
    where_sql, params = _build_where(ch, start_s, end_s, parsed_account_id, q, allowed_channels=allowed_chs)
    bids_map = _load_spend_bids_map(conn, ch, allowed_channels=allowed_chs)
    status_map = load_channel_listing_status_map(conn, channels=allowed_chs)
    sub_bal_exp_map: Dict[tuple, int] = {}
    has_sub_bal_exp = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ad_spend_sub_balances'").fetchone()
    )
    if has_sub_bal_exp:
        ch_in_e, ch_in_e_params = _channel_in_clause("b.channel", allowed_chs)
        se_clauses = [ch_in_e, "(COALESCE(a.owner_id, '') = '' OR b.sub_owner_id != a.owner_id)"]
        se_params: List[Any] = list(ch_in_e_params)
        if ch:
            se_clauses.append("b.channel = ?")
            se_params.append(ch)
        if parsed_account_id is not None:
            se_clauses.append("b.account_id = ?")
            se_params.append(parsed_account_id)
        for br in conn.execute(
            f"""
            SELECT b.channel, b.account_id, b.sub_owner_id, b.total_balance_fen
            FROM ad_spend_sub_balances b
            JOIN ad_spend_accounts a ON a.id = b.account_id
            WHERE {' AND '.join(se_clauses)}
            """,
            se_params,
        ).fetchall():
            sub_bal_exp_map[(str(br["channel"] or "").strip().lower(), int(br["account_id"]), str(br["sub_owner_id"] or "").strip())] = int(br["total_balance_fen"] or 0)

    raw_rows = conn.execute(
        f"""
        SELECT id, stat_date, channel, account_id, account_name, sub_owner_id, sub_owner_name,
               COALESCE(NULLIF(entity_name, ''), company_name) AS entity_lbl,
               COALESCE(NULLIF(matched_app_name, ''), NULLIF(raw_app_name, ''), sub_owner_name) AS app_lbl,
               package_name, app_code, listing_status,
               cost_fen, is_realtime, expose, click, download, convert_register, balance_fen
        FROM ad_spend_daily
        {where_sql}
        ORDER BY stat_date DESC, cost_fen DESC, id DESC
        """,
        params,
    ).fetchall()

    out: List[Dict[str, Any]] = []
    for r in raw_rows:
        bid_info = _resolve_bid_info(
            bids_map,
            r["channel"],
            f"{r['account_id']}:{r['sub_owner_id']}",
            r["package_name"] or "",
        )
        live_status = resolve_channel_listing_status(
            status_map,
            r["channel"] or "",
            r["package_name"] or "",
            r["app_lbl"] or "",
        )
        sub_key = (str(r["channel"] or "").strip().lower(), int(r["account_id"]), str(r["sub_owner_id"] or "").strip())
        sub_bal_fen = sub_bal_exp_map[sub_key] if sub_key in sub_bal_exp_map else int(r["balance_fen"] or 0)
        cost_fen = int(r["cost_fen"] or 0)
        out.append({
            "id": int(r["id"]),
            "stat_date": r["stat_date"],
            "channel_label": SPEND_CHANNEL_LABELS.get(r["channel"], r["channel"]),
            "account_name": r["account_name"],
            "sub_owner_id": r["sub_owner_id"],
            "sub_owner_name": r["sub_owner_name"],
            "entity_lbl": r["entity_lbl"],
            "app_lbl": r["app_lbl"],
            "package_name": r["package_name"],
            "app_code": r["app_code"],
            "live_status": live_status,
            "cost_fen": cost_fen,
            "cost_yuan": round(cost_fen / 100.0, 2),
            "sub_bal_fen": sub_bal_fen,
            "sub_bal_yuan": round(sub_bal_fen / 100.0, 2),
            "bid_yuan": round(float(bid_info["convert_bid_yuan"] or 0), 2) if bid_info["convert_bid_yuan"] > 0 else None,
            "shallow_convert": bid_info["shallow_convert_name"] if bid_info["shallow_convert_name"] != "-" else "",
            "data_scope": "今日实时" if r["is_realtime"] else "官方结算",
            "expose": int(r["expose"] or 0),
            "click": int(r["click"] or 0),
            "download": int(r["download"] or 0),
            "convert_register": int(r["convert_register"] or 0),
        })

    sb = (sort_by or "cost_desc").strip().lower()
    if sb == "cost_asc":
        out.sort(key=lambda x: (x["cost_fen"], x["stat_date"], x["id"]))
    elif sb == "balance_desc":
        out.sort(key=lambda x: (x["sub_bal_fen"], x["cost_fen"], x["stat_date"]), reverse=True)
    elif sb == "balance_asc":
        out.sort(key=lambda x: (x["sub_bal_fen"], x["cost_fen"], x["stat_date"]))
    elif sb == "date_asc":
        out.sort(key=lambda x: (x["stat_date"], x["cost_fen"], x["id"]))
    elif sb in ("date_desc", "latest", "yest_desc"):
        out.sort(key=lambda x: (x["stat_date"], x["cost_fen"], x["id"]), reverse=True)
    else:
        out.sort(key=lambda x: (x["cost_fen"], x["stat_date"], x["id"]), reverse=True)
    return out


@router.get("/export")
def export_spend_csv(
    channel: str = Query(""),
    start_date: str = Query(""),
    end_date: str = Query(""),
    account_id: Optional[str] = Query(None),
    q: str = Query(""),
    sort_by: str = Query("cost_desc"),
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """导出当前筛选条件下分日分应用消耗报表 CSV（UTF-8 BOM，Excel 可直接打开）。"""
    parsed_account_id = _parse_optional_int(account_id, "account_id")
    ch = _assert_channel_allowed(user, channel, allow_empty=True)
    if parsed_account_id is not None:
        _assert_account_allowed(conn, user, parsed_account_id)
    allowed_chs = _get_allowed_channels_tuple(user)
    start_s, end_s, _, _ = _default_range(start_date, end_date, "detail")
    rows = _query_spend_export_rows(conn, ch, start_s, end_s, parsed_account_id, q, sort_by, allowed_chs)

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(_SPEND_EXPORT_HEADERS)
    for r in rows:
        writer.writerow([
            r["stat_date"],
            r["channel_label"],
            r["account_name"],
            r["sub_owner_id"],
            r["sub_owner_name"],
            r["entity_lbl"],
            r["app_lbl"],
            r["package_name"],
            r["app_code"],
            r["live_status"],
            f"{r['cost_yuan']:.2f}",
            f"{r['sub_bal_yuan']:.2f}",
            f"{r['bid_yuan']:.2f}" if r["bid_yuan"] is not None else "",
            r["shallow_convert"],
            r["data_scope"],
            r["expose"],
            r["click"],
            r["download"],
            r["convert_register"],
        ])

    filename = f"spend_report_{start_s}_to_{end_s}.csv"
    cn_name = quote(f"多渠道消耗报表_{start_s}_to_{end_s}.csv")
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"; filename*=UTF-8\'\'{cn_name}'},
    )


@router.get("/export-xlsx")
def export_spend_xlsx(
    channel: str = Query(""),
    start_date: str = Query(""),
    end_date: str = Query(""),
    account_id: Optional[str] = Query(None),
    q: str = Query(""),
    sort_by: str = Query("cost_desc"),
    user: Dict[str, Any] = Depends(require_permission("spend")),
    conn=Depends(get_db),
):
    """导出多渠道消耗与分代理户余额 Excel 表格（含代理户余额汇总与按日消耗明细两张工作表）。"""
    parsed_account_id = _parse_optional_int(account_id, "account_id")
    ch = _assert_channel_allowed(user, channel, allow_empty=True)
    if parsed_account_id is not None:
        _assert_account_allowed(conn, user, parsed_account_id)
    allowed_chs = _get_allowed_channels_tuple(user)
    start_s, end_s, _, _ = _default_range(start_date, end_date, "detail")

    summary = _compute_spend_summary(
        ch, start_s, end_s, parsed_account_id, q, "account", "total_balance_desc", conn, allowed_channels=allowed_chs
    )
    by_acc = summary.get("by_account") or []
    if parsed_account_id is not None:
        by_acc = [a for a in by_acc if int(a["account_id"]) == parsed_account_id]

    wb = openpyxl.Workbook()
    acc_headers = [
        "渠道", "代理账号", "ownerId / UUID", "二代户余额(元)", "子账户余额(元)",
        "总余额(元)", "有余额子户数", "去重子户总数", "今日消耗(元)", "昨日消耗(元)", "余额同步时间",
    ]
    acc_rows: List[List[Any]] = []
    bold_rows: set = set()
    ch_order = {"oppo": 0, "vivo": 1, "rongyao": 2}
    sorted_acc = sorted(
        by_acc,
        key=lambda a: (ch_order.get(str(a.get("channel") or "").lower(), 99), -float(a.get("total_balance_yuan") or 0), int(a.get("account_id") or 0)),
    )

    by_ch_groups: Dict[str, List[Dict[str, Any]]] = {}
    for a in sorted_acc:
        by_ch_groups.setdefault(str(a.get("channel") or ""), []).append(a)

    grand_ag_fen = 0
    grand_sub_fen = 0
    grand_tot_fen = 0
    grand_pos = 0
    grand_cnt = 0
    grand_today_fen = 0
    grand_yest_fen = 0

    for c_key, grp in by_ch_groups.items():
        ch_ag_fen = 0
        ch_sub_fen = 0
        ch_tot_fen = 0
        ch_pos = 0
        ch_cnt = 0
        ch_today_fen = 0
        ch_yest_fen = 0
        ch_label = grp[0].get("channel_label") or c_key
        for a in grp:
            ag_fen = round(float(a.get("agency_balance_yuan") or 0) * 100)
            sub_fen = round(float(a.get("sub_balance_yuan") or 0) * 100)
            tot_fen = round(float(a.get("total_balance_yuan") or 0) * 100)
            t_fen = round(float(a.get("today_cost_yuan") or 0) * 100)
            y_fen = round(float(a.get("yesterday_cost_yuan") or 0) * 100)
            pos_c = int(a.get("sub_positive_count") or 0)
            tot_c = int(a.get("sub_balance_count") or 0)
            ch_ag_fen += ag_fen
            ch_sub_fen += sub_fen
            ch_tot_fen += tot_fen
            ch_pos += pos_c
            ch_cnt += tot_c
            ch_today_fen += t_fen
            ch_yest_fen += y_fen
            acc_rows.append([
                ch_label,
                a.get("account_name") or "",
                a.get("owner_id") or "",
                round(ag_fen / 100.0, 2),
                round(sub_fen / 100.0, 2),
                round(tot_fen / 100.0, 2),
                pos_c,
                tot_c,
                round(t_fen / 100.0, 2),
                round(y_fen / 100.0, 2),
                a.get("balance_synced_at") or a.get("last_sync_at") or "",
            ])
        grand_ag_fen += ch_ag_fen
        grand_sub_fen += ch_sub_fen
        grand_tot_fen += ch_tot_fen
        grand_pos += ch_pos
        grand_cnt += ch_cnt
        grand_today_fen += ch_today_fen
        grand_yest_fen += ch_yest_fen
        if len(by_ch_groups) > 1 or len(grp) > 1:
            bold_rows.add(len(acc_rows))
            acc_rows.append([
                ch_label,
                f"{ch_label} 小计（{len(grp)} 个代理户）",
                "",
                round(ch_ag_fen / 100.0, 2),
                round(ch_sub_fen / 100.0, 2),
                round(ch_tot_fen / 100.0, 2),
                ch_pos,
                ch_cnt,
                round(ch_today_fen / 100.0, 2),
                round(ch_yest_fen / 100.0, 2),
                "",
            ])

    if sorted_acc:
        bold_rows.add(len(acc_rows))
        acc_rows.append([
            "全部合计",
            f"共 {len(sorted_acc)} 个代理户",
            "",
            round(grand_ag_fen / 100.0, 2),
            round(grand_sub_fen / 100.0, 2),
            round(grand_tot_fen / 100.0, 2),
            grand_pos,
            grand_cnt,
            round(grand_today_fen / 100.0, 2),
            round(grand_yest_fen / 100.0, 2),
            "",
        ])

    write_styled_sheet(
        wb,
        "代理户余额汇总",
        acc_headers,
        acc_rows,
        money_cols=(4, 5, 6, 9, 10),
        int_cols=(7, 8),
        bold_row_indices=bold_rows,
        use_active=True,
    )

    detail_rows = _query_spend_export_rows(conn, ch, start_s, end_s, parsed_account_id, q, sort_by, allowed_chs)
    det_sheet_rows = [
        [
            r["stat_date"],
            r["channel_label"],
            r["account_name"],
            r["sub_owner_id"],
            r["sub_owner_name"],
            r["entity_lbl"],
            r["app_lbl"],
            r["package_name"],
            r["app_code"],
            r["live_status"],
            r["cost_yuan"],
            r["sub_bal_yuan"],
            r["bid_yuan"] if r["bid_yuan"] is not None else "",
            r["shallow_convert"],
            r["data_scope"],
            r["expose"],
            r["click"],
            r["download"],
            r["convert_register"],
        ]
        for r in detail_rows
    ]
    write_styled_sheet(
        wb,
        "按日消耗明细",
        _SPEND_EXPORT_HEADERS,
        det_sheet_rows,
        money_cols=(11, 12, 13),
        int_cols=(16, 17, 18, 19),
    )

    buf = io.BytesIO()
    wb.save(buf)
    ascii_name = f"spend_report_{start_s}_to_{end_s}.xlsx"
    cn_name = quote(f"多渠道消耗与余额报表_{start_s}_to_{end_s}.xlsx")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{cn_name}'},
    )
