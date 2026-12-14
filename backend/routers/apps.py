# -*- coding: utf-8 -*-
"""APP 上架记录多维检索、单条详情与实时修改路由。"""

import csv
import io
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import openpyxl
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from backend.config import MAIN_PLATFORMS, PLATFORM_LABELS
from backend.db import ensure_vivo_mobile_reports_table, write_audit_log
from backend.deps import get_db, require_permission, require_view_permission
from backend.security import mask_email, mask_phone, utcnow_iso
from backend.services.cross_verify import _extract_version_from_text
from backend.services.excel_io import write_styled_sheet
from backend.services.status_normalizer import (
    is_offline_or_frozen_status,
    normalize_channel,
    normalize_listing_status_group,
)
from backend.services.vivo_audit_report import (
    backfill_vivo_mobile_reports_from_imap,
    cache_vivo_mobile_report,
    extract_vivo_mobile_report_urls,
)

router = APIRouter(prefix="/api/apps", tags=["apps"])

CN_TZ = timezone(timedelta(hours=8))


def _beijing_now() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _parse_extra(raw: Any) -> Dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extra_with_manual_verify(extra_raw: Any, listing_status: str) -> Optional[str]:
    """管理员手动确认非空且非「待验证」状态时，写入 manual_verified_at 并解除冲突标记。"""
    st = (listing_status or "").strip()
    if not st or st == "待验证":
        return None
    extra = _parse_extra(extra_raw)
    extra["manual_verified_at"] = _beijing_now()
    cv = extra.get("cross_verify")
    if isinstance(cv, dict) and cv.get("state") == "conflict":
        cv["state"] = "manual_confirmed"
        cv["note"] = (cv.get("note") or "") + "（管理员已人工确认）"
    return json.dumps(extra, ensure_ascii=False)


_STATUS_VERSION_PREFIX = {
    "审核中": "审核",
    "驳回": "驳回",
    "需整改": "整改",
    "已下架": "下架",
    "冻结拉黑": "冻结",
    "未提交/待定": "待提交",
}


def _fmt_ver(ver: str) -> str:
    s = (ver or "").strip()
    if not s:
        return ""
    return s if s.startswith(("v", "V")) else f"v{s}"


def _resolve_status_display(row: Dict[str, Any]) -> Dict[str, str]:
    """统一解析在架优先展示结构：先显示在架状态和版本，再显示审核/审核不通过新版本。"""
    st = (row.get("listing_status") or "").strip()
    grp = (row.get("status_group") or "").strip() or normalize_listing_status_group(st)
    ov = (row.get("online_version_name") or "").strip()
    uv = (row.get("update_version_name") or "").strip()
    if not ov and not uv:
        inferred = _extract_version_from_text(
            row.get("reject_reason") or "",
            row.get("rectify_reason") or "",
        )
        if inferred:
            if grp == "已上架":
                ov = inferred
            else:
                uv = inferred

    offline_or_frozen = is_offline_or_frozen_status(st, grp)
    if not offline_or_frozen and (grp == "已上架" or bool(ov)):
        pending_status = ""
        pending_short = ""
        if "驳回" in st or "不通过" in st or grp == "驳回":
            pending_status = "审核不通过"
            pending_short = "不通过"
        elif "审核" in st or grp == "审核中":
            pending_status = "审核中"
            pending_short = "审核中"

        online_ver = ov or (uv if not pending_status else "")
        online_lbl = _fmt_ver(online_ver)
        pending_lbl = ""
        if pending_status:
            p_ver = uv or ov
            pending_lbl = _fmt_ver(p_ver)
            on_part = f"已上架 {online_lbl}".strip()
            pend_part = f"{pending_status} {pending_lbl}".strip()
            sv_text = f"{on_part} · {pend_part}" if on_part else pend_part
            compact_parts = [p for p in (online_lbl, f"{pending_short}{pending_lbl}".strip()) if p]
            compact_sv = "/".join(compact_parts)
        else:
            if ov and uv and uv != ov:
                sv_text = f"在架 {_fmt_ver(ov)} · 新版 {_fmt_ver(uv)}"
                compact_sv = f"{_fmt_ver(ov)}→{_fmt_ver(uv)}"
            elif online_lbl:
                sv_text = f"在架 {online_lbl}"
                compact_sv = online_lbl
            else:
                sv_text = "已上架"
                compact_sv = ""
        return {
            "display_status": "已上架",
            "display_status_group": "已上架",
            "online_version_label": online_lbl,
            "pending_status": pending_status,
            "pending_short": pending_short,
            "pending_version_label": pending_lbl,
            "status_version_text": sv_text,
            "compact_version_text": compact_sv,
        }

    prefix = _STATUS_VERSION_PREFIX.get(grp) or grp or st or "版本"
    ver = uv if offline_or_frozen else (uv or ov)
    ver_lbl = _fmt_ver(ver)
    sv_text = f"{prefix} {ver_lbl}".strip() if ver_lbl else (st or "")
    compact_sv = f"{prefix} {ver_lbl}".strip() if ver_lbl else ""
    return {
        "display_status": st or "未填写",
        "display_status_group": grp or "未提交/待定",
        "online_version_label": "",
        "pending_status": "",
        "pending_short": "",
        "pending_version_label": "",
        "status_version_text": sv_text,
        "compact_version_text": compact_sv,
    }


def _resolve_status_version(row: Dict[str, Any]) -> Tuple[str, str]:
    """按上架状态匹配生成具体版本号展示文案：(明细完整文案, 汇总紧凑文案)。"""
    d = _resolve_status_display(row)
    return d["status_version_text"], d["compact_version_text"]


def _load_promo_context(conn) -> Dict[str, Any]:
    """批量加载近 2 日消耗与广告流量场景/广告组诊断上下文，避免逐行查询。"""
    today_d = datetime.now(CN_TZ).date()
    today_str = today_d.strftime("%Y-%m-%d")
    yesterday_str = (today_d - timedelta(days=1)).strftime("%Y-%m-%d")

    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('ad_spend_daily', 'ad_spend_bids')"
        ).fetchall()
    }
    spend_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    if "ad_spend_daily" in tables:
        for r in conn.execute(
            """
            SELECT channel, package_name,
                   MAX(CASE WHEN stat_date = ? AND cost_fen > 0 THEN 1 ELSE 0 END) AS has_today,
                   MAX(CASE WHEN stat_date = ? AND cost_fen > 0 THEN 1 ELSE 0 END) AS has_yesterday,
                   MAX(CASE WHEN cost_fen > 0 THEN stat_date ELSE '' END) AS last_spend_date,
                   SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END) AS today_cost_fen,
                   SUM(CASE WHEN stat_date = ? THEN cost_fen ELSE 0 END) AS yesterday_cost_fen
            FROM ad_spend_daily
            WHERE package_name != ''
            GROUP BY channel, package_name
            """,
            (today_str, yesterday_str, today_str, yesterday_str),
        ).fetchall():
            spend_map[(r["channel"], r["package_name"])] = {
                "has_today": bool(r["has_today"]),
                "has_yesterday": bool(r["has_yesterday"]),
                "last_spend_date": (r["last_spend_date"] or "").strip(),
                "today_cost_fen": int(r["today_cost_fen"] or 0),
                "yesterday_cost_fen": int(r["yesterday_cost_fen"] or 0),
            }

    bid_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    if "ad_spend_bids" in tables:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(ad_spend_bids)").fetchall()}
        has_scene = "scene_supported" in cols
        scene_sql = "scene_supported, scene_msg" if has_scene else "-1 AS scene_supported, '' AS scene_msg"
        for r in conn.execute(
            f"""
            SELECT channel, package_name, active_group_count, total_group_count,
                   groups_json, {scene_sql}
            FROM ad_spend_bids
            WHERE package_name != ''
            ORDER BY updated_at DESC, id DESC
            """
        ).fetchall():
            key = (r["channel"], r["package_name"])
            entry = bid_map.setdefault(
                key,
                {
                    "active_group_count": 0,
                    "total_group_count": 0,
                    "scene_any_ok": False,
                    "scene_blocked": False,
                    "scene_msg": "",
                    "has_abnormal": False,
                    "has_paused": False,
                },
            )
            entry["active_group_count"] += int(r["active_group_count"] or 0)
            entry["total_group_count"] += int(r["total_group_count"] or 0)
            sc = int(r["scene_supported"]) if r["scene_supported"] is not None else -1
            if sc == 1:
                entry["scene_any_ok"] = True
            elif sc == 0:
                entry["scene_blocked"] = True
                if not entry["scene_msg"] and (r["scene_msg"] or "").strip():
                    entry["scene_msg"] = (r["scene_msg"] or "").strip()
            try:
                groups = json.loads(r["groups_json"] or "[]")
            except Exception:
                groups = []
            for g in groups:
                gst = str((g or {}).get("status") or "").strip()
                if "异常" in gst:
                    entry["has_abnormal"] = True
                if "暂停" in gst:
                    entry["has_paused"] = True

    return {
        "today": today_str,
        "yesterday": yesterday_str,
        "spend_map": spend_map,
        "bid_map": bid_map,
    }


def _compute_promo_status(row: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, str]:
    """根据近 2 日消耗、流量场景限制及上下架状态判定推广/投放状态及具体原因。"""
    ch = (row.get("channel") or "").strip().lower()
    pkg = (row.get("package_name") or "").strip()
    grp = (row.get("status_group") or "").strip()
    listing_st = (row.get("listing_status") or "").strip()
    freeze_until = (row.get("freeze_until") or "").strip()
    ov = (row.get("online_version_name") or "").strip()

    sp = ctx["spend_map"].get((ch, pkg)) if pkg else None
    bd = ctx["bid_map"].get((ch, pkg)) if pkg else None

    has_recent_spend = bool(sp and (sp["has_today"] or sp["has_yesterday"]))
    today_yuan = (sp["today_cost_fen"] / 100.0) if sp else 0.0
    yest_yuan = (sp["yesterday_cost_fen"] / 100.0) if sp else 0.0
    spend_tip = f"今日 ¥{today_yuan:.2f} / 昨日 ¥{yest_yuan:.2f}" if sp else "暂无消耗报表记录"

    blocker_status = ""
    blocker_tip = ""
    if bd and bd["scene_blocked"] and not bd["scene_any_ok"]:
        raw_msg = bd["scene_msg"] or "该应用不支持在此流量场景投放"
        if "流量场景" in raw_msg or "不支持" in raw_msg:
            blocker_status = "流量场景受限"
        elif "下架" in raw_msg:
            blocker_status = "应用已下架"
        elif "异常" in raw_msg:
            blocker_status = "应用状态异常"
        else:
            blocker_status = raw_msg[:18]
        blocker_tip = f"{raw_msg}（{spend_tip}）"
    elif grp == "已下架" or "下架" in listing_st:
        blocker_status = "应用已下架"
        blocker_tip = f"渠道状态为「{listing_st or '已下架'}」，限制投放（{spend_tip}）"
    elif grp == "冻结拉黑" or freeze_until or "冻结" in listing_st:
        blocker_status = "应用已冻结(限制投放)"
        frz_note = f"，冻结至 {freeze_until}" if freeze_until else ""
        blocker_tip = f"渠道状态异常/冻结{frz_note}（{spend_tip}）"
    elif bd and bd["has_abnormal"] and bd["active_group_count"] == 0:
        blocker_status = "应用状态异常"
        blocker_tip = f"广告组状态显示「应用状态异常」且无启动中广告组（{spend_tip}）"
    elif grp in ("驳回", "审核中", "未提交/待定") and not ov and not has_recent_spend:
        blocker_status = f"未上架({grp})"
        blocker_tip = f"当前处于{grp}且无在架版本（{spend_tip}）"

    if blocker_status:
        return {
            "promo_status": blocker_status,
            "promo_level": "blocked",
            "promo_reason_tip": blocker_tip,
        }

    if has_recent_spend:
        scene_note = " · 流量场景可投放" if (bd and bd["scene_any_ok"]) else ""
        return {
            "promo_status": "投放中",
            "promo_level": "active",
            "promo_reason_tip": f"近期正常产生消耗（{spend_tip}{scene_note}）",
        }

    if sp is None and bd is None:
        return {
            "promo_status": "未接入消耗报表",
            "promo_level": "idle",
            "promo_reason_tip": "消耗报表中暂无该包名近30天记录",
        }
    if bd and bd["total_group_count"] > 0 and bd["active_group_count"] == 0 and bd["has_paused"]:
        return {
            "promo_status": "计划已暂停(近2日无消耗)",
            "promo_level": "idle",
            "promo_reason_tip": f"广告组均处于暂停状态（{spend_tip}）",
        }
    if sp and sp["last_spend_date"]:
        return {
            "promo_status": f"近2日无消耗(最近 {sp['last_spend_date']})",
            "promo_level": "idle",
            "promo_reason_tip": f"最近产生消耗日期为 {sp['last_spend_date']}（{spend_tip}）",
        }
    return {
        "promo_status": "近2日无消耗",
        "promo_level": "idle",
        "promo_reason_tip": f"昨日与今日均未产生消耗（{spend_tip}）",
    }


class AppCreateReq(BaseModel):
    sheet_name: str = "手动新增"
    sheet_type: str = "商店"
    app_code: str = ""
    app_name: str
    app_id: str = ""
    entity_id: Optional[int] = None
    raw_company: str = ""
    package_name: str = ""
    channel: str
    online_version_name: str = ""
    online_version_code: str = ""
    promo_status: str = ""
    listing_status: str = "审核中"
    update_version_name: str = ""
    update_version_code: str = ""
    reject_reason: str = ""
    rectify_reason: str = ""
    freeze_until: str = ""
    short_desc: str = ""
    app_intro: str = ""


class AppPatchReq(BaseModel):
    app_name: Optional[str] = None
    app_code: Optional[str] = None
    app_id: Optional[str] = None
    entity_id: Optional[int] = None
    package_name: Optional[str] = None
    channel: Optional[str] = None
    listing_status: Optional[str] = None
    promo_status: Optional[str] = None
    online_version_name: Optional[str] = None
    online_version_code: Optional[str] = None
    update_version_name: Optional[str] = None
    update_version_code: Optional[str] = None
    submit_time: Optional[str] = None
    reject_reason: Optional[str] = None
    rectify_reason: Optional[str] = None
    freeze_until: Optional[str] = None
    short_desc: Optional[str] = None


class BatchUpdateReq(BaseModel):
    ids: List[int]
    listing_status: Optional[str] = None
    promo_status: Optional[str] = None
    freeze_until: Optional[str] = None
    rectify_reason: Optional[str] = None
    reject_reason: Optional[str] = None


class GroupChannelSaveItem(BaseModel):
    id: Optional[int] = None
    channel: str
    listing_status: str = ""
    promo_status: str = ""
    online_version_name: str = ""
    freeze_until: str = ""
    reject_reason: str = ""
    rectify_reason: str = ""
    delete: bool = False


class AppCodePatchReq(BaseModel):
    app_code: str = ""
    sync_group: bool = True


class SaveGroupChannelsReq(BaseModel):
    sheet_name: str = "手动新增"
    sheet_type: str = "商店"
    app_code: Optional[str] = None
    app_name: Optional[str] = None
    package_name: Optional[str] = None
    entity_id: Optional[int] = None
    sync_app_name: bool = False
    channels: List[GroupChannelSaveItem]


@router.get("/filters")
def get_app_filters(_viewer=Depends(require_view_permission("apps_view")), conn=Depends(get_db)):
    sheets = [
        dict(r)
        for r in conn.execute(
            "SELECT sheet_name, sheet_type, COUNT(*) AS count FROM app_listings GROUP BY sheet_name, sheet_type ORDER BY count DESC"
        ).fetchall()
    ]
    channels = [
        {**dict(r), "label": PLATFORM_LABELS.get(r["channel"], r["channel"])}
        for r in conn.execute(
            "SELECT channel, COUNT(*) AS count FROM app_listings WHERE channel != '' GROUP BY channel ORDER BY count DESC"
        ).fetchall()
    ]
    status_groups = [
        dict(r)
        for r in conn.execute(
            "SELECT status_group, COUNT(*) AS count FROM app_listings GROUP BY status_group ORDER BY count DESC"
        ).fetchall()
    ]
    listing_statuses = [
        dict(r)
        for r in conn.execute(
            "SELECT listing_status, COUNT(*) AS count FROM app_listings WHERE listing_status != '' GROUP BY listing_status ORDER BY count DESC LIMIT 50"
        ).fetchall()
    ]
    promo_statuses = [
        dict(r)
        for r in conn.execute(
            "SELECT promo_status, COUNT(*) AS count FROM app_listings WHERE promo_status != '' GROUP BY promo_status ORDER BY count DESC LIMIT 30"
        ).fetchall()
    ]
    entities = [
        dict(r)
        for r in conn.execute(
            """
            SELECT e.id, e.full_name, e.short_name, COUNT(a.id) AS count
            FROM entities e
            LEFT JOIN app_listings a ON a.entity_id = e.id
            GROUP BY e.id
            HAVING count > 0 OR EXISTS (SELECT 1 FROM developer_accounts d WHERE d.entity_id = e.id)
            ORDER BY count DESC, e.id ASC
            """
        ).fetchall()
    ]
    return {
        "sheets": sheets,
        "channels": channels,
        "status_groups": status_groups,
        "listing_statuses": listing_statuses,
        "promo_statuses": promo_statuses,
        "entities": entities,
    }


GROUP_KEY_EXPR = (
    "CASE "
    "WHEN TRIM(a.package_name) != '' THEN 'pkg:' || LOWER(TRIM(a.package_name)) "
    "WHEN TRIM(a.app_name) != '' THEN 'name:' || LOWER(TRIM(a.app_name)) "
    "WHEN TRIM(a.app_code) != '' THEN 'code:' || TRIM(a.app_code) "
    "ELSE 'id:' || CAST(a.id AS TEXT) END"
)


def _compute_group_key(row: Any) -> str:
    pkg = str(row["package_name"] or "").strip()
    if pkg:
        return f"pkg:{pkg.lower()}"
    nm = str(row["app_name"] or "").strip()
    if nm:
        return f"name:{nm.lower()}"
    code = str(row["app_code"] or "").strip()
    if code:
        return f"code:{code}"
    return f"id:{row['id']}"


def _pick_display_sheet_name(recs: List[Dict[str, Any]]) -> str:
    for r in recs:
        sn = (r.get("sheet_name") or "").strip()
        if sn and sn != "未归类" and not sn.endswith(("开放平台", "邮箱直采", "同步新增")):
            return sn
    return recs[0]["sheet_name"]


def _parse_optional_int(val: Optional[str]) -> Optional[int]:
    """兼容前端传入空字符串 entity_id='' 的情形，安全解析可选整数。"""
    if val is None:
        return None
    s = val.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"无效的整数参数: {val}")


_COMPOUND_EXACT_CHANNELS: Dict[str, Dict[str, Any]] = {
    "xiaomi": {"channel": "xiaomi", "base_channel": "xiaomi", "label": "小米", "match_channels": ["xiaomi"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "mi": {"channel": "xiaomi", "base_channel": "xiaomi", "label": "小米", "match_channels": ["xiaomi"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "小米": {"channel": "xiaomi", "base_channel": "xiaomi", "label": "小米", "match_channels": ["xiaomi"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "oppo": {"channel": "oppo", "base_channel": "oppo", "label": "OPPO", "match_channels": ["oppo"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "heytap": {"channel": "oppo", "base_channel": "oppo", "label": "OPPO", "match_channels": ["oppo"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "欢太": {"channel": "oppo", "base_channel": "oppo", "label": "OPPO", "match_channels": ["oppo"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "vivo": {"channel": "vivo", "base_channel": "vivo", "label": "vivo", "match_channels": ["vivo"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "huawei": {"channel": "huawei", "base_channel": "huawei", "label": "华为", "match_channels": ["huawei"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "agc": {"channel": "huawei", "base_channel": "huawei", "label": "华为", "match_channels": ["huawei"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "华为": {"channel": "huawei", "base_channel": "huawei", "label": "华为", "match_channels": ["huawei"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "rongyao": {"channel": "rongyao", "base_channel": "rongyao", "label": "荣耀", "match_channels": ["rongyao"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "honor": {"channel": "rongyao", "base_channel": "rongyao", "label": "荣耀", "match_channels": ["rongyao"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "荣耀": {"channel": "rongyao", "base_channel": "rongyao", "label": "荣耀", "match_channels": ["rongyao"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "hongmeng": {"channel": "harmony", "base_channel": "harmony", "label": "鸿蒙", "match_channels": ["harmony"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "harmony": {"channel": "harmony", "base_channel": "harmony", "label": "鸿蒙", "match_channels": ["harmony"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "harmonyos": {"channel": "harmony", "base_channel": "harmony", "label": "鸿蒙", "match_channels": ["harmony"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "hm": {"channel": "harmony", "base_channel": "harmony", "label": "鸿蒙", "match_channels": ["harmony"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "鸿蒙": {"channel": "harmony", "base_channel": "harmony", "label": "鸿蒙", "match_channels": ["harmony"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "yingyongbao": {"channel": "yingyongbao", "base_channel": "yingyongbao", "label": "应用宝", "match_channels": ["yingyongbao"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "yyb": {"channel": "yingyongbao", "base_channel": "yingyongbao", "label": "应用宝", "match_channels": ["yingyongbao"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "应用宝": {"channel": "yingyongbao", "base_channel": "yingyongbao", "label": "应用宝", "match_channels": ["yingyongbao"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "chuanyin": {"channel": "chuanyin", "base_channel": "chuanyin", "label": "传音", "match_channels": ["chuanyin"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "传音": {"channel": "chuanyin", "base_channel": "chuanyin", "label": "传音", "match_channels": ["chuanyin"], "prefixes": [], "fallback_channels": [], "is_feed": False},
    "华为信息流": {"channel": "xxl_huawei", "base_channel": "huawei", "label": "华为信息流", "match_channels": ["xxl_huawei"], "prefixes": ["xxl_huawei"], "fallback_channels": ["huawei"], "is_feed": True},
    "百度": {"channel": "xxl_baidu", "base_channel": "xxl_baidu", "label": "百度", "match_channels": ["xxl_baidu", "baidu"], "prefixes": ["xxl_baidu", "baidu"], "fallback_channels": [], "is_feed": True},
    "百度信息流": {"channel": "xxl_baidu", "base_channel": "xxl_baidu", "label": "百度", "match_channels": ["xxl_baidu", "baidu"], "prefixes": ["xxl_baidu", "baidu"], "fallback_channels": [], "is_feed": True},
    "oppo信息流": {"channel": "xxl_oppo", "base_channel": "oppo", "label": "OPPO信息流", "match_channels": ["xxl_oppo"], "prefixes": ["xxl_oppo"], "fallback_channels": ["oppo"], "is_feed": True},
    "vivo信息流": {"channel": "xxl_vivo", "base_channel": "vivo", "label": "vivo信息流", "match_channels": ["xxl_vivo1", "xxl_vivo2", "xxl_vivo3", "xxl_vivo4"], "prefixes": ["xxl_vivo"], "fallback_channels": ["vivo"], "is_feed": True},
}


def _parse_code_channel_query(q: str) -> Optional[Dict[str, Any]]:
    """识别 '96046-vivo'、'510000-xxl_huawei_tb1'、'700000-hongmeng' 等 code+渠道 复合搜索。"""
    s = (q or "").strip()
    if not s:
        return None
    m = re.match(r"^\s*(\d{3,10})\s*[-_—\s]+\s*([a-zA-Z0-9_\u4e00-\u9fa5-]+)\s*$", s)
    if not m:
        return None
    app_code = m.group(1).strip()
    raw_suffix = m.group(2).strip()
    low = raw_suffix.lower().replace("-", "_")

    spec = _COMPOUND_EXACT_CHANNELS.get(low)
    if spec is None:
        if low.startswith("xxl_huawei") or low.startswith("huawei_xxl"):
            spec = {"channel": "xxl_huawei", "base_channel": "huawei", "label": "华为信息流", "match_channels": ["xxl_huawei"], "prefixes": ["xxl_huawei"], "fallback_channels": ["huawei"], "is_feed": True}
        elif low.startswith("xxl_baidu") or low.startswith("baidu"):
            spec = {"channel": "xxl_baidu", "base_channel": "xxl_baidu", "label": "百度", "match_channels": ["xxl_baidu", "baidu"], "prefixes": ["xxl_baidu", "baidu"], "fallback_channels": [], "is_feed": True}
        elif low.startswith("xxl_oppo"):
            spec = {"channel": "xxl_oppo", "base_channel": "oppo", "label": "OPPO信息流", "match_channels": ["xxl_oppo"], "prefixes": ["xxl_oppo"], "fallback_channels": ["oppo"], "is_feed": True}
        elif low.startswith("xxl_vivo"):
            spec = {"channel": "xxl_vivo", "base_channel": "vivo", "label": "vivo信息流", "match_channels": ["xxl_vivo1", "xxl_vivo2", "xxl_vivo3", "xxl_vivo4"], "prefixes": ["xxl_vivo"], "fallback_channels": ["vivo"], "is_feed": True}
        elif low.startswith("xxl_jl") or low.startswith("xl_jl"):
            spec = {"channel": "xxl_jl", "base_channel": "xxl_jl", "label": "巨量信息流", "match_channels": ["xxl_jl"], "prefixes": ["xxl_jl", "xl_jl"], "fallback_channels": [], "is_feed": True}
        else:
            return None

    return {
        "raw": s,
        "app_code": app_code,
        "raw_suffix": raw_suffix,
        **spec,
    }


def _build_channel_match_expr(alias: str, match_channels: List[str], prefixes: List[str]) -> Tuple[str, List[Any]]:
    parts: List[str] = []
    params: List[Any] = []
    if match_channels:
        ph = ",".join("?" for _ in match_channels)
        parts.append(f"LOWER({alias}.channel) IN ({ph})")
        params.extend([c.lower() for c in match_channels])
    for pf in prefixes:
        parts.append(f"LOWER({alias}.channel) LIKE ?")
        params.append(f"{pf.lower()}%")
    if not parts:
        return "1=0", []
    return "(" + " OR ".join(parts) + ")", params


def _build_where(
    q: str,
    entity_id: Optional[int],
    sheet_name: str,
    sheet_type: str,
    channel: str,
    status_group: str,
    listing_status: str,
    promo_status: str,
    has_freeze: bool,
):
    clauses = []
    params: List[Any] = []
    parsed_query = _parse_code_channel_query(q)
    effective_sheet_type = sheet_type.strip()

    if parsed_query is not None:
        # 信息流后缀检索时，放宽默认的「仅应用商店」限制
        if parsed_query["is_feed"] and effective_sheet_type == "商店":
            effective_sheet_type = ""
        strict_a, strict_a_params = _build_channel_match_expr("a", parsed_query["match_channels"], parsed_query["prefixes"])
        fb_channels = parsed_query.get("fallback_channels") or []
        if fb_channels:
            strict_a2, strict_a2_params = _build_channel_match_expr("a2", parsed_query["match_channels"], parsed_query["prefixes"])
            fb_ph = ",".join("?" for _ in fb_channels)
            ch_sql = (
                f"({strict_a} OR (LOWER(a.channel) IN ({fb_ph}) "
                f"AND NOT EXISTS (SELECT 1 FROM app_listings a2 WHERE TRIM(a2.app_code) = TRIM(a.app_code) AND {strict_a2})))"
            )
            ch_params = strict_a_params + [c.lower() for c in fb_channels] + strict_a2_params
        else:
            ch_sql = strict_a
            ch_params = strict_a_params

        raw_like = f"%{q.strip()}%"
        clauses.append(f"((TRIM(a.app_code) = ? AND {ch_sql}) OR a.app_name LIKE ? OR a.package_name LIKE ?)")
        params.extend([parsed_query["app_code"]] + ch_params + [raw_like, raw_like])
    elif q.strip():
        like = f"%{q.strip()}%"
        clauses.append(
            "(a.app_name LIKE ? OR a.package_name LIKE ? OR a.app_code LIKE ? OR a.raw_company LIKE ? OR COALESCE(e.full_name,'') LIKE ? OR COALESCE(e.short_name,'') LIKE ? OR a.reject_reason LIKE ? OR a.rectify_reason LIKE ?)"
        )
        params.extend([like] * 8)

    if entity_id is not None:
        clauses.append("a.entity_id = ?")
        params.append(entity_id)
    if sheet_name.strip():
        clauses.append("a.sheet_name = ?")
        params.append(sheet_name.strip())
    if effective_sheet_type:
        clauses.append("a.sheet_type = ?")
        params.append(effective_sheet_type)
    if channel.strip():
        clauses.append("a.channel = ?")
        params.append(channel.strip())
    if status_group.strip():
        clauses.append("a.status_group = ?")
        params.append(status_group.strip())
    if listing_status.strip():
        clauses.append("a.listing_status = ?")
        params.append(listing_status.strip())
    if promo_status.strip():
        clauses.append("a.promo_status = ?")
        params.append(promo_status.strip())
    if has_freeze:
        clauses.append("a.freeze_until != ''")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params, parsed_query, effective_sheet_type


@router.get("")
def list_apps(
    q: str = Query(""),
    entity_id: Optional[str] = Query(None),
    sheet_name: str = Query(""),
    sheet_type: str = Query(""),
    channel: str = Query(""),
    status_group: str = Query(""),
    listing_status: str = Query(""),
    promo_status: str = Query(""),
    has_freeze: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    parsed_entity_id = _parse_optional_int(entity_id)
    where_sql, params, parsed_query, _eff_st = _build_where(
        q, parsed_entity_id, sheet_name, sheet_type, channel, status_group, listing_status, promo_status, has_freeze
    )
    join_sql = "FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id"

    agg = conn.execute(
        f"""
        SELECT COUNT(*) AS total,
               COUNT(DISTINCT CASE WHEN a.app_code != '' THEN a.app_code END) AS unique_app_codes,
               COUNT(DISTINCT CASE WHEN a.app_code != '' AND a.status_group = '已上架' THEN a.app_code END) AS online_app_codes
        {join_sql} {where_sql}
        """,
        params,
    ).fetchone()
    total = agg["total"]
    group_counts = {
        r["status_group"]: r["c"]
        for r in conn.execute(
            f"SELECT a.status_group, COUNT(*) AS c {join_sql} {where_sql} GROUP BY a.status_group", params
        ).fetchall()
    }

    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        SELECT a.*, COALESCE(e.short_name, a.raw_company) AS entity_short, COALESCE(e.full_name, a.raw_company) AS entity_full
        {join_sql}
        {where_sql}
        ORDER BY
          CASE WHEN TRIM(a.app_code) != '' THEN 0 ELSE 1 END ASC,
          CAST(a.app_code AS INTEGER) DESC,
          TRIM(a.app_code) DESC,
          a.updated_at DESC,
          a.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [page_size, offset],
    ).fetchall()
    items = []
    promo_ctx = _load_promo_context(conn) if rows else None
    for r in rows:
        d = dict(r)
        d["channel_label"] = PLATFORM_LABELS.get(d["channel"], d["channel"])
        d["cross_verify"] = None
        d.update(_resolve_status_display(d))
        if promo_ctx is not None:
            d.update(_compute_promo_status(d, promo_ctx))
        items.append(d)

    return {
        "total": total,
        "unique_app_codes": agg["unique_app_codes"] or 0,
        "online_app_codes": agg["online_app_codes"] or 0,
        "page": page,
        "page_size": page_size,
        "group_counts": group_counts,
        "parsed_query": parsed_query,
        "items": items,
    }


@router.get("/grouped")
def list_apps_grouped(
    q: str = Query(""),
    entity_id: Optional[str] = Query(None),
    sheet_name: str = Query(""),
    sheet_type: str = Query(""),
    channel: str = Query(""),
    status_group: str = Query(""),
    listing_status: str = Query(""),
    promo_status: str = Query(""),
    has_freeze: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """按 App 聚合全渠道状态（一个 App 的小米/OPPO/vivo/荣耀/华为及信息流状态同行展示）。"""
    parsed_entity_id = _parse_optional_int(entity_id)
    where_sql, params, parsed_query, effective_sheet_type = _build_where(
        q, parsed_entity_id, sheet_name, sheet_type, channel, status_group, listing_status, promo_status, has_freeze
    )
    join_sql = "FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id"

    agg = conn.execute(
        f"""
        SELECT COUNT(*) AS total_listings,
               COUNT(DISTINCT ({GROUP_KEY_EXPR})) AS total_apps,
               COUNT(DISTINCT CASE WHEN a.app_code != '' THEN a.app_code END) AS unique_app_codes,
               COUNT(DISTINCT CASE WHEN a.app_code != '' AND a.status_group = '已上架' THEN a.app_code END) AS online_app_codes,
               COUNT(DISTINCT CASE WHEN a.status_group = '已上架' THEN ({GROUP_KEY_EXPR}) END) AS online_apps
        {join_sql}
        {where_sql}
        """,
        params,
    ).fetchone()

    group_counts = {
        r["status_group"]: r["c"]
        for r in conn.execute(
            f"SELECT a.status_group, COUNT(*) AS c {join_sql} {where_sql} GROUP BY a.status_group", params
        ).fetchall()
    }

    offset = (page - 1) * page_size
    key_rows = conn.execute(
        f"""
        SELECT ({GROUP_KEY_EXPR}) AS gk
        {join_sql}
        {where_sql}
        GROUP BY gk
        ORDER BY
          MAX(CASE WHEN TRIM(a.app_code) != '' THEN 1 ELSE 0 END) DESC,
          MAX(CASE WHEN TRIM(a.app_code) != '' THEN CAST(a.app_code AS INTEGER) ELSE -1 END) DESC,
          MAX(TRIM(a.app_code)) DESC,
          MAX(a.updated_at) DESC,
          MIN(a.id) ASC
        LIMIT ? OFFSET ?
        """,
        params + [page_size, offset],
    ).fetchall()
    page_keys = [r["gk"] for r in key_rows]

    items: List[Dict[str, Any]] = []
    if page_keys:
        placeholders = ",".join("?" for _ in page_keys)
        detail_where = f"WHERE ({GROUP_KEY_EXPR}) IN ({placeholders})"
        detail_params: List[Any] = list(page_keys)
        if effective_sheet_type:
            detail_where += " AND a.sheet_type = ?"
            detail_params.append(effective_sheet_type)
        detail_rows = conn.execute(
            f"""
            SELECT a.*, ({GROUP_KEY_EXPR}) AS gk,
                   COALESCE(e.short_name, a.raw_company) AS entity_short,
                   COALESCE(e.full_name, a.raw_company) AS entity_full
            {join_sql}
            {detail_where}
            ORDER BY
              CASE WHEN TRIM(a.app_code) != '' THEN 0 ELSE 1 END ASC,
              CAST(a.app_code AS INTEGER) DESC,
              a.id ASC
            """,
            detail_params,
        ).fetchall()

        grouped_map: Dict[str, List[Dict[str, Any]]] = {k: [] for k in page_keys}
        for r in detail_rows:
            grouped_map[r["gk"]].append(dict(r))
        promo_ctx = _load_promo_context(conn)
        vivo_mrep_map = _load_vivo_mobile_report_map(conn)
        need_vivo_pkgs: set = set()
        need_vivo_names: set = set()
        for r in detail_rows:
            if r["channel"] != "vivo":
                continue
            if (r["rectify_reason"] or "").strip():
                continue
            raw_r = (r["reject_reason"] or "").strip()
            is_placeholder = (
                "reviewReport" in raw_r
                or "详情请到审核报告" in raw_r
                or ("录屏" in raw_r and "不通过" not in raw_r)
                or (not raw_r and ("驳回" in (r["listing_status"] or "") or "不通过" in (r["listing_status"] or "")))
            )
            if not is_placeholder:
                continue
            mrep_chk = _lookup_vivo_mobile_report(vivo_mrep_map, r["package_name"] or "", r["app_name"] or "")
            if mrep_chk and mrep_chk.get("reject_summary"):
                continue
            if r["package_name"]:
                need_vivo_pkgs.add(r["package_name"].strip().lower())
            if r["app_name"]:
                an_l = r["app_name"].strip().lower()
                need_vivo_names.add(an_l)
                base_l = an_l.split("-")[0].strip()
                if base_l:
                    need_vivo_names.add(base_l)
        vivo_email_map = (
            _load_vivo_email_fallback_map(conn, target_pkgs=need_vivo_pkgs, target_names=need_vivo_names)
            if (need_vivo_pkgs or need_vivo_names)
            else {}
        )

        for gk in page_keys:
            recs = grouped_map.get(gk) or []
            if not recs:
                continue
            app_code = next((r["app_code"] for r in recs if r["app_code"]), "")
            app_name = next((r["app_name"] for r in recs if r["app_name"]), "")
            alt_names = []
            for r in recs:
                if r["app_name"] and r["app_name"] != app_name and r["app_name"] not in alt_names:
                    alt_names.append(r["app_name"])
            package_name = next((r["package_name"] for r in recs if r["package_name"]), "")
            entities = []
            for r in recs:
                ent_lbl = r["entity_short"] or r["raw_company"]
                if ent_lbl and ent_lbl not in entities:
                    entities.append(ent_lbl)
            primary_entity_id = next((r["entity_id"] for r in recs if r["entity_id"]), None)

            channels: Dict[str, Any] = {p: None for p in MAIN_PLATFORMS}
            other_channels: List[Dict[str, Any]] = []
            online_count = 0
            freeze_dates: List[str] = []

            for r in recs:
                d_rec = dict(r)
                disp = _resolve_status_display(d_rec)
                if disp["display_status_group"] == "已上架":
                    online_count += 1
                if r["freeze_until"]:
                    freeze_dates.append(r["freeze_until"])
                reason = (r["rectify_reason"] or r["reject_reason"] or "").strip()
                mobile_report_url = ""
                pc_report_url = ""
                evidence_urls: List[Dict[str, str]] = []
                if r["channel"] == "vivo":
                    pc_report_url = _opp_extract_vivo_report_url(r["reject_reason"] or "")
                    mrep = _lookup_vivo_mobile_report(vivo_mrep_map, r["package_name"] or package_name, r["app_name"] or app_name)
                    if mrep:
                        mobile_report_url = mrep.get("mobile_url") or ""
                        evidence_urls = mrep.get("evidence_urls") or []
                    is_vivo_placeholder = not (r["rectify_reason"] or "").strip() and (
                        not reason
                        or "reviewReport" in reason
                        or "详情请到审核报告" in reason
                        or ("录屏" in reason and "不通过" not in reason)
                    )
                    if is_vivo_placeholder:
                        if mrep and mrep.get("reject_summary"):
                            reason = mrep["reject_summary"]
                        else:
                            em_fb = _lookup_vivo_email_fallback(
                                vivo_email_map, r["package_name"] or package_name, r["app_name"] or app_name, app_name
                            )
                            if em_fb and em_fb.get("reason"):
                                reason = em_fb["reason"]
                            elif mobile_report_url:
                                reason = f"免登录移动端审核报告：{mobile_report_url}"
                promo_info = _compute_promo_status(d_rec, promo_ctx)
                ent_short = (r["entity_short"] or r["raw_company"] or "").strip()
                ent_full = (r["entity_full"] or ent_short or r["raw_company"] or "").strip()
                cell = {
                    "id": r["id"],
                    "channel": r["channel"],
                    "channel_label": PLATFORM_LABELS.get(r["channel"], r["channel"]),
                    "app_name": r["app_name"] or "",
                    "listing_status": r["listing_status"],
                    "status_group": r["status_group"],
                    "online_version_name": r["online_version_name"],
                    "update_version_name": r["update_version_name"],
                    **disp,
                    "promo_status": promo_info["promo_status"],
                    "promo_level": promo_info["promo_level"],
                    "promo_reason_tip": promo_info["promo_reason_tip"],
                    "freeze_until": r["freeze_until"],
                    "reason": reason,
                    "mobile_report_url": mobile_report_url,
                    "pc_report_url": pc_report_url,
                    "evidence_urls": evidence_urls,
                    "entity_id": r["entity_id"],
                    "entity_short": ent_short,
                    "entity_full": ent_full,
                    "cross_verify": None,
                }
                if r["channel"] in channels and channels[r["channel"]] is None:
                    channels[r["channel"]] = cell
                else:
                    other_channels.append(cell)

            channel_names: List[Dict[str, str]] = []
            seen_ch_name = set()
            for p in MAIN_PLATFORMS:
                c = channels.get(p)
                if c and c.get("app_name"):
                    pair = (p, c["app_name"])
                    if pair not in seen_ch_name:
                        seen_ch_name.add(pair)
                        channel_names.append({
                            "channel": p,
                            "channel_label": c["channel_label"],
                            "app_name": c["app_name"],
                        })
            for oc in other_channels:
                if oc.get("app_name"):
                    pair = (oc["channel"], oc["app_name"])
                    if pair not in seen_ch_name:
                        seen_ch_name.add(pair)
                        channel_names.append({
                            "channel": oc["channel"],
                            "channel_label": oc["channel_label"],
                            "app_name": oc["app_name"],
                        })

            primary_norm = (app_name or "").strip()
            diff_map: Dict[str, Dict[str, Any]] = {}
            for cn in channel_names:
                nm = (cn.get("app_name") or "").strip()
                if not nm or nm == primary_norm:
                    continue
                bucket = diff_map.get(nm)
                if not bucket:
                    bucket = {"app_name": nm, "channels": [], "channel_labels": []}
                    diff_map[nm] = bucket
                if cn["channel"] not in bucket["channels"]:
                    bucket["channels"].append(cn["channel"])
                if cn["channel_label"] not in bucket["channel_labels"]:
                    bucket["channel_labels"].append(cn["channel_label"])
            diff_channel_names = [
                {
                    "app_name": b["app_name"],
                    "channels": b["channels"],
                    "channel_labels": b["channel_labels"],
                    "channel_text": "/".join(b["channel_labels"]),
                }
                for b in diff_map.values()
            ]

            items.append({
                "group_key": gk,
                "primary_id": recs[0]["id"],
                "app_code": app_code,
                "app_name": app_name,
                "alt_names": alt_names,
                "channel_names": channel_names,
                "diff_channel_names": diff_channel_names,
                "package_name": package_name,
                "sheet_name": _pick_display_sheet_name(recs),
                "sheet_type": recs[0]["sheet_type"],
                "entities": entities,
                "primary_entity_id": primary_entity_id,
                "channels": channels,
                "other_channels": other_channels,
                "online_count": online_count,
                "total_channels": len(recs),
                "latest_freeze_until": max(freeze_dates) if freeze_dates else "",
            })

    return {
        "total": agg["total_apps"] or 0,
        "total_apps": agg["total_apps"] or 0,
        "total_listings": agg["total_listings"] or 0,
        "unique_app_codes": agg["unique_app_codes"] or 0,
        "online_app_codes": agg["online_app_codes"] or 0,
        "online_apps": agg["online_apps"] or 0,
        "page": page,
        "page_size": page_size,
        "group_counts": group_counts,
        "parsed_query": parsed_query,
        "items": items,
    }


@router.post("/save-group-channels")
def save_group_channels(payload: SaveGroupChannelsReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    """单事务保存同一 App 在多个渠道的上架状态及审核/下架信息，并可自动补录新渠道。"""
    admin = user["username"]
    now = utcnow_iso()
    updated = 0
    created = 0
    deleted = 0

    raw_comp = ""
    if payload.entity_id:
        ent = conn.execute("SELECT short_name, full_name FROM entities WHERE id = ?", (payload.entity_id,)).fetchone()
        if ent:
            raw_comp = ent["short_name"] or ent["full_name"]

    for item in payload.channels:
        ch, _ = normalize_channel(item.channel)
        if not ch:
            continue
        st = item.listing_status.strip()
        sg = normalize_listing_status_group(st)

        if item.id:
            old = conn.execute("SELECT * FROM app_listings WHERE id = ?", (item.id,)).fetchone()
            if not old:
                continue
            if item.delete:
                conn.execute("DELETE FROM app_listings WHERE id = ?", (item.id,))
                write_audit_log(
                    conn, admin, "app_listing", item.id,
                    f"[{old['sheet_name']}] {old['app_name']} ({old['channel']})",
                    "delete", dict(old), {}, summary=f"多渠道编辑器中删除渠道 {old['channel']}",
                )
                deleted += 1
                continue

            new_code = payload.app_code.strip() if payload.app_code is not None else old["app_code"]
            new_pkg = payload.package_name.strip() if payload.package_name is not None else old["package_name"]
            new_name = (
                payload.app_name.strip()
                if (payload.sync_app_name and payload.app_name is not None and payload.app_name.strip())
                else old["app_name"]
            )
            new_eid = payload.entity_id if payload.entity_id is not None else old["entity_id"]
            new_raw_comp = raw_comp if raw_comp else old["raw_company"]

            changed = (
                old["listing_status"] != st
                or old["promo_status"] != item.promo_status.strip()
                or old["online_version_name"] != item.online_version_name.strip()
                or old["freeze_until"] != item.freeze_until.strip()
                or old["reject_reason"] != item.reject_reason
                or old["rectify_reason"] != item.rectify_reason
                or old["app_code"] != new_code
                or old["package_name"] != new_pkg
                or old["app_name"] != new_name
                or old["entity_id"] != new_eid
            )
            if not changed:
                continue

            new_extra_json = _extra_with_manual_verify(old["extra_json"], st)
            conn.execute(
                """
                UPDATE app_listings
                SET app_code = ?, app_name = ?, package_name = ?, entity_id = ?, raw_company = ?,
                    listing_status = ?, status_group = ?, promo_status = ?, online_version_name = ?,
                    freeze_until = ?, reject_reason = ?, rectify_reason = ?,
                    extra_json = COALESCE(?, extra_json), updated_at = ?
                WHERE id = ?
                """,
                (
                    new_code, new_name, new_pkg, new_eid, new_raw_comp,
                    st, sg, item.promo_status.strip(), item.online_version_name.strip(),
                    item.freeze_until.strip(), item.reject_reason, item.rectify_reason,
                    new_extra_json, now, item.id,
                ),
            )
            write_audit_log(
                conn, admin, "app_listing", item.id,
                f"[{old['sheet_name']}] {new_name} ({ch})",
                "group_update",
                {
                    "listing_status": old["listing_status"],
                    "reject_reason": old["reject_reason"],
                    "rectify_reason": old["rectify_reason"],
                },
                {
                    "listing_status": st,
                    "reject_reason": item.reject_reason,
                    "rectify_reason": item.rectify_reason,
                },
                summary=f"多渠道批量编辑 {new_name}({ch})：{old['listing_status'] or '(空)'} -> {st or '(空)'}",
            )
            updated += 1
        else:
            # 新增渠道：仅当填写了状态、版本或审核/下架信息时建档
            has_content = any((
                st, item.promo_status.strip(), item.online_version_name.strip(),
                item.freeze_until.strip(), item.reject_reason.strip(), item.rectify_reason.strip(),
            ))
            if not has_content or item.delete:
                continue
            new_name = (payload.app_name or "").strip() or (payload.package_name or "").strip() or "未命名App"
            row_key = f"group_add|{uuid.uuid4().hex[:16]}"
            new_extra_raw = _extra_with_manual_verify("{}", st) or "{}"
            cur = conn.execute(
                """
                INSERT INTO app_listings (
                    sheet_name, sheet_type, app_code, app_name, raw_company, entity_id,
                    package_name, channel, online_version_name, promo_status, listing_status,
                    status_group, reject_reason, rectify_reason, freeze_until, extra_json,
                    source_row_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.sheet_name.strip() or "手动新增",
                    payload.sheet_type.strip() or "商店",
                    (payload.app_code or "").strip(),
                    new_name,
                    raw_comp,
                    payload.entity_id,
                    (payload.package_name or "").strip(),
                    ch,
                    item.online_version_name.strip(),
                    item.promo_status.strip(),
                    st,
                    sg,
                    item.reject_reason,
                    item.rectify_reason,
                    item.freeze_until.strip(),
                    new_extra_raw,
                    row_key,
                    now,
                    now,
                ),
            )
            new_id = cur.lastrowid
            write_audit_log(
                conn, admin, "app_listing", new_id,
                f"[{payload.sheet_name}] {new_name} ({ch})",
                "group_create", {}, {"listing_status": st, "channel": ch},
                summary=f"多渠道编辑器新增 {new_name}({ch}) [{st}]",
            )
            created += 1

    conn.commit()
    return {"ok": True, "updated": updated, "created": created, "deleted": deleted}


def _format_app_channel_cell(cell: Optional[Dict[str, Any]]) -> str:
    """将聚合后的单渠道卡片格式化为可读单元格文本（含在架与审核中新版及归属主体）。"""
    if not cell:
        return ""
    st = str(cell.get("display_status") or cell.get("listing_status") or "").strip()
    ver = str(cell.get("display_version") or cell.get("online_version_name") or "").strip().lstrip("vV")
    pend_st = str(cell.get("pending_status") or "").strip()
    pend_ver = str(cell.get("pending_version") or "").strip().lstrip("vV")
    ent = str(cell.get("entity_short") or cell.get("entity_full") or "").strip()

    parts: List[str] = []
    if st or ver:
        parts.append(f"{st} v{ver}".strip() if ver else st)
    if pend_st:
        p_txt = f"{pend_st} v{pend_ver}".strip() if pend_ver else pend_st
        parts.append(f"+ {p_txt}")
    text = " ".join(parts)
    if ent:
        text = f"{text} [{ent}]".strip()
    return text


@router.get("/export")
def export_apps_table(
    mode: str = Query("grouped"),
    format: str = Query("xlsx"),
    q: str = Query(""),
    entity_id: Optional[str] = Query(None),
    sheet_name: str = Query(""),
    sheet_type: str = Query(""),
    channel: str = Query(""),
    status_group: str = Query(""),
    listing_status: str = Query(""),
    promo_status: str = Query(""),
    has_freeze: bool = Query(False),
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """按当前视图模式（全渠道同行 grouped / 渠道明细 flat）与筛选条件导出 CSV 或 Excel 表格。"""
    m = (mode or "grouped").strip().lower()
    if m not in ("grouped", "flat"):
        m = "grouped"
    fmt = (format or "xlsx").strip().lower()
    if fmt not in ("xlsx", "csv"):
        fmt = "xlsx"

    stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M")
    if m == "grouped":
        data = list_apps_grouped(
            q=q,
            entity_id=entity_id,
            sheet_name=sheet_name,
            sheet_type=sheet_type,
            channel=channel,
            status_group=status_group,
            listing_status=listing_status,
            promo_status=promo_status,
            has_freeze=has_freeze,
            page=1,
            page_size=5000,
            _viewer=_viewer,
            conn=conn,
        )
        headers = [
            "AppCode", "App名称", "渠道差异名称", "包名", "品类", "归属主体",
            "在架渠道数", "vivo", "OPPO", "荣耀", "华为", "鸿蒙", "小米", "其他/信息流", "最近冻结截止",
        ]
        ch_cols = ("vivo", "oppo", "rongyao", "huawei", "harmony", "xiaomi")
        rows: List[List[Any]] = []
        for it in data.get("items") or []:
            diff_names = "；".join(
                f"{d.get('app_name', '')}({d.get('channel_text', '')})"
                for d in (it.get("diff_channel_names") or [])
                if d.get("app_name")
            )
            ch_map = it.get("channels") or {}
            other_txt = "；".join(
                f"{oc.get('channel_label') or oc.get('channel') or ''}: {_format_app_channel_cell(oc)}"
                for oc in (it.get("other_channels") or [])
            )
            rows.append([
                it.get("app_code") or "",
                it.get("app_name") or "",
                diff_names,
                it.get("package_name") or "",
                it.get("sheet_name") or "",
                " / ".join(it.get("entities") or []),
                int(it.get("online_count") or 0),
                *[_format_app_channel_cell(ch_map.get(p)) for p in ch_cols],
                other_txt,
                it.get("latest_freeze_until") or "",
            ])
        int_cols = (7,)
        sheet_title = "APP状态全渠道总表"
        cn_base = f"APP上架状态总表_全渠道_{stamp}"
        ascii_base = f"app_status_grouped_{stamp}"
    else:
        data = list_apps(
            q=q,
            entity_id=entity_id,
            sheet_name=sheet_name,
            sheet_type=sheet_type,
            channel=channel,
            status_group=status_group,
            listing_status=listing_status,
            promo_status=promo_status,
            has_freeze=has_freeze,
            page=1,
            page_size=10000,
            _viewer=_viewer,
            conn=conn,
        )
        headers = [
            "AppCode", "App名称", "包名", "品类", "归属主体", "渠道",
            "上架状态", "状态分类", "在架版本", "更新/审核版本", "推广状态",
            "冻结截止", "驳回原因", "整改原因", "提交时间",
        ]
        rows = [
            [
                it.get("app_code") or "",
                it.get("app_name") or "",
                it.get("package_name") or "",
                it.get("sheet_name") or "",
                it.get("entity_short") or it.get("raw_company") or "",
                it.get("channel_label") or it.get("channel") or "",
                it.get("display_status") or it.get("listing_status") or "",
                it.get("display_status_group") or it.get("status_group") or "",
                it.get("online_version_name") or "",
                it.get("pending_version") or it.get("update_version_name") or "",
                it.get("promo_status") or "",
                it.get("freeze_until") or "",
                it.get("reject_reason") or "",
                it.get("rectify_reason") or "",
                it.get("submit_time") or "",
            ]
            for it in (data.get("items") or [])
        ]
        int_cols = ()
        sheet_title = "APP渠道明细"
        cn_base = f"APP上架状态明细_{stamp}"
        ascii_base = f"app_status_flat_{stamp}"

    if fmt == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(headers)
        for r in rows:
            writer.writerow(r)
        cn_fname = quote(f"{cn_base}.csv")
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{ascii_base}.csv"; filename*=UTF-8\'\'{cn_fname}'},
        )

    wb = openpyxl.Workbook()
    write_styled_sheet(wb, sheet_title, headers, rows, int_cols=int_cols, use_active=True)
    xbuf = io.BytesIO()
    wb.save(xbuf)
    cn_fname = quote(f"{cn_base}.xlsx")
    return Response(
        content=xbuf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{ascii_base}.xlsx"; filename*=UTF-8\'\'{cn_fname}'},
    )


_OPPORTUNITY_OPEN_SHEETS = {"华为(含鸿蒙)开放平台", "未归类", "vivo开放平台", "鸿蒙开放平台", "荣耀开放平台"}
_OPPORTUNITY_OTHER_FOR_RY = (("vivo", "vivo"), ("oppo", "OPPO"), ("huawei", "华为"), ("xiaomi", "小米"))
_OPPORTUNITY_OTHER_FOR_VIVO = (("oppo", "OPPO"), ("rongyao", "荣耀"), ("huawei", "华为"), ("xiaomi", "小米"))

# 按渠道严格隔离的 Top 8 策略与限制定义（vivo 与 荣耀完全独立统计，绝不混算）
_OPPORTUNITY_CHANNEL_SPECS: Dict[str, Dict[str, Any]] = {
    "vivo": {
        "platform": "vivo",
        "label": "vivo",
        "channel_rule": "vivo 仅 4 个 Top 8 品类可做（手机监控、k歌、相机、扫码）；短剧有主体要求仅剩老包，车载音乐需版权授权，WiFi 要求友商在架，出行涉及民生不可跑，播放器难过审。已自动剔除 vivo 永久冻结主体。",
        "playable_sheets": {"手机监控", "k歌", "相机", "扫码"},
        "extra_sheet_notes": {
            "音乐播放器": "#4 车载音乐·需音乐授权",
        },
        "top8": [
            {
                "rank": 1,
                "key": "drama",
                "top8_name": "免费短剧",
                "display_name": "免费短剧",
                "sheet_label": "短剧 / 网赚短剧",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "主体要求严格，目前仅剩老包，暂不可新上",
                "short_note": "#1 短剧·仅老包",
                "sheet_names": ("短剧", "网赚短剧"),
            },
            {
                "rank": 2,
                "key": "wifi",
                "top8_name": "WiFi万能钥匙",
                "display_name": "WiFi万能钥匙",
                "sheet_label": "WIFI商店",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "要求友商在架，当前全库无在架包",
                "short_note": "#2 WiFi·无在架",
                "sheet_names": ("WIFI商店",),
            },
            {
                "rank": 3,
                "key": "monitor",
                "top8_name": "远程监控看家",
                "display_name": "手机监控（远程监控看家）",
                "sheet_label": "手机监控",
                "is_playable": True,
                "status_tag": "可做·主推",
                "status_tone": "green",
                "restriction": "vivo 可跑量，无额外版权或民生限制",
                "short_note": "#3 监控·vivo可做",
                "sheet_names": ("手机监控",),
            },
            {
                "rank": 4,
                "key": "ktv",
                "top8_name": "车载音乐 / 老歌与K歌",
                "display_name": "k歌（不含车载音乐）",
                "sheet_label": "k歌",
                "is_playable": True,
                "status_tag": "部分可做(仅k歌)",
                "status_tone": "green",
                "restriction": "车载音乐需音乐版权授权不可做；仅 k歌 可跑（已剔除音乐播放器）",
                "short_note": "#4 k歌·vivo可做",
                "sheet_names": ("k歌",),
            },
            {
                "rank": 5,
                "key": "camera",
                "top8_name": "水印打卡相机",
                "display_name": "相机（水印打卡相机）",
                "sheet_label": "相机",
                "is_playable": True,
                "status_tag": "可做·主推",
                "status_tone": "green",
                "restriction": "vivo 可跑量（已剔除实况 live 图相机 90000）",
                "short_note": "#5 相机·vivo可做",
                "sheet_names": ("相机",),
            },
            {
                "rank": 6,
                "key": "travel",
                "top8_name": "铁路 / 机票与公交出行",
                "display_name": "铁路 / 机票与公交出行",
                "sheet_label": "公交 / 车票 / 机票",
                "is_playable": False,
                "status_tag": "不可做",
                "status_tone": "red",
                "restriction": "涉及民生领域，vivo 跑不了",
                "short_note": "#6 出行·涉及民生",
                "sheet_names": ("公交查询", "车票查询", "机票"),
            },
            {
                "rank": 7,
                "key": "qrcode",
                "top8_name": "二维码扫码识别",
                "display_name": "扫码（二维码扫码识别）",
                "sheet_label": "扫码",
                "is_playable": True,
                "status_tag": "可做·主推",
                "status_tone": "green",
                "restriction": "vivo 可跑量，无额外限制",
                "short_note": "#7 扫码·vivo可做",
                "sheet_names": ("扫码",),
            },
            {
                "rank": 8,
                "key": "player",
                "top8_name": "视频 / 私密播放器",
                "display_name": "视频 / 私密播放器",
                "sheet_label": "播放器",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "vivo 审核上架难度大，暂不建议主推",
                "short_note": "#8 播放器·难过审",
                "sheet_names": ("播放器",),
            },
        ],
    },
    "rongyao": {
        "platform": "rongyao",
        "label": "荣耀",
        "channel_rule": "荣耀全品类上架均需报备，硬性要求友商在架 2–3 家；仅 4 个 Top 8 品类可做（扫码、手机监控为主推；k歌、聊天备份为备选）。短剧需广西主体，车票 / AI / 批发进货无友商在架。",
        "playable_sheets": {"扫码", "手机监控", "k歌", "聊天备份"},
        "extra_sheet_notes": {
            "短信备份": "#4 短信备份·荣耀仅看聊天备份",
            "音乐播放器": "#2 音乐播放器·荣耀仅看k歌",
        },
        "top8": [
            {
                "rank": 1,
                "key": "drama",
                "top8_name": "免费短剧",
                "display_name": "免费短剧",
                "sheet_label": "短剧 / 网赚短剧",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "需要广西主体，且需报备并满足友商 2–3 家在架",
                "short_note": "#1 短剧·需广西主体",
                "sheet_names": ("短剧", "网赚短剧"),
            },
            {
                "rank": 2,
                "key": "ktv",
                "top8_name": "车载音乐 / 老歌与K歌",
                "display_name": "k歌",
                "sheet_label": "k歌",
                "is_playable": True,
                "status_tag": "可做·备选",
                "status_tone": "blue",
                "restriction": "k歌可上但此前测试效果偏弱；上架需报备且友商在架 2–3 家",
                "short_note": "#2 k歌·荣耀备选",
                "sheet_names": ("k歌",),
            },
            {
                "rank": 3,
                "key": "travel",
                "top8_name": "铁路 / 机票与公交出行",
                "display_name": "铁路 / 机票与公交出行",
                "sheet_label": "公交 / 车票 / 机票",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "友商不在架，无法满足荣耀报备门槛",
                "short_note": "#3 出行·无友商在架",
                "sheet_names": ("公交查询", "车票查询", "机票"),
            },
            {
                "rank": 4,
                "key": "chat_backup",
                "top8_name": "短信 / 聊天 / 通讯录恢复备份",
                "display_name": "聊天备份",
                "sheet_label": "聊天备份",
                "is_playable": True,
                "status_tag": "可做·备选",
                "status_tone": "blue",
                "restriction": "聊天备份可上但暂未测出，老包在架多已下架；需报备且友商在架 2–3 家",
                "short_note": "#4 聊天备份·荣耀备选",
                "sheet_names": ("聊天备份",),
            },
            {
                "rank": 5,
                "key": "qrcode",
                "top8_name": "二维码扫码识别",
                "display_name": "扫码（二维码扫码识别）",
                "sheet_label": "扫码",
                "is_playable": True,
                "status_tag": "可做·主推",
                "status_tone": "green",
                "restriction": "扫码可跑量；上架需报备且友商在架 2–3 家",
                "short_note": "#5 扫码·荣耀可做",
                "sheet_names": ("扫码",),
            },
            {
                "rank": 6,
                "key": "monitor",
                "top8_name": "远程监控看家",
                "display_name": "手机监控（远程监控看家）",
                "sheet_label": "手机监控",
                "is_playable": True,
                "status_tag": "可做·主推",
                "status_tone": "green",
                "restriction": "监控可跑量；上架需报备且友商在架 2–3 家",
                "short_note": "#6 监控·荣耀可做",
                "sheet_names": ("手机监控",),
            },
            {
                "rank": 7,
                "key": "ai",
                "top8_name": "AI助手与语音智能体",
                "display_name": "AI助手与语音智能体",
                "sheet_label": "AI",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "没有友商在架，暂不满足荣耀报备门槛",
                "short_note": "#7 AI·无友商在架",
                "sheet_names": ("AI",),
            },
            {
                "rank": 8,
                "key": "shopping",
                "top8_name": "特价购物与批发进货",
                "display_name": "特价购物与批发进货",
                "sheet_label": "优惠券 / 电商 / 义乌批发",
                "is_playable": False,
                "status_tag": "受限暂缓",
                "status_tone": "amber",
                "restriction": "没有友商在架，暂不满足荣耀报备门槛",
                "short_note": "#8 购物批发·无友商在架",
                "sheet_names": ("优惠券", "电商", "义乌批发"),
            },
        ],
    },
}


def _opp_is_online(cell: Optional[Dict[str, Any]]) -> bool:
    if not cell:
        return False
    return str(cell.get("display_status_group") or cell.get("status_group") or "").strip() == "已上架"


def _opp_match_cat(cat_key: str, it: Dict[str, Any]) -> bool:
    s = str(it.get("sheet_name") or "").strip()
    nm = str(it.get("app_name") or "").strip()
    pkg = str(it.get("package_name") or "").strip().lower()
    if cat_key == "drama":
        return s in ("短剧", "网赚短剧") or (s in _OPPORTUNITY_OPEN_SHEETS and "短剧" in nm)
    if cat_key == "wifi":
        return s == "WIFI商店"
    if cat_key == "monitor":
        return s == "手机监控" or (s in _OPPORTUNITY_OPEN_SHEETS and ("监控" in nm or "看家" in nm))
    if cat_key == "ktv":
        return s == "k歌"
    if cat_key == "camera":
        return s == "相机" and str(it.get("app_code") or "").strip() != "90000" and "实况live" not in nm.lower()
    if cat_key == "travel":
        return s in ("公交查询", "车票查询", "机票") or (
            s in _OPPORTUNITY_OPEN_SHEETS
            and ("train" in pkg or "bus" in pkg or "火车" in nm or "公交" in nm or "机票" in nm)
        )
    if cat_key == "qrcode":
        return s == "扫码" or (s in _OPPORTUNITY_OPEN_SHEETS and ("二维码" in nm or "扫码" in nm))
    if cat_key == "player":
        return s == "播放器" or (s in _OPPORTUNITY_OPEN_SHEETS and "播放器" in nm)
    if cat_key == "chat_backup":
        return s == "聊天备份" or (s in _OPPORTUNITY_OPEN_SHEETS and "聊天" in nm and "短信" not in nm)
    if cat_key == "ai":
        return s == "AI" or (s in (_OPPORTUNITY_OPEN_SHEETS | {"翻译"}) and "ai" in nm.lower())
    if cat_key == "shopping":
        return s in ("优惠券", "电商", "义乌批发")
    return False


def _opp_clean_text(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\r", "").replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def _opp_strip_urls(s: str) -> str:
    return re.sub(r"https?://\S+", "", s or "").strip()


def _opp_extract_vivo_report_url(s: str) -> str:
    m = re.search(r"(https?://dev\.vivo\.com\.cn/reviewReport[^\s\"'<>]+)", s or "")
    return m.group(1) if m else ""


def _opp_extract_email_reason(plat: str, subj: str, body: str) -> Tuple[str, str]:
    b = _opp_clean_text(body)
    s = _opp_clean_text(subj)
    if plat == "vivo":
        if "已发布" in s or "有奖调研" in s or "年度调研" in s:
            return "", ""
        m = re.search(r"下架原因[：:]\s*(.+?)(?:\n如有疑问|\n-{4,}|\n【平台重要通知】|\n【重要通知】|\n96\b|$)", b, re.S)
        if m:
            return "下架通知", m.group(1).strip()
        m = re.search(r"冻结原因[：:]\s*(.+?)(?:\n具体请参考|\n如有疑问|\n96\b|$)", b, re.S)
        if m:
            txt = re.sub(r"\n冻结时间至[：:]\s*", " | 冻结至: ", m.group(1).strip())
            return "应用冻结", txt
        m = re.search(r"目前存在[“\"](.+?)[”\"](?:，请于\s*([^，。\n]+))?", b, re.S)
        if m:
            dl = f"（截止 {m.group(2).strip()}）" if m.group(2) else ""
            return "详情整改通知", m.group(1).strip() + dl
        m = re.search(r"问题详情[：:]\s*(.+?)(?:\n隐私检测报告|\n请于|\n如有疑问|$)", b, re.S)
        if m:
            dl_m = re.search(r"请于\s*(\d{4}年\d{2}月\d{2}日[^，。\n]*)", b)
            dl = f"（{dl_m.group(1)}）" if dl_m else ""
            return "隐私巡检整改", m.group(1).strip() + dl
        if "咨询进度回访" in s:
            m = re.search(r"(?:经确认[，,]?|现重新补充以下内容[，,]?请留意[：:]?)\s*(.+?)(?:\n感谢您对平台的支持|\n此致|$)", b, re.S)
            if m:
                return "客服回访说明", m.group(1).strip()[:260]
        if "用户投诉通知" in s:
            m = re.search(r"(用户反馈.+?)(?:\n1）|\n您好，烦请|$)", b, re.S)
            return "用户投诉通知", (m.group(1).strip()[:220] if m else s)
        if "审核未通过" in s or "审核不通过" in s:
            m = re.search(r"(?:未通过原因|驳回原因|审核意见)[：:]?\s*(.+?)(?:\n请修改|\n详情查看|\n如有疑问|\n经检测|\n96\b|$)", b, re.S)
            if m:
                txt = re.sub(
                    r"^(?:字段\s*)?(?:驳回原因\s*)?(?:平台规则\s*)?(?:示例\s*)?",
                    "",
                    m.group(1).strip(),
                ).strip()
                txt = re.sub(r"\s*查看\s*", " ", txt).strip()
                txt = " ".join(txt.split())
                if txt and "审核报告" not in txt[:25] and "PC端" not in txt[:25]:
                    return "审核未通过", txt[:280]
            ver_m = re.search(r"版本号[：:]\s*([^\s，,\n]+)", b)
            ver = f"v{ver_m.group(1)}" if ver_m else ""
            return "审核未通过(报告)", f"审核未通过{(' ' + ver) if ver else ''}，明细请查看后台审核报告"
        if "已解冻" in s:
            return "已解冻", "应用已解冻，暂未重新提审上架"
        if "权限审核" in s and "未通过" in b:
            return "权限审核未通过", "应用权限申请审核未通过（需在权限列表查看）"
        return "", ""

    # 荣耀官方邮件提取
    if any(k in s for k in ("Android 17", "风险SDK自查", "服务协议", "有奖调研", "开发者应用分发服务冻结通知", "等级变更提醒", "等级即将变更提醒")):
        return "", ""
    if "分发服务冻结通知" in s:
        m_term = re.search(r"冻结期限[：:]\s*([^\n]+)", b)
        m_rsn = re.search(r"冻结原因[：:]\s*(.+?)(?:\n点击此处|\n此邮件|$)", b, re.S)
        term = m_term.group(1).strip() if m_term else ""
        rsn = m_rsn.group(1).strip() if m_rsn else ""
        return "应用冻结下架", f"冻结期限:{term} | 冻结原因:{rsn}"
    if "复测审核不通过" in s or "复测下架" in b:
        m_type = re.search(r"审核类型[：:]\s*([^\n]+)", b)
        m_op = re.search(r"审核意见[：:]\s*(.+?)(?:\n审核附件|\n全国SDK|\n点击此处|$)", b, re.S)
        return (m_type.group(1).strip() if m_type else "复测不通过"), (m_op.group(1).strip()[:280] if m_op else "")
    if "审核不通过" in s or "审核结果： 不通过" in b or "审核结果：不通过" in b:
        m_at = re.search(r"申请类型[：:]\s*([^\n]+)", b)
        m_op = re.search(r"审核意见[：:]\s*(.+?)(?:\n审核附件|\n全国SDK|\n点击此处|$)", b, re.S)
        at = m_at.group(1).strip() if m_at else "审核"
        return f"{at}驳回", (m_op.group(1).strip()[:280] if m_op else "")
    if "隐私检测不通过" in s:
        m = re.search(r"发现以下隐私相关的问题[：:]\s*(.+?)(?:\n改进建议|\n为确保应用|\n\*详情请参考|$)", b, re.S)
        return "隐私检测不通过", (m.group(1).strip()[:260] if m else s)
    if "变更申请已提交" in s:
        m_at = re.search(r"申请类型[：:]\s*([^\n]+)", b)
        at = m_at.group(1).strip() if m_at else ""
        if "下架" in at:
            return "主动申请下架", "开发者主动提交下架申请"
        if "上架" in at or "版本" in at:
            return f"已提交{at}(待结果)", f"已提交{at}申请，暂未收到审核结果邮件"
    if "变更审核已通过" in s:
        m_at = re.search(r"申请类型[：:]\s*([^\n]+)", b)
        at = m_at.group(1).strip() if m_at else ""
        if "下架" in at:
            return "主动下架", "开发者主动申请下架已通过"
    return "", ""


def _opp_classify_reason(txt: str, etype: str = "") -> str:
    t = (txt or "").strip()
    if not t:
        return "未提审/无记录"
    if etype == "权限审核/见报告" or ("权限审核未通过" in t and ("后台报告" in t or "审核报告" in t or "超 14 天" in t or "超14天" in t)):
        return "权限审核/见报告"
    if etype == "审核未通过(报告)" or "审核报告" in t or "reviewReport" in t or "免登录报告" in t:
        return "审核未通过(见报告)"
    if "收录规则进行评估优化" in t or "评估期间" in t or "未符合收录条件" in t:
        return "平台评估暂不收录"
    if "收录已经饱和" in t or "不再收录此类应用" in t or "不再收录" in t:
        return "品类饱和不再收录"
    if any(k in t for k in ("暂不收录", "功能简单", "功能单一", "简单工具", "单一资讯", "同质化", "马甲")):
        return "功能简单/单一工具"
    if any(k in t for k in ("诱导扣费", "恶意广告", "广告", "热区", "误导用户点击", "欺骗", "弹窗", "开屏")):
        return "广告违规/诱导扣费"
    if any(k in t for k in ("隐私", "收集个人信息", "权限", "SDK", "后台运行")):
        return "隐私/权限合规"
    if any(k in t for k in ("主标题", "知名应用", "品牌", "商标", "图标", "高度相似", "模仿", "广义", "识别性", "应用名称", "名称不符合")) or "icon" in t.lower():
        return "名称/图标侵权或不规范"
    if any(k in t for k in ("资质", "备案", "授权", "软著", "版权", "测绘", "许可证", "ICP")):
        return "资质/备案缺失"
    if any(k in t for k in ("签名", "运营主体不一致", "证书", "核准主体")):
        return "签名/主体不一致"
    if any(k in t for k in ("功能问题", "崩溃", "闪退", "无法打开", "白屏", "无法使用", "功能异常", "交易闭环", "无接单功能")):
        return "功能缺失/异常"
    if "主动" in t and "下架" in t:
        return "主动申请下架"
    if "已解冻" in t:
        return "已解冻未重提"
    if "已提交" in t and ("暂未收到" in t or "待结果" in t):
        return "已提交待结果"
    if any(k in t for k in ("投诉", "退款", "扣费")):
        return "用户扣费投诉"
    return "其他原因"


def _load_vivo_mobile_report_map(conn) -> Dict[str, Dict[str, Any]]:
    """加载已持久化缓存的 vivo 免登录移动端审核报告索引（按 pkg / app_name 取最新一条有效记录）。"""
    has_tbl = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vivo_mobile_audit_reports'").fetchone()
    )
    if not has_tbl:
        return {}
    rows = conn.execute(
        """
        SELECT token, mobile_url, package_name, app_name, version_name, developer_name,
               email_received_at, expire_at, fetch_status, reject_summary,
               evidence_urls_json, fetched_at
        FROM vivo_mobile_audit_reports
        ORDER BY
            CASE WHEN fetch_status = 'ok' AND TRIM(reject_summary) != '' THEN 0 ELSE 1 END ASC,
            email_received_at DESC,
            updated_at DESC
        """
    ).fetchall()
    idx: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        try:
            evs = json.loads(r["evidence_urls_json"] or "[]")
            if not isinstance(evs, list):
                evs = []
        except Exception:
            evs = []
        rec = {
            "token": r["token"],
            "mobile_url": r["mobile_url"] or "",
            "package_name": (r["package_name"] or "").strip(),
            "app_name": (r["app_name"] or "").strip(),
            "version_name": (r["version_name"] or "").strip(),
            "email_received_at": (r["email_received_at"] or "")[:16],
            "expire_at": (r["expire_at"] or "")[:16],
            "fetch_status": r["fetch_status"] or "",
            "reject_summary": (r["reject_summary"] or "").strip(),
            "evidence_urls": evs,
        }
        pkg = rec["package_name"].lower()
        an = rec["app_name"].lower()
        if pkg and f"pkg:{pkg}" not in idx:
            idx[f"pkg:{pkg}"] = rec
        if an and f"name:{an}" not in idx:
            idx[f"name:{an}"] = rec
            base = an.split("-")[0].strip()
            if base and base != an and f"base:{base}" not in idx:
                idx[f"base:{base}"] = rec
    return idx


def _lookup_vivo_mobile_report(
    mrep_map: Dict[str, Dict[str, Any]], pkg: str, app_name: str, alt_name: str = ""
) -> Optional[Dict[str, Any]]:
    if not mrep_map:
        return None
    p = (pkg or "").strip().lower()
    if p and f"pkg:{p}" in mrep_map:
        return mrep_map[f"pkg:{p}"]
    for nm in (app_name, alt_name):
        nl = (nm or "").strip().lower()
        if not nl:
            continue
        if f"name:{nl}" in mrep_map:
            return mrep_map[f"name:{nl}"]
        b = nl.split("-")[0].strip()
        if b and f"base:{b}" in mrep_map:
            return mrep_map[f"base:{b}"]
    return None


def _format_vivo_email_fallback(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把聚合后的 vivo 历史邮件轨迹格式化为统一的回退原因对象（优先明文审核驳回，其次下架/整改、权限审核及版本次数）。"""
    if not rec:
        return None
    det_rej = rec.get("detail_reject")
    det_oth = rec.get("detail_other")
    latest_rej_time = rec.get("latest_reject_time") or ""
    latest_rej_ver = rec.get("latest_reject_ver") or ""
    rej_cnt = int(rec.get("reject_count") or 0)
    latest_perm_time = rec.get("latest_perm_time") or ""
    perm_cnt = int(rec.get("perm_fail_count") or 0)

    chosen = None
    if det_rej and det_oth:
        chosen = det_rej if (det_rej.get("time") or "") >= (det_oth.get("time") or "") else det_oth
    else:
        chosen = det_rej or det_oth

    if chosen:
        reason = chosen["reason"]
        rtime = chosen["time"]
        etype = chosen["etype"]
        if latest_rej_time and latest_rej_time > rtime:
            ver_tag = f" {latest_rej_ver}" if latest_rej_ver else ""
            reason = f"[最新 {latest_rej_time[:10]}{ver_tag} 再次驳回；邮件明文 {rtime[:10]}] {reason}"
            rtime = latest_rej_time
        return {"etype": etype, "time": rtime, "reason": reason, "is_plain": True}

    if perm_cnt > 0:
        if rej_cnt > 0:
            ver_tag = f" {latest_rej_ver}" if latest_rej_ver else ""
            reason = (
                f"最新 {latest_rej_time[:10]}{ver_tag} 审核未通过（历史邮件共 {rej_cnt} 次驳回，超 14 天无正文明细）；"
                f"邮件命中：权限审核未通过（最近 {latest_perm_time[:10]}，共 {perm_cnt} 次）"
            )
            return {
                "etype": "权限审核/见报告",
                "time": max(latest_rej_time, latest_perm_time),
                "reason": reason,
                "is_plain": False,
            }
        return {
            "etype": "权限审核未通过",
            "time": latest_perm_time,
            "reason": f"邮件命中：应用权限审核未通过（最近 {latest_perm_time[:10]}，共 {perm_cnt} 次，需在后台权限列表查看）",
            "is_plain": False,
        }

    if rej_cnt > 0:
        ver_tag = f" {latest_rej_ver}" if latest_rej_ver else ""
        reason = f"最新 {latest_rej_time[:10]}{ver_tag} 审核未通过（历史邮件共 {rej_cnt} 次驳回，正文无明文且已超 14 天免登录报告期，需登录后台查看）"
        return {
            "etype": "审核未通过(报告)",
            "time": latest_rej_time,
            "reason": reason,
            "is_plain": False,
        }
    return None


def _load_vivo_email_fallback_map(
    conn,
    target_pkgs: Optional[set] = None,
    target_names: Optional[set] = None,
) -> Dict[str, Dict[str, Any]]:
    """从 inbox_messages 批量聚合 vivo 超 14 天审核驳回/下架整改/权限审核历史邮件索引。"""
    has_inbox = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_messages'").fetchone())
    if not has_inbox:
        return {}
    filter_mode = target_pkgs is not None or target_names is not None
    t_pkgs = {str(p).strip().lower() for p in (target_pkgs or set()) if str(p).strip()}
    t_names = {str(n).strip().lower() for n in (target_names or set()) if str(n).strip()}
    if filter_mode and not t_pkgs and not t_names:
        return {}

    rows = conn.execute(
        """
        SELECT received_at, app_name, package_name, subject, body_text
        FROM inbox_messages
        WHERE channel = 'vivo'
          AND category_label IN ('下架/冻结/整改', '审核/上架结果', '权限审核通知')
          AND subject NOT LIKE '%已发布%'
          AND subject NOT LIKE '%Android 17%'
          AND subject NOT LIKE '%风险SDK%'
          AND subject NOT LIKE '%有奖调研%'
        ORDER BY received_at DESC, id DESC
        """
    ).fetchall()

    agg: Dict[str, Dict[str, Any]] = {}
    for em in rows:
        pkg = (em["package_name"] or "").strip().lower()
        an = (em["app_name"] or "").strip()
        subj = em["subject"] or ""
        body = em["body_text"] or ""
        if not pkg and body:
            pm = re.search(r"\b(com\.[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+)\b", body[:800])
            if pm:
                pkg = pm.group(1).lower()
        if not an or an in ("vivo开发者", "已下架", "审核未通过", "用户投诉通知", "咨询进度回访"):
            qm = re.search(r"[“\"]([^”\"\n]{2,40})[”\"]", subj + "\n" + body[:300])
            if qm:
                an = qm.group(1).strip()

        keys: List[str] = []
        if pkg:
            keys.append(f"pkg:{pkg}")
        if an:
            an_low = an.lower()
            keys.append(f"name:{an_low}")
            base = an.split("-")[0].strip().lower()
            if base and base != an_low:
                keys.append(f"base:{base}")
        if not keys:
            continue

        if filter_mode:
            matched_target = False
            if pkg and pkg in t_pkgs:
                matched_target = True
            elif an:
                an_l = an.lower()
                base_l = an_l.split("-")[0].strip()
                if an_l in t_names or (base_l and base_l in t_names):
                    matched_target = True
            if not matched_target:
                continue

        etype, ersn = _opp_extract_email_reason("vivo", subj, body)
        if not etype:
            continue
        rtime = (em["received_at"] or "")[:16]
        clean_rsn = _opp_strip_urls(ersn)
        is_reject_mail = etype in ("审核未通过", "审核未通过(报告)")
        ver = ""
        if is_reject_mail:
            vm = re.search(r"版本号[：:]\s*([^\s，,\n]+)", body[:500])
            if vm:
                ver = f"v{vm.group(1).strip()}"

        for k in keys:
            st = agg.get(k)
            if st is None:
                st = {
                    "detail_reject": None,
                    "detail_other": None,
                    "latest_reject_time": "",
                    "latest_reject_ver": "",
                    "reject_count": 0,
                    "latest_perm_time": "",
                    "perm_fail_count": 0,
                }
                agg[k] = st
            if is_reject_mail:
                st["reject_count"] += 1
                if not st["latest_reject_time"]:
                    st["latest_reject_time"] = rtime
                    st["latest_reject_ver"] = ver
            if etype == "审核未通过":
                if st["detail_reject"] is None:
                    st["detail_reject"] = {"time": rtime, "etype": etype, "reason": clean_rsn}
            elif etype == "权限审核未通过":
                st["perm_fail_count"] += 1
                if not st["latest_perm_time"]:
                    st["latest_perm_time"] = rtime
            elif etype != "审核未通过(报告)":
                if st["detail_other"] is None:
                    st["detail_other"] = {"time": rtime, "etype": etype, "reason": clean_rsn}

    out: Dict[str, Dict[str, Any]] = {}
    for k, st in agg.items():
        fmt = _format_vivo_email_fallback(st)
        if fmt:
            out[k] = fmt
    return out


def _lookup_vivo_email_fallback(
    email_map: Dict[str, Dict[str, Any]], pkg: str, app_name: str, alt_name: str = ""
) -> Optional[Dict[str, Any]]:
    if not email_map:
        return None
    p = (pkg or "").strip().lower()
    if p and f"pkg:{p}" in email_map:
        return email_map[f"pkg:{p}"]
    for nm in (app_name, alt_name):
        nl = (nm or "").strip().lower()
        if not nl:
            continue
        if f"name:{nl}" in email_map:
            return email_map[f"name:{nl}"]
        b = nl.split("-")[0].strip()
        if b and f"base:{b}" in email_map:
            return email_map[f"base:{b}"]
    return None


def _load_opp_reason_index(conn) -> Dict[str, Any]:
    """轻量构建 vivo / 荣耀待提审包最新官方原因索引（优先 vivo 免登录移动端审核报告，超14天自动回退历史邮件匹配）。"""
    vivo_mobile_map = _load_vivo_mobile_report_map(conn)
    vivo_email_map = _load_vivo_email_fallback_map(conn)
    listing_meta: Dict[Tuple[str, str], Dict[str, str]] = {}
    for r in conn.execute(
        """
        SELECT channel, package_name, app_name, reject_reason, rectify_reason, updated_at
        FROM app_listings
        WHERE channel IN ('vivo', 'rongyao') AND status_group != '已上架'
        """
    ).fetchall():
        ch = (r["channel"] or "").strip().lower()
        pkg = (r["package_name"] or "").strip().lower()
        an = (r["app_name"] or "").strip().lower()
        raw_rej = r["reject_reason"] or ""
        raw_rec = r["rectify_reason"] or ""
        rurl = _opp_extract_vivo_report_url(raw_rej)
        clean_rej = _opp_clean_text(raw_rej)
        if clean_rej and ("录屏" in clean_rej or "img.zerozone.fun" in clean_rej) and "不通过" not in clean_rej:
            clean_rej = ""
        clean_rec = _opp_clean_text(raw_rec)
        if clean_rec and ("录屏" in clean_rec or "img.zerozone.fun" in clean_rec):
            clean_rec = ""
        info = {"rej": clean_rej, "rec": clean_rec, "report_url": rurl, "updated_at": r["updated_at"] or ""}
        if pkg:
            listing_meta[(ch, f"pkg:{pkg}")] = info
        if an:
            listing_meta[(ch, f"name:{an}")] = info

    email_detail: Dict[Tuple[str, str], Dict[str, str]] = {}
    email_latest: Dict[Tuple[str, str], Dict[str, str]] = {}
    has_inbox = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_messages'").fetchone())
    if has_inbox:
        rows = conn.execute(
            """
            SELECT channel, received_at, app_name, package_name, subject, body_text
            FROM inbox_messages
            WHERE channel IN ('vivo', 'rongyao')
              AND category_label IN ('下架/冻结/整改', '审核/上架结果', '权限审核通知')
              AND subject NOT LIKE '%已发布%'
              AND subject NOT LIKE '%Android 17%'
              AND subject NOT LIKE '%风险SDK%'
              AND subject NOT LIKE '%有奖调研%'
            ORDER BY received_at DESC, id DESC
            """
        ).fetchall()
        for em in rows:
            plat = (em["channel"] or "").strip().lower()
            pkg = (em["package_name"] or "").strip().lower()
            an = (em["app_name"] or "").strip()
            subj = em["subject"] or ""
            body = em["body_text"] or ""
            if not pkg and body:
                pm = re.search(r"\b(com\.[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+)\b", body[:400])
                if pm:
                    pkg = pm.group(1).lower()
            if not an or an in ("vivo开发者", "已下架", "审核未通过", "用户投诉通知", "咨询进度回访", "荣耀应用市场"):
                qm = re.search(r"[“\"]([^”\"\n]{2,40})[”\"]", subj + "\n" + body[:260])
                if qm:
                    an = qm.group(1).strip()
            keys: List[str] = []
            if pkg:
                keys.append(f"pkg:{pkg}")
            if an:
                an_low = an.lower()
                keys.append(f"name:{an_low}")
                base = an.split("-")[0].strip().lower()
                if base and base != an_low:
                    keys.append(f"base:{base}")
            if not keys:
                continue
            # 剪枝：若所有索引键均已拿到实质明文原因与最新通知，则直接跳过正文解析
            if all((plat, k) in email_detail and (plat, k) in email_latest for k in keys):
                continue
            etype, ersn = _opp_extract_email_reason(plat, subj, body)
            if not etype:
                continue
            is_detail = (etype not in ("审核未通过(报告)", "权限审核未通过")) and (not etype.startswith("已提交"))
            rec = {"time": (em["received_at"] or "")[:16], "etype": etype, "reason": _opp_strip_urls(ersn)}
            for k in keys:
                pk = (plat, k)
                if pk not in email_latest:
                    email_latest[pk] = rec
                if is_detail and pk not in email_detail:
                    email_detail[pk] = rec

    return {"vivo_mobile": vivo_mobile_map, "vivo_email": vivo_email_map, "listing": listing_meta, "detail": email_detail, "latest": email_latest}


def _resolve_opp_latest_reason(
    reason_idx: Dict[str, Any], plat: str, cell: Optional[Dict[str, Any]], it: Dict[str, Any]
) -> Dict[str, Any]:
    """为单个待提审包解析最新原因大类、摘要、时间及免登录移动端审核报告链接。"""
    if cell is None:
        return {
            "latest_reason_cat": "该渠道未建档",
            "latest_reason_type": "未建档",
            "latest_reason_time": "",
            "latest_reason": "该渠道尚未创建应用记录，可直接新上提审",
            "report_url": "",
            "report_is_mobile": False,
            "evidence_urls": [],
        }
    pkg = str(it.get("package_name") or "").strip().lower()
    an = str((cell.get("app_name") if cell and cell.get("app_name") else it.get("app_name")) or "").strip()
    base_an = str(it.get("app_name") or "").strip()
    cand_keys: List[str] = []
    if pkg:
        cand_keys.append(f"pkg:{pkg}")
    for nm in (an, base_an):
        if nm:
            nl = nm.lower()
            if f"name:{nl}" not in cand_keys:
                cand_keys.append(f"name:{nl}")
            b = nm.split("-")[0].strip().lower()
            if b and f"base:{b}" not in cand_keys:
                cand_keys.append(f"base:{b}")

    lm = None
    for k in cand_keys:
        if (plat, k) in reason_idx["listing"]:
            lm = reason_idx["listing"][(plat, k)]
            break
    pc_report_url = (lm or {}).get("report_url") or ""

    mrep = _lookup_vivo_mobile_report(reason_idx.get("vivo_mobile") or {}, pkg, an, base_an) if plat == "vivo" else None
    vivo_em = _lookup_vivo_email_fallback(reason_idx.get("vivo_email") or {}, pkg, an, base_an) if plat == "vivo" else None
    mobile_url = (mrep or {}).get("mobile_url") or ""
    evidence_urls = (mrep or {}).get("evidence_urls") or []
    report_url = mobile_url or pc_report_url
    report_is_mobile = bool(mobile_url)

    detail_rec = None
    latest_rec = None
    for k in cand_keys:
        if detail_rec is None and (plat, k) in reason_idx["detail"]:
            detail_rec = reason_idx["detail"][(plat, k)]
        if latest_rec is None and (plat, k) in reason_idx["latest"]:
            latest_rec = reason_idx["latest"][(plat, k)]

    etype = ""
    rtime = ""
    reason = ""
    mrep_time = (mrep or {}).get("email_received_at") or ""
    mrep_sum = (mrep or {}).get("reject_summary") or ""
    vivo_em_plain_time = (vivo_em.get("time") or "") if (vivo_em and vivo_em.get("is_plain")) else ""
    ref_detail_time = vivo_em_plain_time or ((detail_rec or {}).get("time") or "")

    if mrep and mrep_sum and (not ref_detail_time or mrep_time >= ref_detail_time):
        etype = "人工补录报告" if str(mrep.get("token") or "").startswith("manual:") else "移动端审核报告"
        rtime = mrep_time or (latest_rec["time"] if latest_rec else "")
        reason = mrep_sum
    elif plat == "vivo" and vivo_em and vivo_em.get("is_plain"):
        etype = vivo_em["etype"]
        rtime = vivo_em["time"]
        reason = vivo_em["reason"]
    elif detail_rec:
        etype = detail_rec["etype"]
        rtime = detail_rec["time"]
        reason = detail_rec["reason"]
        if latest_rec and latest_rec["time"] > detail_rec["time"] and latest_rec["etype"] == "审核未通过(报告)":
            reason = f"[最新 {latest_rec['time'][:10]} 再次驳回；邮件明文 {detail_rec['time'][:10]}] {reason}"
            rtime = latest_rec["time"]
    elif lm and lm.get("rec"):
        etype = "整改/下架"
        rtime = (lm.get("updated_at") or "")[:16]
        reason = _opp_strip_urls(lm["rec"])
    elif plat == "vivo" and vivo_em and vivo_em.get("reason"):
        etype = vivo_em["etype"]
        rtime = vivo_em["time"]
        reason = vivo_em["reason"]
    elif lm and lm.get("rej"):
        rtime = (latest_rec["time"] if latest_rec else "") or (lm.get("updated_at") or "")[:16]
        if "reviewReport" in lm["rej"] or "审核报告" in lm["rej"]:
            etype = "审核未通过(报告)"
            if mobile_url:
                reason = "审核未通过（已获取免登录移动端审核报告链接）"
            else:
                reason = "早期审核未通过（已超 14 天免登录报告有效期，需登录后台查看）"
        else:
            etype = "驳回"
            reason = _opp_strip_urls(lm["rej"])
    elif latest_rec:
        etype = latest_rec["etype"]
        rtime = latest_rec["time"]
        reason = latest_rec["reason"]

    reason_short = " ".join(reason.split())
    if len(reason_short) > 180:
        reason_short = reason_short[:180] + "…"
    cat_lbl = _opp_classify_reason(reason_short, etype)
    return {
        "latest_reason_cat": cat_lbl,
        "latest_reason_type": etype or "无记录",
        "latest_reason_time": rtime,
        "latest_reason": reason_short or "暂无官方邮件或驳回原因记录（可能仅建壳未提审）",
        "report_url": report_url,
        "report_is_mobile": report_is_mobile,
        "evidence_urls": evidence_urls,
    }


def _build_opportunity_payload(conn) -> Dict[str, Any]:
    """按 vivo / 荣耀完全独立口径，实时计算各自 Top 8 限制、未在架待提审包（不含本渠道已在架）及友商 2-3 家缺口。"""
    data = list_apps_grouped(
        q="",
        entity_id=None,
        sheet_name="",
        sheet_type="",
        channel="",
        status_group="",
        listing_status="",
        promo_status="",
        has_freeze=False,
        page=1,
        page_size=5000,
        _viewer=None,
        conn=conn,
    )
    items = data.get("items") or []
    reason_idx = _load_opp_reason_index(conn)

    entities_map = {
        int(r["id"]): {"id": int(r["id"]), "short_name": r["short_name"] or "", "full_name": r["full_name"] or ""}
        for r in conn.execute("SELECT id, full_name, short_name FROM entities").fetchall()
    }
    perm_frozen_ids: Dict[str, set] = {"vivo": set(), "rongyao": set()}
    perm_frozen_names: Dict[str, set] = {"vivo": set(), "rongyao": set()}
    temp_frozen_ids: Dict[str, set] = {"vivo": set(), "rongyao": set()}
    temp_frozen_names: Dict[str, set] = {"vivo": set(), "rongyao": set()}

    has_ov_tbl = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_channel_status_overrides'").fetchone()
    )
    if has_ov_tbl:
        for r in conn.execute(
            "SELECT entity_id, platform, manual_status, manual_note FROM entity_channel_status_overrides WHERE platform IN ('vivo', 'rongyao')"
        ).fetchall():
            plat = str(r["platform"] or "").strip().lower()
            mst = str(r["manual_status"] or "").strip()
            if plat in perm_frozen_ids and "永久冻结" in mst:
                eid = int(r["entity_id"])
                perm_frozen_ids[plat].add(eid)
                e = entities_map.get(eid) or {}
                for nm in (e.get("short_name"), e.get("full_name")):
                    if nm:
                        perm_frozen_names[plat].add(nm.strip())

    for r in conn.execute(
        "SELECT entity_id, platform, account_status FROM developer_accounts WHERE platform IN ('vivo', 'rongyao')"
    ).fetchall():
        plat = str(r["platform"] or "").strip().lower()
        ast = str(r["account_status"] or "").strip()
        if plat in temp_frozen_ids and "冻" in ast:
            eid = int(r["entity_id"])
            if eid not in perm_frozen_ids[plat]:
                temp_frozen_ids[plat].add(eid)
                e = entities_map.get(eid) or {}
                for nm in (e.get("short_name"), e.get("full_name")):
                    if nm:
                        temp_frozen_names[plat].add(nm.strip())

    def _entity_freeze_flag(plat: str, cell: Optional[Dict[str, Any]], it: Dict[str, Any]) -> str:
        if cell:
            st_txt = f"{cell.get('display_status') or ''} {cell.get('listing_status') or ''}"
            if "永久冻结" in st_txt:
                return "永久冻结"
        cand_names: List[str] = []
        if cell:
            for k in ("entity_short", "entity_full"):
                if cell.get(k):
                    cand_names.append(str(cell[k]).strip())
        if not cand_names:
            cand_names = [str(x).strip() for x in (it.get("entities") or []) if str(x).strip()]
        if not cand_names:
            return "正常"
        if all(nm in perm_frozen_names[plat] for nm in cand_names):
            return "永久冻结"
        if any(nm in perm_frozen_names[plat] for nm in cand_names):
            return "含永久冻结主体(多主体)"
        if all(nm in temp_frozen_names[plat] for nm in cand_names):
            return "已冻结(非永久)"
        if any(nm in temp_frozen_names[plat] for nm in cand_names):
            return "含已冻结主体"
        return "正常"

    freeze_entities = {
        plat: {
            "perm_frozen": [
                {
                    "entity_id": eid,
                    "short_name": (entities_map.get(eid) or {}).get("short_name") or (entities_map.get(eid) or {}).get("full_name") or str(eid),
                    "full_name": (entities_map.get(eid) or {}).get("full_name") or "",
                }
                for eid in sorted(perm_frozen_ids[plat])
            ],
            "temp_frozen": [
                {
                    "entity_id": eid,
                    "short_name": (entities_map.get(eid) or {}).get("short_name") or (entities_map.get(eid) or {}).get("full_name") or str(eid),
                    "full_name": (entities_map.get(eid) or {}).get("full_name") or "",
                }
                for eid in sorted(temp_frozen_ids[plat])
            ],
        }
        for plat in ("vivo", "rongyao")
    }

    def _build_channel_bundle(plat: str) -> Dict[str, Any]:
        spec = _OPPORTUNITY_CHANNEL_SPECS[plat]
        plabel = spec["label"]
        other_defs = _OPPORTUNITY_OTHER_FOR_VIVO if plat == "vivo" else _OPPORTUNITY_OTHER_FOR_RY
        playable_entries = [e for e in spec["top8"] if e["is_playable"]]
        playable_sheets = spec["playable_sheets"]
        extra_sheet_notes = spec.get("extra_sheet_notes") or {}

        sheet_top8_info: Dict[str, Dict[str, Any]] = {}
        for e in spec["top8"]:
            for sn in e["sheet_names"]:
                sheet_top8_info[sn] = {
                    "rank": e["rank"],
                    "top8_name": e["top8_name"],
                    "is_playable": e["is_playable"],
                    "status_tag": e["status_tag"],
                    "status_tone": e["status_tone"],
                    "short_note": e["short_note"],
                }

        top8_rows: List[Dict[str, Any]] = []
        ch_playable_summary: List[Dict[str, Any]] = []
        ch_playable_items: List[Dict[str, Any]] = []

        for entry in spec["top8"]:
            matched = [it for it in items if _opp_match_cat(entry["key"], it)]
            perm_cnt = 0
            un_exist_cnt = 0
            un_new_cnt = 0
            un_temp_cnt = 0
            un_ge2_cnt = 0

            for it in matched:
                cm = it.get("channels") or {}
                cell = cm.get(plat)
                # 已经在当前渠道在架的包，不再纳入「可做与提审」统计与列表
                if _opp_is_online(cell):
                    continue
                fflag = _entity_freeze_flag(plat, cell, it)
                if fflag == "永久冻结":
                    perm_cnt += 1
                    continue
                other_on = [cl for ck, cl in other_defs if _opp_is_online(cm.get(ck))]
                hm_on = _opp_is_online(cm.get("harmony"))
                other_str = " + ".join(other_on) + (" (+鸿蒙)" if hm_on and other_on else ("鸿蒙" if hm_on else ""))
                if cell is not None:
                    bucket = "unlisted_existing"
                    bucket_label = "未上架（已有记录）"
                    un_exist_cnt += 1
                    if "已冻结" in fflag:
                        un_temp_cnt += 1
                    if len(other_on) >= 2:
                        un_ge2_cnt += 1
                else:
                    bucket = "unlisted_new"
                    bucket_label = "未上架（该渠道未建档）"
                    un_new_cnt += 1
                    if "已冻结" in fflag:
                        un_temp_cnt += 1
                    if len(other_on) >= 2:
                        un_ge2_cnt += 1

                if entry["is_playable"]:
                    diff_names = "；".join(
                        f"{d.get('app_name', '')}({d.get('channel_text', '')})"
                        for d in (it.get("diff_channel_names") or [])
                        if d.get("app_name")
                    )
                    ch_app_name = (cell.get("app_name") if cell and cell.get("app_name") else it.get("app_name")) or "-"
                    rinfo = _resolve_opp_latest_reason(reason_idx, plat, cell, it)
                    ch_playable_items.append({
                        "cat_key": entry["key"],
                        "top8_rank": entry["rank"],
                        "cat_title": entry["display_name"],
                        "top8_name": entry["top8_name"],
                        "status_tag": entry["status_tag"],
                        "platform": plat,
                        "plat_label": plabel,
                        "bucket": bucket,
                        "bucket_label": bucket_label,
                        "app_code": it.get("app_code") or "",
                        "app_name": ch_app_name,
                        "base_name": it.get("app_name") or "",
                        "diff_names": diff_names,
                        "package_name": it.get("package_name") or "",
                        "sheet_name": it.get("sheet_name") or "",
                        "listing_id": cell.get("id") if cell else None,
                        "entity_id": (cell.get("entity_id") if cell and cell.get("entity_id") else it.get("primary_entity_id")),
                        "entity": (cell.get("entity_short") if cell and cell.get("entity_short") else " / ".join(it.get("entities") or [])) or "-",
                        "freeze_flag": fflag,
                        "cell_status": _format_app_channel_cell(cell) if cell else "该渠道未建档",
                        "other_on_cnt": len(other_on),
                        "other_on_str": other_str or "-",
                        "vivo": _format_app_channel_cell(cm.get("vivo")) or "-",
                        "oppo": _format_app_channel_cell(cm.get("oppo")) or "-",
                        "rongyao": _format_app_channel_cell(cm.get("rongyao")) or "-",
                        "huawei": _format_app_channel_cell(cm.get("huawei")) or "-",
                        "harmony": _format_app_channel_cell(cm.get("harmony")) or "-",
                        "xiaomi": _format_app_channel_cell(cm.get("xiaomi")) or "-",
                        **rinfo,
                    })

            un_tot = un_exist_cnt + un_new_cnt
            row_stat = {
                "rank": entry["rank"],
                "cat_key": entry["key"],
                "top8_name": entry["top8_name"],
                "cat_title": entry["display_name"],
                "sheet_label": entry["sheet_label"],
                "is_playable": entry["is_playable"],
                "status_tag": entry["status_tag"],
                "status_tone": entry["status_tone"],
                "priority": entry["status_tag"],
                "restriction": entry["restriction"],
                "platform": plat,
                "plat_label": plabel,
                "total_cat": perm_cnt + un_tot,
                "perm_frozen": perm_cnt,
                "non_perm_total": un_tot,
                "online": 0,
                "online_temp_frozen": 0,
                "unlisted_total": un_tot,
                "unlisted_existing": un_exist_cnt,
                "unlisted_new": un_new_cnt,
                "unlisted_temp_frozen": un_temp_cnt,
                "unlisted_other_ge2": un_ge2_cnt,
            }
            top8_rows.append(row_stat)
            if entry["is_playable"]:
                ch_playable_summary.append(row_stat)

        playable_totals = {
            "total_cat": sum(s["total_cat"] for s in ch_playable_summary),
            "perm_frozen": sum(s["perm_frozen"] for s in ch_playable_summary),
            "non_perm_total": sum(s["non_perm_total"] for s in ch_playable_summary),
            "online": 0,
            "online_temp_frozen": 0,
            "unlisted_total": sum(s["unlisted_total"] for s in ch_playable_summary),
            "unlisted_existing": sum(s["unlisted_existing"] for s in ch_playable_summary),
            "unlisted_new": sum(s["unlisted_new"] for s in ch_playable_summary),
            "unlisted_temp_frozen": sum(s["unlisted_temp_frozen"] for s in ch_playable_summary),
            "unlisted_other_ge2": sum(s["unlisted_other_ge2"] for s in ch_playable_summary),
        }

        # 本渠道缺失池（仅按本渠道可做 4 类判定 is_playable，严禁串入另一渠道的可做品类）
        pool_items: List[Dict[str, Any]] = []
        c3: Counter = Counter()
        c2: Counter = Counter()
        pl_c3 = 0
        pl_c2 = 0
        for it in items:
            cm = it.get("channels") or {}
            if _opp_is_online(cm.get(plat)):
                continue
            on_4 = [cl for ck, cl in other_defs if _opp_is_online(cm.get(ck))]
            if len(on_4) < 2:
                continue
            hm_on = _opp_is_online(cm.get("harmony"))
            sname = str(it.get("sheet_name") or "未归类").strip() or "未归类"
            matched_top8 = None
            for e in spec["top8"]:
                if _opp_match_cat(e["key"], it):
                    matched_top8 = e
                    break
            is_pl = bool(matched_top8 and matched_top8["is_playable"])
            if matched_top8 is not None:
                top8_note = matched_top8["short_note"]
                top8_tone = matched_top8["status_tone"]
                top8_rank = matched_top8["rank"]
            elif sname in extra_sheet_notes:
                top8_note = extra_sheet_notes[sname]
                top8_tone = "amber"
                top8_rank = 0
            else:
                top8_note = ""
                top8_tone = "gray"
                top8_rank = 0

            tcell = cm.get(plat)
            fflag = _entity_freeze_flag(plat, tcell, it)
            other_cnt = len(on_4)
            if other_cnt >= 3:
                c3[sname] += 1
                if is_pl:
                    pl_c3 += 1
            else:
                c2[sname] += 1
                if is_pl:
                    pl_c2 += 1
            rinfo = _resolve_opp_latest_reason(reason_idx, plat, tcell, it)
            pool_items.append({
                "target_platform": plat,
                "target_label": plabel,
                "sheet_name": sname,
                "is_playable": is_pl,
                "top8_rank": top8_rank,
                "top8_note": top8_note,
                "top8_tone": top8_tone,
                "other_cnt": other_cnt,
                "other_combo": " + ".join(on_4) + (" (+鸿蒙)" if hm_on else ""),
                "app_code": it.get("app_code") or "",
                "app_name": it.get("app_name") or "",
                "package_name": it.get("package_name") or "",
                "entities": " / ".join(it.get("entities") or []) or "-",
                "freeze_flag": fflag,
                "target_status": _format_app_channel_cell(tcell) if tcell else "未建档",
                "vivo": _format_app_channel_cell(cm.get("vivo")) or "-",
                "oppo": _format_app_channel_cell(cm.get("oppo")) or "-",
                "rongyao": _format_app_channel_cell(cm.get("rongyao")) or "-",
                "huawei": _format_app_channel_cell(cm.get("huawei")) or "-",
                "harmony": _format_app_channel_cell(cm.get("harmony")) or "-",
                "xiaomi": _format_app_channel_cell(cm.get("xiaomi")) or "-",
                **rinfo,
            })

        pool_items.sort(
            key=lambda x: (-x["other_cnt"], 0 if x["is_playable"] else 1, -(c3[x["sheet_name"]] + c2[x["sheet_name"]]), x["sheet_name"], x["app_code"])
        )
        all_sheets = sorted(
            set(c3.keys()) | set(c2.keys()),
            key=lambda s: (0 if s in playable_sheets else 1, -(c3[s] * 100 + c2[s]), s),
        )
        cat_rows = []
        for s in all_sheets:
            ti = sheet_top8_info.get(s)
            cat_rows.append({
                "sheet_name": s,
                "is_playable": s in playable_sheets,
                "top8_rank": ti["rank"] if ti else 0,
                "top8_note": ti["short_note"] if ti else extra_sheet_notes.get(s, ""),
                "top8_tone": ti["status_tone"] if ti else ("amber" if s in extra_sheet_notes else "gray"),
                "count_3": c3[s],
                "count_2": c2[s],
                "total": c3[s] + c2[s],
            })

        missing_pool = {
            "platform": plat,
            "label": plabel,
            "count_3": sum(c3.values()),
            "count_2": sum(c2.values()),
            "total": len(pool_items),
            "playable_count_3": pl_c3,
            "playable_count_2": pl_c2,
            "playable_total": pl_c3 + pl_c2,
            "category_count_3": len(c3),
            "category_count_2": len(c2),
            "category_count": len(all_sheets),
            "categories": cat_rows,
            "items": pool_items,
        }

        return {
            "platform": plat,
            "label": plabel,
            "channel_rule": spec["channel_rule"],
            "playable_count": len(playable_entries),
            "restricted_count": len(spec["top8"]) - len(playable_entries),
            "playable_names": [e["sheet_label"] for e in playable_entries],
            "top8": top8_rows,
            "playable_summary": ch_playable_summary,
            "playable_totals": playable_totals,
            "playable_items": ch_playable_items,
            "freeze_entities": freeze_entities[plat],
            "missing_pool": missing_pool,
        }

    vivo_bundle = _build_channel_bundle("vivo")
    ry_bundle = _build_channel_bundle("rongyao")

    return {
        "generated_at": _beijing_now(),
        "total_grouped_apps": len(items),
        "total_listings": data.get("total_listings") or 0,
        "channels": {
            "vivo": vivo_bundle,
            "rongyao": ry_bundle,
        },
        # 向后兼容结构（均严格保持各自渠道独立口径，不再跨渠道串标）
        "freeze_entities": freeze_entities,
        "playable_summary": vivo_bundle["playable_summary"] + ry_bundle["playable_summary"],
        "playable_items": vivo_bundle["playable_items"] + ry_bundle["playable_items"],
        "missing_pools": {
            "vivo": vivo_bundle["missing_pool"],
            "rongyao": ry_bundle["missing_pool"],
        },
    }


@router.get("/opportunity-overview")
def get_app_opportunity_overview(
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """返回「可做与提审」实时聚合数据（vivo 与 荣耀完全分渠道独立统计 Top 8 限制、非永久冻结包与友商 2-3 家缺口）。"""
    return _build_opportunity_payload(conn)


@router.get("/opportunity-export")
def export_app_opportunity_xlsx(
    platform: str = Query(""),
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """导出「可做与提审」分渠道 Excel 表格（默认双渠道独立 7-Sheet，支持 ?platform=vivo 或 ?platform=rongyao 导出单渠道 3-Sheet）。"""
    plat_filter = (platform or "").strip().lower()
    if plat_filter and plat_filter not in ("vivo", "rongyao"):
        raise HTTPException(status_code=400, detail="platform 仅支持 vivo、rongyao 或留空")

    payload = _build_opportunity_payload(conn)
    wb = openpyxl.Workbook()
    first_sheet = True

    top8_hdr = [
        "Top8排名", "Top8品类", "库内匹配口径", "是否可做", "策略状态", "渠道限制与跑量说明",
        "未在架候选总数", "永久冻结排除", "待提审可用(非永冻)",
        "未上架-已有记录", "未上架-该渠道未建档", "友商>=2家在架", "含已冻结主体(非永久)",
    ]
    p_hdr = [
        "Top8排名", "渠道", "可做品类", "策略状态", "待提审分组", "友商在架数", "友商在架渠道",
        "AppCode", "App名称", "包名", "归属主体", "主体冻结状态", "当前渠道状态",
        "最新原因大类", "最新原因时间", "最新官方原因", "审核报告链接",
        "vivo", "OPPO", "荣耀", "华为", "鸿蒙", "小米",
    ]
    m_hdr = [
        "缺失渠道", "友商在架数", "本渠道是否可做", "本渠道Top8策略", "品类", "AppCode", "App名称", "包名",
        "归属主体", "目标渠道主体冻结", "目标渠道当前状态", "最新原因大类", "最新原因时间", "最新官方原因",
        "在架友商组合", "vivo", "OPPO", "荣耀", "华为", "鸿蒙", "小米",
    ]
    bucket_rank = {"unlisted_existing": 0, "unlisted_new": 1}
    target_plats = [plat_filter] if plat_filter else ["vivo", "rongyao"]

    for plat in target_plats:
        ch = payload["channels"][plat]
        plabel = ch["label"]
        t_rows = []
        for s in ch["top8"]:
            t_rows.append([
                f"#{s['rank']}", s["top8_name"], s["sheet_label"],
                "可做" if s["is_playable"] else "受限/不可做",
                s["status_tag"], s["restriction"],
                s["total_cat"], s["perm_frozen"], s["unlisted_total"],
                s["unlisted_existing"], s["unlisted_new"],
                s["unlisted_other_ge2"], s["unlisted_temp_frozen"],
            ])
        pt = ch["playable_totals"]
        t_rows.append([
            "合计", f"仅 {plabel} 可做 {ch['playable_count']} 类待提审小计", " / ".join(ch["playable_names"]),
            "可做小计", "-", "仅汇总本渠道未在架可做品类（已剔除本渠道在架包与永久冻结主体）",
            pt["total_cat"], pt["perm_frozen"], pt["unlisted_total"],
            pt["unlisted_existing"], pt["unlisted_new"],
            pt["unlisted_other_ge2"], pt["unlisted_temp_frozen"],
        ])
        write_styled_sheet(
            wb,
            f"{plabel}_Top8限制与可做总览",
            top8_hdr,
            t_rows,
            int_cols=tuple(range(7, 14)),
            bold_row_indices={len(t_rows) - 1},
            use_active=first_sheet,
        )
        first_sheet = False

        p_items = sorted(
            ch["playable_items"],
            key=lambda x: (x["top8_rank"], bucket_rank.get(x["bucket"], 9), -x["other_on_cnt"], x["app_code"]),
        )
        p_rows = [
            [
                f"#{x['top8_rank']}", x["plat_label"], x["cat_title"], x["status_tag"],
                x["bucket_label"], x["other_on_cnt"], x["other_on_str"],
                x["app_code"], x["app_name"], x["package_name"], x["entity"], x["freeze_flag"], x["cell_status"],
                x.get("latest_reason_cat") or "-", x.get("latest_reason_time") or "-", x.get("latest_reason") or "-", x.get("report_url") or "",
                x["vivo"], x["oppo"], x["rongyao"], x["huawei"], x["harmony"], x["xiaomi"],
            ]
            for x in p_items
        ]
        write_styled_sheet(wb, f"{plabel}_可做非永久冻结明细", p_hdr, p_rows, int_cols=(6,))

    for plat in target_plats:
        ch = payload["channels"][plat]
        plabel = ch["label"]
        m_rows = [
            [
                plabel, x["other_cnt"], f"{plabel}可做" if x["is_playable"] else "", x["top8_note"] or "-",
                x["sheet_name"], x["app_code"], x["app_name"], x["package_name"], x["entities"],
                x["freeze_flag"], x["target_status"],
                x.get("latest_reason_cat") or "-", x.get("latest_reason_time") or "-", x.get("latest_reason") or "-",
                x["other_combo"],
                x["vivo"], x["oppo"], x["rongyao"], x["huawei"], x["harmony"], x["xiaomi"],
            ]
            for x in ch["missing_pool"]["items"]
        ]
        write_styled_sheet(wb, f"{plabel}不在架_友商2-3家在架", m_hdr, m_rows, int_cols=(2,))

    if not plat_filter:
        vv_cats = {c["sheet_name"]: c for c in payload["channels"]["vivo"]["missing_pool"]["categories"]}
        ry_cats = {c["sheet_name"]: c for c in payload["channels"]["rongyao"]["missing_pool"]["categories"]}
        vv_pl_sheets = _OPPORTUNITY_CHANNEL_SPECS["vivo"]["playable_sheets"]
        ry_pl_sheets = _OPPORTUNITY_CHANNEL_SPECS["rongyao"]["playable_sheets"]
        all_s = sorted(
            set(vv_cats.keys()) | set(ry_cats.keys()),
            key=lambda s: (
                0 if (s in vv_pl_sheets or s in ry_pl_sheets) else 1,
                -((vv_cats.get(s, {}).get("total", 0)) + (ry_cats.get(s, {}).get("total", 0))),
                s,
            ),
        )
        cm_hdr = [
            "品类", "vivo策略标记", "vivo不在架-友商3家", "vivo不在架-友商2家", "vivo缺口小计",
            "荣耀策略标记", "荣耀不在架-友商3家", "荣耀不在架-友商2家", "荣耀缺口小计",
        ]
        cm_rows = []
        for s in all_s:
            vc = vv_cats.get(s) or {"count_3": 0, "count_2": 0, "total": 0, "top8_note": ""}
            rc = ry_cats.get(s) or {"count_3": 0, "count_2": 0, "total": 0, "top8_note": ""}
            cm_rows.append([
                s,
                vc.get("top8_note") or ("vivo可做" if s in vv_pl_sheets else "-"),
                vc["count_3"], vc["count_2"], vc["total"],
                rc.get("top8_note") or ("荣耀可做" if s in ry_pl_sheets else "-"),
                rc["count_3"], rc["count_2"], rc["total"],
            ])
        vv_mp = payload["channels"]["vivo"]["missing_pool"]
        ry_mp = payload["channels"]["rongyao"]["missing_pool"]
        cm_rows.append([
            "合计", "各渠道独立合计",
            vv_mp["count_3"], vv_mp["count_2"], vv_mp["total"],
            "各渠道独立合计",
            ry_mp["count_3"], ry_mp["count_2"], ry_mp["total"],
        ])
        write_styled_sheet(
            wb,
            "友商2-3家在架品类汇总",
            cm_hdr,
            cm_rows,
            int_cols=(3, 4, 5, 7, 8, 9),
            bold_row_indices={len(cm_rows) - 1},
        )

    xbuf = io.BytesIO()
    wb.save(xbuf)
    stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M")
    if plat_filter == "vivo":
        cn_name = f"vivo可做品类与提审机会_{stamp}.xlsx"
        ascii_name = f"vivo_opportunities_{stamp}.xlsx"
    elif plat_filter == "rongyao":
        cn_name = f"荣耀可做品类与提审机会_{stamp}.xlsx"
        ascii_name = f"rongyao_opportunities_{stamp}.xlsx"
    else:
        cn_name = f"vivo与荣耀分渠道可做品类与提审机会_{stamp}.xlsx"
        ascii_name = f"channel_opportunities_{stamp}.xlsx"
    cn_fname = quote(cn_name)
    return Response(
        content=xbuf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{cn_fname}'},
    )


@router.post("/vivo-mobile-reports/sync")
def sync_vivo_mobile_reports(
    days: int = Query(16, ge=1, le=30),
    _user: dict = Depends(require_permission("apps_edit")),
    conn=Depends(get_db),
):
    """从已启用的 QQ 邮箱提取近 N 天 vivo 免登录移动端审核报告链接并抓取完整驳回明细入库。"""
    return backfill_vivo_mobile_reports_from_imap(conn, days=days, delay_sec=0.2)


class VivoImportLinksReq(BaseModel):
    raw_text: str


class VivoManualReasonReq(BaseModel):
    package_name: str
    app_name: str = ""
    reason_text: str


@router.get("/vivo-expired-reports/by-entity")
def get_vivo_expired_reports_by_entity(
    scope: str = Query("playable", description="playable=IAA vivo可做池 | all=全库未在架vivo"),
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """按主体聚合已超 14 天免登录有效期、含 PC 后台审核报告链接且尚未拿到明文报告的 vivo 应用清单。"""
    scope_norm = (scope or "playable").strip().lower()
    if scope_norm not in ("playable", "all"):
        raise HTTPException(status_code=400, detail="scope 仅支持 playable 或 all")

    mrep_map = _load_vivo_mobile_report_map(conn)

    # 加载主体与 vivo 开发者账号基础元数据（严格脱敏，明文凭证走既有 /api/entities/{eid}/accounts/{aid}/secrets）
    ent_meta: Dict[int, Dict[str, Any]] = {}
    ent_name_to_id: Dict[str, int] = {}
    for r in conn.execute("SELECT id, full_name, short_name FROM entities").fetchall():
        eid = int(r["id"])
        sn = (r["short_name"] or "").strip()
        fn = (r["full_name"] or "").strip()
        ent_meta[eid] = {
            "entity_id": eid,
            "entity_name": sn or fn or f"主体#{eid}",
            "entity_full_name": fn or sn,
            "vivo_account_id": None,
            "phone_masked": "",
            "email_masked": "",
            "account_status": "",
            "login_url": "https://dev.vivo.com.cn/home",
        }
        if sn:
            ent_name_to_id[sn] = eid
        if fn:
            ent_name_to_id[fn] = eid

    for r in conn.execute(
        """
        SELECT id, entity_id, phone, email, account_status, portal_url
        FROM developer_accounts
        WHERE platform = 'vivo'
        ORDER BY id ASC
        """
    ).fetchall():
        eid = int(r["entity_id"])
        if eid in ent_meta and ent_meta[eid]["vivo_account_id"] is None:
            ent_meta[eid]["vivo_account_id"] = int(r["id"])
            ent_meta[eid]["phone_masked"] = mask_phone(r["phone"] or "")
            ent_meta[eid]["email_masked"] = mask_email(r["email"] or "")
            ent_meta[eid]["account_status"] = (r["account_status"] or "").strip()
            purl = (r["portal_url"] or "").strip()
            if purl.startswith("http"):
                ent_meta[eid]["login_url"] = purl

    groups: Dict[str, Dict[str, Any]] = {}

    def _ensure_group(eid: Optional[int], fallback_name: str) -> Dict[str, Any]:
        clean_name = (fallback_name or "-").strip() or "-"
        if not eid and clean_name in ent_name_to_id:
            eid = ent_name_to_id[clean_name]
        gkey = f"id:{eid}" if eid and eid in ent_meta else f"name:{clean_name}"
        if gkey not in groups:
            if eid and eid in ent_meta:
                base = dict(ent_meta[eid])
            else:
                base = {
                    "entity_id": None,
                    "entity_name": clean_name,
                    "entity_full_name": clean_name,
                    "vivo_account_id": None,
                    "phone_masked": "",
                    "email_masked": "",
                    "account_status": "",
                    "login_url": "https://dev.vivo.com.cn/home",
                }
            base["items"] = []
            groups[gkey] = base
        return groups[gkey]

    seen_pkgs: set = set()
    if scope_norm == "playable":
        payload = _build_opportunity_payload(conn)
        for it in payload["channels"]["vivo"]["playable_items"]:
            pc_url = it.get("report_url") or ""
            if it.get("report_is_mobile") or "reviewReport" not in pc_url:
                continue
            pkg = (it.get("package_name") or "").strip()
            mrep = _lookup_vivo_mobile_report(mrep_map, pkg, it.get("app_name") or "", it.get("base_name") or "")
            if mrep and mrep.get("reject_summary"):
                continue
            if pkg and pkg.lower() in seen_pkgs:
                continue
            if pkg:
                seen_pkgs.add(pkg.lower())
            grp = _ensure_group(it.get("entity_id"), it.get("entity") or "-")
            grp["items"].append({
                "listing_id": it.get("listing_id"),
                "app_code": it.get("app_code") or "",
                "app_name": it.get("app_name") or "",
                "package_name": pkg,
                "cat_title": it.get("cat_title") or it.get("sheet_name") or "-",
                "cell_status": it.get("cell_status") or "-",
                "latest_reason_cat": it.get("latest_reason_cat") or "审核未通过(见报告)",
                "latest_reason_time": it.get("latest_reason_time") or "",
                "latest_reason": it.get("latest_reason") or "",
                "pc_report_url": pc_url,
            })
    else:
        rows = conn.execute(
            """
            SELECT a.id, a.sheet_name, a.app_code, a.app_name, a.package_name,
                   a.entity_id, COALESCE(e.short_name, a.raw_company, '-') AS ent_name,
                   a.listing_status, a.reject_reason, a.updated_at
            FROM app_listings a
            LEFT JOIN entities e ON e.id = a.entity_id
            WHERE a.channel = 'vivo'
              AND a.status_group != '已上架'
              AND a.reject_reason LIKE '%reviewReport%'
            ORDER BY a.updated_at DESC, a.id DESC
            """
        ).fetchall()
        need_pkgs = {(r["package_name"] or "").strip().lower() for r in rows if (r["package_name"] or "").strip()}
        need_names = {(r["app_name"] or "").strip().lower() for r in rows if (r["app_name"] or "").strip()}
        em_map = _load_vivo_email_fallback_map(conn, target_pkgs=need_pkgs, target_names=need_names)
        for r in rows:
            pkg = (r["package_name"] or "").strip()
            an = (r["app_name"] or "").strip()
            mrep = _lookup_vivo_mobile_report(mrep_map, pkg, an)
            if mrep and mrep.get("reject_summary"):
                continue
            if pkg and pkg.lower() in seen_pkgs:
                continue
            if pkg:
                seen_pkgs.add(pkg.lower())
            pc_url = _opp_extract_vivo_report_url(r["reject_reason"] or "")
            if not pc_url:
                continue
            em_fb = _lookup_vivo_email_fallback(em_map, pkg, an)
            rsn = (em_fb or {}).get("reason") or "早期审核未通过（已超 14 天免登录报告有效期，需登录后台查看）"
            rtime = (em_fb or {}).get("time") or (r["updated_at"] or "")[:16]
            rcat = _opp_classify_reason(rsn, (em_fb or {}).get("etype") or "审核未通过(报告)")
            grp = _ensure_group(r["entity_id"], r["ent_name"])
            grp["items"].append({
                "listing_id": int(r["id"]),
                "app_code": r["app_code"] or "",
                "app_name": an,
                "package_name": pkg,
                "cat_title": r["sheet_name"] or "-",
                "cell_status": r["listing_status"] or "驳回",
                "latest_reason_cat": rcat,
                "latest_reason_time": rtime,
                "latest_reason": rsn,
                "pc_report_url": pc_url,
            })

    entities_out: List[Dict[str, Any]] = []
    for g in groups.values():
        g["items"].sort(key=lambda x: (x["latest_reason_time"] or "", x["app_code"] or ""), reverse=True)
        g["count"] = len(g["items"])
        if g["count"] > 0:
            entities_out.append(g)
    entities_out.sort(key=lambda x: (-x["count"], x["entity_name"]))

    return {
        "scope": scope_norm,
        "generated_at": _beijing_now(),
        "total_entities": len(entities_out),
        "total_items": sum(g["count"] for g in entities_out),
        "entities": entities_out,
    }


@router.post("/vivo-mobile-reports/import-links")
def import_vivo_mobile_report_links(
    payload: VivoImportLinksReq,
    user: dict = Depends(require_permission("apps_edit")),
    conn=Depends(get_db),
):
    """批量解析用户在 vivo 审核报告页重新复制的免登录分享链接，抓取完整驳回明细与录屏证据并永久入库。"""
    raw_text = (payload.raw_text or "").strip()
    pairs = extract_vivo_mobile_report_urls(raw_text)
    if not pairs:
        raise HTTPException(
            status_code=400,
            detail="未识别到有效的 vivo 免登录审核报告链接（需包含 https://dev.vivo.com.cn/wap/auditReport?code=...）",
        )
    if len(pairs) > 50:
        raise HTTPException(status_code=400, detail="单次最多批量导入 50 条链接，请分批提交")

    now_bj = _beijing_now()
    saved = 0
    expired = 0
    errors = 0
    results: List[Dict[str, Any]] = []
    for token, url in pairs:
        res = cache_vivo_mobile_report(conn, url, email_received_at=now_bj, force=True)
        row = conn.execute(
            "SELECT package_name, app_name, version_name, fetch_status, reject_summary, evidence_urls_json FROM vivo_mobile_audit_reports WHERE token = ?",
            (token,),
        ).fetchone()
        st = (row["fetch_status"] if row else res.get("status")) or "error"
        if st == "ok":
            saved += 1
        elif st == "expired":
            expired += 1
        else:
            errors += 1
        try:
            evs = json.loads((row["evidence_urls_json"] if row else "[]") or "[]")
        except Exception:
            evs = []
        results.append({
            "token": token,
            "mobile_url": url,
            "fetch_status": st,
            "package_name": (row["package_name"] if row else "") or res.get("package_name") or "",
            "app_name": (row["app_name"] if row else "") or res.get("app_name") or "",
            "version_name": (row["version_name"] if row else "") or "",
            "reject_summary": (row["reject_summary"] if row else "") or res.get("reject_summary") or "",
            "evidence_count": len(evs) if isinstance(evs, list) else 0,
            "error": res.get("error") or "",
        })

    write_audit_log(
        conn,
        user["username"],
        "vivo_mobile_report",
        None,
        "批量导入vivo免登录报告链接",
        "import",
        {},
        {"total_urls": len(pairs), "saved": saved, "expired": expired, "errors": errors},
        summary=f"批量粘贴解析 {len(pairs)} 条 vivo 免登录审核报告链接（成功入库 {saved}，已过期 {expired}，异常 {errors}）",
    )
    conn.commit()
    return {
        "ok": True,
        "total_urls": len(pairs),
        "saved": saved,
        "expired": expired,
        "errors": errors,
        "items": results,
    }


@router.post("/vivo-expired-reports/manual-reason")
def save_vivo_manual_audit_reason(
    payload: VivoManualReasonReq,
    user: dict = Depends(require_permission("apps_edit")),
    conn=Depends(get_db),
):
    """手动补录/保存单个超 14 天 vivo 包的审核驳回原因（写入持久化缓存，不会被后续 OpenAPI 占位链接覆盖）。"""
    pkg = (payload.package_name or "").strip()
    reason_text = (payload.reason_text or "").strip()
    if not pkg:
        raise HTTPException(status_code=400, detail="package_name 不能为空")
    if not reason_text:
        raise HTTPException(status_code=400, detail="请填写审核驳回原因内容")

    ensure_vivo_mobile_reports_table(conn)
    token = f"manual:{pkg.lower()}"
    now_iso = utcnow_iso()
    now_bj = _beijing_now()
    app_name = (payload.app_name or "").strip()
    if not app_name:
        r = conn.execute(
            "SELECT app_name FROM app_listings WHERE channel = 'vivo' AND LOWER(package_name) = ? ORDER BY id DESC LIMIT 1",
            (pkg.lower(),),
        ).fetchone()
        if r:
            app_name = (r["app_name"] or "").strip()

    conn.execute(
        """
        INSERT INTO vivo_mobile_audit_reports (
            token, mobile_url, package_name, app_name, version_name, developer_name,
            email_received_at, expire_at, fetch_status, reject_summary,
            reject_details_json, evidence_urls_json, raw_json, fetched_at, created_at, updated_at
        ) VALUES (?, '', ?, ?, '', '', ?, '', 'ok', ?, ?, '[]', '{}', ?, ?, ?)
        ON CONFLICT(token) DO UPDATE SET
            app_name = CASE WHEN excluded.app_name != '' THEN excluded.app_name ELSE vivo_mobile_audit_reports.app_name END,
            email_received_at = excluded.email_received_at,
            fetch_status = 'ok',
            reject_summary = excluded.reject_summary,
            reject_details_json = excluded.reject_details_json,
            fetched_at = excluded.fetched_at,
            updated_at = excluded.updated_at
        """,
        (
            token,
            pkg,
            app_name,
            now_bj,
            reason_text[:1000],
            json.dumps([{"arch": "人工补录", "field": "审核意见", "remark": reason_text[:1000]}], ensure_ascii=False),
            now_iso,
            now_iso,
            now_iso,
        ),
    )
    write_audit_log(
        conn,
        user["username"],
        "vivo_mobile_report",
        None,
        f"{app_name or pkg} ({pkg})",
        "manual_reason",
        {},
        {"package_name": pkg, "reason_text": reason_text[:400]},
        summary=f"手动补录超 14 天 vivo 审核驳回原因：{app_name or pkg}",
    )
    conn.commit()
    return {
        "ok": True,
        "token": token,
        "package_name": pkg,
        "app_name": app_name,
        "reject_summary": reason_text[:1000],
    }


_HM_AI_WORD_RE = re.compile(r"(?<![a-z])ai(?![a-z])", re.I)
_HM_AGENT_WORD_RE = re.compile(r"智能体(?!检|测|验|重|温|感)")

_HARMONY_PLAYABLE_SPECS: List[Dict[str, Any]] = [
    {
        "rank": 1,
        "key": "ai_video",
        "title": "AI视频",
        "sheet_label": "AI视频 / 含AI视频即创",
        "status_tag": "鸿蒙可做",
        "status_tone": "green",
        "note": "匹配 AI视频 品类及名称含独立词 AI + 视频/即创/短片的应用",
    },
    {
        "rank": 2,
        "key": "ai_assistant",
        "title": "AI助手",
        "sheet_label": "AI / AI助手（不含翻译与视频）",
        "status_tag": "鸿蒙可做",
        "status_tone": "green",
        "note": "匹配 AI / AI助手 / 智能体类应用（已排除 AI翻译 与 AI视频 防重复）",
    },
    {
        "rank": 3,
        "key": "ai_translate",
        "title": "AI翻译",
        "sheet_label": "AI翻译 / 含AI翻译应用",
        "status_tag": "鸿蒙可做",
        "status_tone": "green",
        "note": "匹配 AI翻译 品类及名称同时含独立词 AI 与翻译的应用（排除宠物翻译）",
    },
    {
        "rank": 4,
        "key": "translate",
        "title": "翻译",
        "sheet_label": "翻译（通用翻译，不含AI翻译）",
        "status_tag": "鸿蒙可做",
        "status_tone": "green",
        "note": "匹配通用语言翻译类应用（已排除 AI翻译 与宠物翻译，避免重复统计）",
    },
    {
        "rank": 5,
        "key": "watermark_camera",
        "title": "水印相机",
        "sheet_label": "相机 / 水印相机（不含实况）",
        "status_tag": "鸿蒙可做",
        "status_tone": "green",
        "note": "匹配水印打卡相机类应用（已剔除实况 live 图相机 90000）",
    },
]


def _hm_match_cat(cat_key: str, it: Dict[str, Any]) -> bool:
    """鸿蒙 5 个可做品类互斥匹配（使用词边界正则防误杀 mail/Quaik/train）。"""
    s = str(it.get("sheet_name") or "").strip()
    nm = str(it.get("app_name") or "").strip()
    code = str(it.get("app_code") or "").strip()
    has_ai = bool(_HM_AI_WORD_RE.search(nm))

    if cat_key == "ai_video":
        return s == "AI视频" or (has_ai and any(k in nm for k in ("视频", "即创", "短片")))
    if cat_key == "ai_translate":
        if s == "宠物翻译" or "宠物" in nm or "猫狗" in nm:
            return False
        return s == "AI翻译" or (has_ai and "翻译" in nm)
    if cat_key == "ai_assistant":
        if s in ("宠物翻译", "AI视频", "AI翻译"):
            return False
        if _hm_match_cat("ai_video", it) or _hm_match_cat("ai_translate", it):
            return False
        return s in ("AI", "AI助手") or has_ai or bool(_HM_AGENT_WORD_RE.search(nm))
    if cat_key == "translate":
        if s == "宠物翻译" or "宠物" in nm or "猫狗" in nm:
            return False
        if _hm_match_cat("ai_translate", it):
            return False
        return s == "翻译"
    if cat_key == "watermark_camera":
        return s in ("相机", "水印相机") and code != "90000" and "实况live" not in nm.lower()
    return False


def _hm_extract_email_reason(subj: str, body: str) -> Tuple[str, str]:
    b = _opp_clean_text(body)
    s = _opp_clean_text(subj)
    if any(k in s for k in ("审核通过", "已上架", "已发布", "有奖调研", "协议更新", "验证码")):
        return "", ""
    m = re.search(r"(?:审核意见|驳回原因|未通过原因|下架原因|冻结原因|问题详情)[：:]\s*(.+?)(?:\n修改建议|\n如有疑问|\n此邮件|\n温馨提示|$)", b, re.S)
    if m:
        txt = m.group(1).strip()
        if txt:
            etype = "下架/冻结" if ("下架" in s or "冻结" in s) else ("隐私/整改" if "整改" in s or "隐私" in s else "审核驳回")
            return etype, txt[:280]
    if any(k in s for k in ("驳回", "不通过", "未通过", "下架", "整改", "冻结")):
        return "官方通知", (b[:240] if b else s)
    return "", ""


def _load_harmony_reason_index(conn) -> Dict[str, Any]:
    """轻量加载鸿蒙渠道驳回/整改字段及华为(含鸿蒙)官方审核邮件索引。"""
    listing_meta: Dict[str, Dict[str, str]] = {}
    for r in conn.execute(
        """
        SELECT package_name, app_name, reject_reason, rectify_reason, updated_at
        FROM app_listings
        WHERE channel = 'harmony' AND status_group != '已上架'
        """
    ).fetchall():
        pkg = (r["package_name"] or "").strip().lower()
        an = (r["app_name"] or "").strip().lower()
        rej = _opp_clean_text(r["reject_reason"] or "")
        # 剔除审核通过历史留存语
        if rej.startswith("应用审核意见") and "通过" in rej[:25] and "不通过" not in rej[:25] and "存在以下问题" not in rej[:45]:
            rej = ""
        rec = _opp_clean_text(r["rectify_reason"] or "")
        info = {"rej": rej, "rec": rec, "updated_at": (r["updated_at"] or "")[:16]}
        if pkg:
            listing_meta[f"pkg:{pkg}"] = info
        if an:
            listing_meta[f"name:{an}"] = info

    email_detail: Dict[str, Dict[str, str]] = {}
    has_inbox = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_messages'").fetchone())
    if has_inbox:
        rows = conn.execute(
            """
            SELECT received_at, app_name, package_name, subject, body_text
            FROM inbox_messages
            WHERE channel IN ('harmony', 'huawei')
              AND category_label IN ('下架/冻结/整改', '审核/上架结果', '权限审核通知')
              AND subject NOT LIKE '%已发布%'
              AND subject NOT LIKE '%审核通过%'
            ORDER BY received_at DESC, id DESC
            """
        ).fetchall()
        for em in rows:
            pkg = (em["package_name"] or "").strip().lower()
            an = (em["app_name"] or "").strip()
            subj = em["subject"] or ""
            body = em["body_text"] or ""
            if not pkg and body:
                pm = re.search(r"\b(com\.[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+)\b", body[:400])
                if pm:
                    pkg = pm.group(1).lower()
            keys: List[str] = []
            if pkg:
                keys.append(f"pkg:{pkg}")
            if an:
                keys.append(f"name:{an.lower()}")
            if not keys or all(k in email_detail for k in keys):
                continue
            etype, ersn = _hm_extract_email_reason(subj, body)
            if not etype:
                continue
            rec = {"time": (em["received_at"] or "")[:16], "etype": etype, "reason": _opp_strip_urls(ersn)}
            for k in keys:
                if k not in email_detail:
                    email_detail[k] = rec
    return {"listing": listing_meta, "email": email_detail}


def _resolve_harmony_latest_reason(
    reason_idx: Dict[str, Any], cell: Optional[Dict[str, Any]], it: Dict[str, Any]
) -> Dict[str, Any]:
    if cell is None:
        return {
            "latest_reason_cat": "该渠道未建档",
            "latest_reason_type": "未建档",
            "latest_reason_time": "",
            "latest_reason": "鸿蒙渠道尚未创建应用记录，可直接新上提审",
            "report_url": "",
            "report_is_mobile": False,
            "evidence_urls": [],
        }
    pkg = str(it.get("package_name") or "").strip().lower()
    an = str((cell.get("app_name") if cell and cell.get("app_name") else it.get("app_name")) or "").strip()
    base_an = str(it.get("app_name") or "").strip()
    cand_keys: List[str] = []
    if pkg:
        cand_keys.append(f"pkg:{pkg}")
    for nm in (an, base_an):
        if nm:
            nl = nm.lower()
            if f"name:{nl}" not in cand_keys:
                cand_keys.append(f"name:{nl}")

    lm = next((reason_idx["listing"][k] for k in cand_keys if k in reason_idx["listing"]), None)
    em = next((reason_idx["email"][k] for k in cand_keys if k in reason_idx["email"]), None)

    etype = ""
    rtime = ""
    reason = ""
    if lm and lm.get("rec"):
        etype = "整改/下架"
        rtime = lm.get("updated_at") or ""
        reason = _opp_strip_urls(lm["rec"])
    elif lm and lm.get("rej"):
        etype = "鸿蒙审核意见"
        rtime = lm.get("updated_at") or ""
        reason = _opp_strip_urls(lm["rej"])
    elif em:
        etype = em["etype"]
        rtime = em["time"]
        reason = em["reason"]

    reason_short = " ".join(reason.split())
    if len(reason_short) > 180:
        reason_short = reason_short[:180] + "…"
    cat_lbl = _opp_classify_reason(reason_short, etype)
    return {
        "latest_reason_cat": cat_lbl,
        "latest_reason_type": etype or "无记录",
        "latest_reason_time": rtime,
        "latest_reason": reason_short or "暂无鸿蒙驳回或下架原因记录（可能为草稿尚未提审）",
        "report_url": "",
        "report_is_mobile": False,
        "evidence_urls": [],
    }


def _build_harmony_opportunity_payload(conn) -> Dict[str, Any]:
    """实时计算「鸿蒙可做与提审」5 大可做品类（AI视频/AI助手/AI翻译/翻译/水印相机）待提审池与友商缺口（已剔除鸿蒙在架与永久冻结）。"""
    data = list_apps_grouped(
        q="",
        entity_id=None,
        sheet_name="",
        sheet_type="",
        channel="",
        status_group="",
        listing_status="",
        promo_status="",
        has_freeze=False,
        page=1,
        page_size=5000,
        _viewer=None,
        conn=conn,
    )
    items = data.get("items") or []
    reason_idx = _load_harmony_reason_index(conn)

    entities_map = {
        int(r["id"]): {"id": int(r["id"]), "short_name": r["short_name"] or "", "full_name": r["full_name"] or ""}
        for r in conn.execute("SELECT id, full_name, short_name FROM entities").fetchall()
    }
    perm_frozen_ids: set = set()
    perm_frozen_names: set = set()
    temp_frozen_ids: set = set()
    temp_frozen_names: set = set()

    has_ov_tbl = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_channel_status_overrides'").fetchone()
    )
    if has_ov_tbl:
        for r in conn.execute(
            "SELECT entity_id, manual_status FROM entity_channel_status_overrides WHERE platform = 'harmony'"
        ).fetchall():
            if "永久冻结" in str(r["manual_status"] or ""):
                eid = int(r["entity_id"])
                perm_frozen_ids.add(eid)
                e = entities_map.get(eid) or {}
                for nm in (e.get("short_name"), e.get("full_name")):
                    if nm:
                        perm_frozen_names.add(nm.strip())

    for r in conn.execute(
        "SELECT entity_id, account_status FROM developer_accounts WHERE platform = 'harmony'"
    ).fetchall():
        if "冻" in str(r["account_status"] or ""):
            eid = int(r["entity_id"])
            if eid not in perm_frozen_ids:
                temp_frozen_ids.add(eid)
                e = entities_map.get(eid) or {}
                for nm in (e.get("short_name"), e.get("full_name")):
                    if nm:
                        temp_frozen_names.add(nm.strip())

    def _hm_freeze_flag(cell: Optional[Dict[str, Any]], it: Dict[str, Any]) -> str:
        if cell:
            st_txt = f"{cell.get('display_status') or ''} {cell.get('listing_status') or ''}"
            if "永久冻结" in st_txt:
                return "永久冻结"
        cand_names: List[str] = []
        if cell:
            for k in ("entity_short", "entity_full"):
                if cell.get(k):
                    cand_names.append(str(cell[k]).strip())
        if not cand_names:
            cand_names = [str(x).strip() for x in (it.get("entities") or []) if str(x).strip()]
        if not cand_names:
            return "正常"
        if all(nm in perm_frozen_names for nm in cand_names):
            return "永久冻结"
        if any(nm in perm_frozen_names for nm in cand_names):
            return "含永久冻结主体(多主体)"
        if all(nm in temp_frozen_names for nm in cand_names):
            return "已冻结(非永久)"
        if any(nm in temp_frozen_names for nm in cand_names):
            return "含已冻结主体"
        return "正常"

    freeze_entities = {
        "perm_frozen": [
            {
                "entity_id": eid,
                "short_name": (entities_map.get(eid) or {}).get("short_name") or (entities_map.get(eid) or {}).get("full_name") or str(eid),
                "full_name": (entities_map.get(eid) or {}).get("full_name") or "",
            }
            for eid in sorted(perm_frozen_ids)
        ],
        "temp_frozen": [
            {
                "entity_id": eid,
                "short_name": (entities_map.get(eid) or {}).get("short_name") or (entities_map.get(eid) or {}).get("full_name") or str(eid),
                "full_name": (entities_map.get(eid) or {}).get("full_name") or "",
            }
            for eid in sorted(temp_frozen_ids)
        ],
    }

    playable_summary: List[Dict[str, Any]] = []
    playable_items: List[Dict[str, Any]] = []

    for spec in _HARMONY_PLAYABLE_SPECS:
        matched = [it for it in items if _hm_match_cat(spec["key"], it)]
        perm_cnt = 0
        un_exist_cnt = 0
        un_new_cnt = 0
        un_temp_cnt = 0

        for it in matched:
            cm = it.get("channels") or {}
            cell = cm.get("harmony")
            # 已在鸿蒙在架的包，不再纳入待提审统计与列表
            if _opp_is_online(cell):
                continue
            fflag = _hm_freeze_flag(cell, it)
            if fflag == "永久冻结":
                perm_cnt += 1
                continue
            if cell is not None:
                bucket = "unlisted_existing"
                bucket_label = "未上架（已有记录）"
                un_exist_cnt += 1
            else:
                bucket = "unlisted_new"
                bucket_label = "未上架（该渠道未建档）"
                un_new_cnt += 1
            if "已冻结" in fflag:
                un_temp_cnt += 1

            diff_names = "；".join(
                f"{d.get('app_name', '')}({d.get('channel_text', '')})"
                for d in (it.get("diff_channel_names") or [])
                if d.get("app_name")
            )
            ch_app_name = (cell.get("app_name") if cell and cell.get("app_name") else it.get("app_name")) or "-"
            rinfo = _resolve_harmony_latest_reason(reason_idx, cell, it)
            playable_items.append({
                "cat_key": spec["key"],
                "rank": spec["rank"],
                "cat_title": spec["title"],
                "status_tag": spec["status_tag"],
                "platform": "harmony",
                "plat_label": "鸿蒙",
                "bucket": bucket,
                "bucket_label": bucket_label,
                "app_code": it.get("app_code") or "",
                "app_name": ch_app_name,
                "base_name": it.get("app_name") or "",
                "diff_names": diff_names,
                "package_name": it.get("package_name") or "",
                "sheet_name": it.get("sheet_name") or "",
                "entity": (cell.get("entity_short") if cell and cell.get("entity_short") else " / ".join(it.get("entities") or [])) or "-",
                "freeze_flag": fflag,
                "cell_status": _format_app_channel_cell(cell) if cell else "未上架（该渠道未建档）",
                "harmony": _format_app_channel_cell(cm.get("harmony")) or "-",
                "huawei": _format_app_channel_cell(cm.get("huawei")) or "-",
                "vivo": _format_app_channel_cell(cm.get("vivo")) or "-",
                "oppo": _format_app_channel_cell(cm.get("oppo")) or "-",
                "rongyao": _format_app_channel_cell(cm.get("rongyao")) or "-",
                "xiaomi": _format_app_channel_cell(cm.get("xiaomi")) or "-",
                **rinfo,
            })

        un_tot = un_exist_cnt + un_new_cnt
        playable_summary.append({
            "rank": spec["rank"],
            "cat_key": spec["key"],
            "cat_title": spec["title"],
            "sheet_label": spec["sheet_label"],
            "status_tag": spec["status_tag"],
            "status_tone": spec["status_tone"],
            "note": spec["note"],
            "total_cat": perm_cnt + un_tot,
            "perm_frozen": perm_cnt,
            "unlisted_total": un_tot,
            "unlisted_existing": un_exist_cnt,
            "unlisted_new": un_new_cnt,
            "unlisted_temp_frozen": un_temp_cnt,
        })

    playable_totals = {
        "total_cat": sum(s["total_cat"] for s in playable_summary),
        "perm_frozen": sum(s["perm_frozen"] for s in playable_summary),
        "unlisted_total": sum(s["unlisted_total"] for s in playable_summary),
        "unlisted_existing": sum(s["unlisted_existing"] for s in playable_summary),
        "unlisted_new": sum(s["unlisted_new"] for s in playable_summary),
        "unlisted_temp_frozen": sum(s["unlisted_temp_frozen"] for s in playable_summary),
    }

    return {
        "generated_at": _beijing_now(),
        "platform": "harmony",
        "label": "鸿蒙",
        "channel_rule": "鸿蒙可做 5 大聚焦品类：AI视频、AI助手、AI翻译、翻译（不含宠物翻译）、水印相机（不含实况 live 图）。不设友商在架限制，已自动剔除鸿蒙已在架包与永久冻结主体。",
        "playable_count": len(_HARMONY_PLAYABLE_SPECS),
        "playable_names": [s["title"] for s in _HARMONY_PLAYABLE_SPECS],
        "playable_summary": playable_summary,
        "playable_totals": playable_totals,
        "playable_items": playable_items,
        "freeze_entities": freeze_entities,
    }


@router.get("/harmony-opportunity-overview")
def get_harmony_opportunity_overview(
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """返回「鸿蒙可做与提审」实时聚合数据（AI视频/AI助手/AI翻译/翻译/水印相机待提审池，不含友商在架规则）。"""
    return _build_harmony_opportunity_payload(conn)


@router.get("/harmony-opportunity-export")
def export_harmony_opportunity_xlsx(
    _viewer=Depends(require_view_permission("apps_view")),
    conn=Depends(get_db),
):
    """导出「鸿蒙可做与提审」2-Sheet Excel 表格（不含友商在架规则）。"""
    p = _build_harmony_opportunity_payload(conn)
    wb = openpyxl.Workbook()

    s1_hdr = [
        "序号", "鸿蒙可做品类", "库内匹配口径", "说明",
        "未在架候选总数", "永久冻结排除", "待提审可用(非永冻)",
        "未上架-已有记录", "未上架-该渠道未建档", "含已冻结主体(非永久)",
    ]
    s1_rows = [
        [
            f"#{s['rank']}", s["cat_title"], s["sheet_label"], s["note"],
            s["total_cat"], s["perm_frozen"], s["unlisted_total"],
            s["unlisted_existing"], s["unlisted_new"], s["unlisted_temp_frozen"],
        ]
        for s in p["playable_summary"]
    ]
    pt = p["playable_totals"]
    s1_rows.append([
        "合计", "鸿蒙可做 5 类待提审小计", " / ".join(p["playable_names"]), "已自动剔除鸿蒙已在架包与永久冻结主体",
        pt["total_cat"], pt["perm_frozen"], pt["unlisted_total"],
        pt["unlisted_existing"], pt["unlisted_new"], pt["unlisted_temp_frozen"],
    ])
    write_styled_sheet(wb, "鸿蒙可做品类待提审总览", s1_hdr, s1_rows, int_cols=tuple(range(5, 11)), bold_row_indices={len(s1_rows) - 1}, use_active=True)

    p_hdr = [
        "鸿蒙可做品类", "待提审分组",
        "AppCode", "App名称", "包名", "归属主体", "主体冻结状态", "鸿蒙当前状态",
        "最新原因大类", "最新原因时间", "最新官方原因",
        "华为", "vivo", "OPPO", "荣耀", "小米",
    ]
    bucket_rank = {"unlisted_existing": 0, "unlisted_new": 1}
    p_items = sorted(p["playable_items"], key=lambda x: (bucket_rank.get(x["bucket"], 9), x["rank"], x["app_code"]))
    p_rows = [
        [
            x["cat_title"], x["bucket_label"],
            x["app_code"], x["app_name"], x["package_name"], x["entity"], x["freeze_flag"], x["cell_status"],
            x.get("latest_reason_cat") or "-", x.get("latest_reason_time") or "-", x.get("latest_reason") or "-",
            x["huawei"], x["vivo"], x["oppo"], x["rongyao"], x["xiaomi"],
        ]
        for x in p_items
    ]
    write_styled_sheet(wb, "鸿蒙可做待提审明细", p_hdr, p_rows)

    xbuf = io.BytesIO()
    wb.save(xbuf)
    stamp = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M")
    cn_fname = quote(f"鸿蒙可做与提审机会_{stamp}.xlsx")
    return Response(
        content=xbuf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="harmony_opportunities_{stamp}.xlsx"; filename*=UTF-8\'\'{cn_fname}'},
    )


@router.get("/{app_id}")
def get_app_detail(app_id: int, _viewer=Depends(require_view_permission("apps_view")), conn=Depends(get_db)):
    row = conn.execute(
        """
        SELECT a.*, COALESCE(e.short_name, a.raw_company) AS entity_short, COALESCE(e.full_name, a.raw_company) AS entity_full
        FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
        WHERE a.id = ?
        """,
        (app_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="App 上架记录不存在")
    vivo_mrep_map = _load_vivo_mobile_report_map(conn)
    vivo_email_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _enrich_vivo_report(rec_dict: Dict[str, Any]) -> None:
        rec_dict["mobile_report_url"] = ""
        rec_dict["pc_report_url"] = ""
        rec_dict["evidence_urls"] = []
        if rec_dict.get("channel") != "vivo":
            return
        raw_rej = (rec_dict.get("reject_reason") or "").strip()
        rec_dict["pc_report_url"] = _opp_extract_vivo_report_url(raw_rej)
        pkg = (rec_dict.get("package_name") or "").strip()
        an = (rec_dict.get("app_name") or "").strip()
        mrep = _lookup_vivo_mobile_report(vivo_mrep_map, pkg, an)
        if mrep:
            rec_dict["mobile_report_url"] = mrep.get("mobile_url") or ""
            rec_dict["evidence_urls"] = mrep.get("evidence_urls") or []
        is_placeholder = (
            not raw_rej
            or "reviewReport" in raw_rej
            or "详情请到审核报告" in raw_rej
            or ("录屏" in raw_rej and "不通过" not in raw_rej)
        )
        if is_placeholder and mrep and mrep.get("reject_summary"):
            rec_dict["reject_reason"] = mrep["reject_summary"]
        elif is_placeholder and (
            raw_rej
            or "驳回" in (rec_dict.get("listing_status") or "")
            or "不通过" in (rec_dict.get("listing_status") or "")
        ):
            cache_k = (pkg.lower(), an.lower())
            if cache_k not in vivo_email_cache:
                t_pkgs = {pkg.lower()} if pkg else set()
                t_names = {an.lower(), an.lower().split("-")[0].strip()} if an else set()
                vivo_email_cache[cache_k] = _load_vivo_email_fallback_map(conn, target_pkgs=t_pkgs, target_names=t_names)
            em_fb = _lookup_vivo_email_fallback(vivo_email_cache[cache_k], pkg, an)
            if em_fb and em_fb.get("reason"):
                rec_dict["reject_reason"] = em_fb["reason"]

    item = dict(row)
    item["channel_label"] = PLATFORM_LABELS.get(item["channel"], item["channel"])
    item.update(_resolve_status_display(item))
    item["extra"] = json.loads(item.pop("extra_json", "{}") or "{}")
    _enrich_vivo_report(item)

    # 同组全部渠道完整记录（与 /api/apps/grouped 分组键一致）
    gk = _compute_group_key(item)
    group_rows = conn.execute(
        f"""
        SELECT a.*, COALESCE(e.short_name, a.raw_company) AS entity_short, COALESCE(e.full_name, a.raw_company) AS entity_full
        FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
        WHERE ({GROUP_KEY_EXPR}) = ?
        ORDER BY a.id ASC
        """,
        (gk,),
    ).fetchall()
    group_channels = []
    group_ids = []
    for gr in group_rows:
        gd = dict(gr)
        gd["channel_label"] = PLATFORM_LABELS.get(gd["channel"], gd["channel"])
        gd.update(_resolve_status_display(gd))
        try:
            gd["extra"] = json.loads(gd.pop("extra_json", "{}") or "{}")
        except Exception:
            gd["extra"] = {}
        _enrich_vivo_report(gd)
        group_channels.append(gd)
        group_ids.append(gd["id"])

    # 同包名跨品类关联对比
    siblings = []
    if item["package_name"]:
        siblings = [
            dict(r)
            for r in conn.execute(
                """
                SELECT a.id, a.sheet_name, a.app_name, a.channel, a.listing_status, a.status_group,
                       a.online_version_name, a.freeze_until, COALESCE(e.short_name, a.raw_company) AS entity_short
                FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                WHERE a.package_name = ?
                ORDER BY a.id ASC
                """,
                (item["package_name"],),
            ).fetchall()
        ]
    elif item["app_name"]:
        siblings = [
            dict(r)
            for r in conn.execute(
                """
                SELECT a.id, a.sheet_name, a.app_name, a.channel, a.listing_status, a.status_group,
                       a.online_version_name, a.freeze_until, COALESCE(e.short_name, a.raw_company) AS entity_short
                FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                WHERE a.app_name = ? AND a.sheet_name = ?
                ORDER BY a.id ASC
                """,
                (item["app_name"], item["sheet_name"]),
            ).fetchall()
        ]

    rects = []
    if item["package_name"]:
        rects = [
            {**dict(r), "channel_label": PLATFORM_LABELS.get(r["channel"], r["channel"])}
            for r in conn.execute(
                "SELECT * FROM rectification_records WHERE package_name = ? ORDER BY id DESC LIMIT 30",
                (item["package_name"],),
            ).fetchall()
        ]
    elif item["app_name"]:
        rects = [
            {**dict(r), "channel_label": PLATFORM_LABELS.get(r["channel"], r["channel"])}
            for r in conn.execute(
                "SELECT * FROM rectification_records WHERE app_name = ? ORDER BY id DESC LIMIT 30",
                (item["app_name"],),
            ).fetchall()
        ]

    audits = []
    if group_ids:
        ph = ",".join("?" for _ in group_ids)
        audits = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM audit_logs WHERE target_type = 'app_listing' AND target_id IN ({ph}) ORDER BY id DESC LIMIT 30",
                group_ids,
            ).fetchall()
        ]
    return {
        "item": item,
        "group_channels": group_channels,
        "siblings": siblings,
        "rectifications": rects,
        "audits": audits,
    }


@router.patch("/{app_id}/app-code")
def update_app_code(app_id: int, payload: AppCodePatchReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    """原位修改 AppCode：可同步更新同一 App 组下全部渠道记录，或仅修改当前明细行。"""
    admin = user["username"]
    row = conn.execute("SELECT * FROM app_listings WHERE id = ?", (app_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="App 上架记录不存在")
    new_code = (payload.app_code or "").strip()
    if payload.sync_group:
        gk = _compute_group_key(row)
        targets = conn.execute(
            f"SELECT a.id, a.app_code, a.app_name, a.channel, a.sheet_name FROM app_listings a WHERE ({GROUP_KEY_EXPR}) = ?",
            (gk,),
        ).fetchall()
    else:
        targets = [row]

    now = utcnow_iso()
    changed_ids: List[int] = []
    for t in targets:
        if t["app_code"] == new_code:
            continue
        conn.execute("UPDATE app_listings SET app_code = ?, updated_at = ? WHERE id = ?", (new_code, now, t["id"]))
        changed_ids.append(t["id"])

    if changed_ids:
        old_code = row["app_code"]
        write_audit_log(
            conn, admin, "app_listing", app_id,
            f"[{row['sheet_name']}] {row['app_name']}",
            "update_app_code", {"app_code": old_code}, {"app_code": new_code},
            summary=f"原位修改 AppCode：{old_code or '(空)'} -> {new_code or '(空)'}（同步 {len(changed_ids)} 条渠道记录）",
        )
    conn.commit()
    return {"ok": True, "id": app_id, "app_code": new_code, "updated": len(changed_ids)}


@router.post("")
def create_app_listing(payload: AppCreateReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    ch, _ = normalize_channel(payload.channel)
    if not payload.app_name.strip() or not ch:
        raise HTTPException(status_code=400, detail="App名称和渠道不能为空")
    raw_comp = payload.raw_company.strip()
    if payload.entity_id and not raw_comp:
        ent = conn.execute("SELECT short_name, full_name FROM entities WHERE id = ?", (payload.entity_id,)).fetchone()
        if ent:
            raw_comp = ent["short_name"] or ent["full_name"]
    status_group = normalize_listing_status_group(payload.listing_status)
    now = utcnow_iso()
    row_key = f"manual|{uuid.uuid4().hex[:16]}"
    cur = conn.execute(
        """
        INSERT INTO app_listings (
            sheet_name, sheet_type, app_code, app_name, app_id, raw_company, entity_id,
            package_name, channel, online_version_name, online_version_code,
            promo_status, listing_status, status_group, update_version_name,
            update_version_code, reject_reason, rectify_reason, freeze_until,
            short_desc, app_intro, source_row_key, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.sheet_name.strip() or "手动新增",
            payload.sheet_type.strip() or "商店",
            payload.app_code.strip(),
            payload.app_name.strip(),
            payload.app_id.strip(),
            raw_comp,
            payload.entity_id,
            payload.package_name.strip(),
            ch,
            payload.online_version_name.strip(),
            payload.online_version_code.strip(),
            payload.promo_status.strip(),
            payload.listing_status.strip(),
            status_group,
            payload.update_version_name.strip(),
            payload.update_version_code.strip(),
            payload.reject_reason,
            payload.rectify_reason,
            payload.freeze_until.strip(),
            payload.short_desc,
            payload.app_intro,
            row_key,
            now,
            now,
        ),
    )
    new_id = cur.lastrowid
    write_audit_log(
        conn, admin, "app_listing", new_id,
        f"[{payload.sheet_name}] {payload.app_name} ({ch})",
        "create", {}, payload.model_dump(),
        summary=f"新增 App 记录：{payload.app_name} ({ch}) [{payload.listing_status}]",
    )
    conn.commit()
    return {"id": new_id, "status_group": status_group}


@router.patch("/{app_id}")
def update_app_listing(app_id: int, payload: AppPatchReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    row = conn.execute("SELECT * FROM app_listings WHERE id = ?", (app_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="App 上架记录不存在")
    old = dict(row)
    updates: Dict[str, Any] = {}
    data = payload.model_dump(exclude_unset=True)

    for k in (
        "app_name", "app_code", "app_id", "entity_id", "package_name",
        "promo_status", "online_version_name", "online_version_code",
        "update_version_name", "update_version_code", "submit_time",
        "reject_reason", "rectify_reason", "freeze_until", "short_desc",
    ):
        if k in data:
            updates[k] = data[k]
    if "channel" in data and data["channel"] is not None:
        ch, _ = normalize_channel(data["channel"])
        updates["channel"] = ch
    if "listing_status" in data and data["listing_status"] is not None:
        st = data["listing_status"].strip()
        updates["listing_status"] = st
        updates["status_group"] = normalize_listing_status_group(st)
        mv_extra = _extra_with_manual_verify(old["extra_json"], st)
        if mv_extra is not None:
            updates["extra_json"] = mv_extra
    if "entity_id" in data and data["entity_id"]:
        ent = conn.execute("SELECT short_name, full_name FROM entities WHERE id = ?", (data["entity_id"],)).fetchone()
        if ent:
            updates["raw_company"] = ent["short_name"] or ent["full_name"]

    if not updates:
        return {"id": app_id, "status_group": old["status_group"], "listing_status": old["listing_status"]}

    updates["updated_at"] = utcnow_iso()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE app_listings SET {set_clause} WHERE id = ?",
        list(updates.values()) + [app_id],
    )
    before_diff = {k: old.get(k) for k in updates if k != "updated_at"}
    after_diff = {k: updates[k] for k in updates if k != "updated_at"}
    write_audit_log(
        conn, admin, "app_listing", app_id,
        f"[{old['sheet_name']}] {updates.get('app_name', old['app_name'])} ({updates.get('channel', old['channel'])})",
        "update", before_diff, after_diff,
        summary=f"更新状态 {old['listing_status'] or '(空)'} -> {updates.get('listing_status', old['listing_status']) or '(空)'}",
    )
    conn.commit()
    return {
        "id": app_id,
        "listing_status": updates.get("listing_status", old["listing_status"]),
        "status_group": updates.get("status_group", old["status_group"]),
        "promo_status": updates.get("promo_status", old["promo_status"]),
    }


@router.post("/batch-update")
def batch_update_apps(payload: BatchUpdateReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    if not payload.ids:
        raise HTTPException(status_code=400, detail="请至少选择一条 App 记录")
    now = utcnow_iso()
    updated = 0
    for aid in payload.ids[:200]:
        row = conn.execute("SELECT * FROM app_listings WHERE id = ?", (aid,)).fetchone()
        if not row:
            continue
        updates: Dict[str, Any] = {"updated_at": now}
        if payload.listing_status is not None:
            st = payload.listing_status.strip()
            updates["listing_status"] = st
            updates["status_group"] = normalize_listing_status_group(st)
            mv_extra = _extra_with_manual_verify(row["extra_json"], st)
            if mv_extra is not None:
                updates["extra_json"] = mv_extra
        if payload.promo_status is not None:
            updates["promo_status"] = payload.promo_status.strip()
        if payload.freeze_until is not None:
            updates["freeze_until"] = payload.freeze_until.strip()
        if payload.rectify_reason is not None:
            updates["rectify_reason"] = payload.rectify_reason
        if payload.reject_reason is not None:
            updates["reject_reason"] = payload.reject_reason
        if len(updates) <= 1:
            continue
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE app_listings SET {set_clause} WHERE id = ?", list(updates.values()) + [aid])
        updated += 1

    write_audit_log(
        conn, admin, "app_listing", None, f"批量修改 {updated} 条 App",
        "batch_update", {"count": len(payload.ids)}, payload.model_dump(),
        summary=f"批量修改 {updated} 条 App（目标状态：{payload.listing_status or '未改'}）",
    )
    conn.commit()
    return {"ok": True, "updated": updated}


@router.post("/reconcile-verification")
def reconcile_verification(user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    """邮箱已完全独立隔离，不再执行邮件交叉验证（保留兼容端点）。"""
    return {"ok": True, "disabled": True, "message": "邮箱已完全独立隔离，不再执行邮件交叉验证"}


@router.delete("/{app_id}")
def delete_app_listing(app_id: int, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    row = conn.execute("SELECT * FROM app_listings WHERE id = ?", (app_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="App 上架记录不存在")
    conn.execute("DELETE FROM app_listings WHERE id = ?", (app_id,))
    write_audit_log(
        conn, admin, "app_listing", app_id,
        f"[{row['sheet_name']}] {row['app_name']} ({row['channel']})",
        "delete", dict(row), {}, summary=f"删除 App 记录 {row['app_name']}",
    )
    conn.commit()
    return {"ok": True}
