# -*- coding: utf-8 -*-
"""开放平台主体状态计算与 APP 渠道「开放平台 × 邮件」交叉验证引擎。"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from backend.config import PLATFORM_LABELS
from backend.db import load_entity_channel_overrides, recompute_entity_status
from backend.services.email_parser import (
    _detect_status,
    _extract_app_name_candidates,
    _is_noise_app_name,
)
from backend.services.oppo_sync import map_snapshot_to_listing_status
from backend.services.status_normalizer import normalize_listing_status_group

# 主体综合状态与渠道矩阵固定展示的 5 大平台
ENTITY_PLATFORMS = ("oppo", "vivo", "rongyao", "huawei", "xiaomi")
# 开放平台 session_status 中被视为「真实账号状态」的取值
OPEN_PLATFORM_STATUSES = ("正常", "账号风控受限", "异常", "已冻结", "已停用", "未认证")
# 开放平台快照中视为「真实数据」的 session_status（无凭证/未同步过时不采信）
_RISK_STATUSES = ("账号风控受限", "异常")


def _has_api_credentials(row: Dict[str, Any]) -> bool:
    return bool((row.get("client_id") or "").strip() and (row.get("client_secret_enc") or "").strip())


def _channel_info_from_api(api_row: Optional[Dict[str, Any]], dev_acc: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """单平台账号状态：基于开放平台 API 数据，预留人工自定义与锁定覆盖字段。"""
    info: Dict[str, Any] = {
        "account_status": "未接入API",
        "raw_api_status": "",
        "source": "",
        "detail": "",
        "freeze_until": "",
        "is_manual_override": False,
        "manual_status": "",
        "manual_locked": False,
        "manual_note": "",
        "manual_updated_by": "",
        "manual_updated_at": "",
        "api_total_apps": 0,
        "api_online_apps": 0,
        "api_reviewing_apps": 0,
        "api_rejected_apps": 0,
        "api_frozen_apps": 0,
        "api_offline_apps": 0,
        "last_sync_at": "",
        "has_credentials": False,
    }
    if not api_row:
        return info

    has_creds = _has_api_credentials(api_row)
    sync_at = (api_row.get("last_sync_at") or "").strip()
    api_st = (api_row.get("session_status") or "").strip()
    is_api_active = (api_st in OPEN_PLATFORM_STATUSES) and (has_creds or bool(sync_at) or (api_st in _RISK_STATUSES))
    if not is_api_active and not (has_creds or bool(sync_at)):
        return info

    eff_st = api_st if api_st in OPEN_PLATFORM_STATUSES else (api_st or "待同步")
    info["account_status"] = eff_st
    info["raw_api_status"] = eff_st
    info["source"] = "open_platform"
    info["has_credentials"] = has_creds
    info["api_total_apps"] = int(api_row.get("total_apps") or 0)
    info["api_online_apps"] = int(api_row.get("online_apps") or 0)
    info["api_reviewing_apps"] = int(api_row.get("reviewing_apps") or 0)
    info["api_rejected_apps"] = int(api_row.get("rejected_apps") or 0)
    info["api_frozen_apps"] = int(api_row.get("frozen_apps") or 0)
    info["api_offline_apps"] = int(api_row.get("offline_apps") or 0)
    info["last_sync_at"] = sync_at
    info["detail"] = (
        (api_row.get("last_error") or "").strip()
        or (api_row.get("last_sync_summary") or "").strip()
        or f"开放平台状态：{eff_st}"
    )
    return info


def get_effective_entity_statuses(conn) -> Dict[str, Any]:
    """综合开放平台 API 配置快照与人工自定义/锁定覆盖计算主体 × 渠道账号状态与主体综合状态。"""
    entities = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM entities").fetchall()}

    oppo_accounts: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM oppo_sync_accounts").fetchall():
        oppo_accounts[r["entity_id"]] = dict(r)

    channel_apis: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for r in conn.execute("SELECT * FROM entity_channel_apis").fetchall():
        channel_apis.setdefault(r["entity_id"], {})[r["platform"]] = dict(r)

    overrides = load_entity_channel_overrides(conn)

    snap_entities = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT entity_id FROM oppo_app_snapshots UNION SELECT DISTINCT entity_id FROM channel_app_snapshots"
        ).fetchall()
        if r[0] is not None
    }

    result_entities: Dict[int, Dict[str, Any]] = {}
    entity_status_counts: Dict[str, int] = {}
    account_status_counts: Dict[str, int] = {}

    for eid, ent in entities.items():
        oppo_row = oppo_accounts.get(eid)
        api_map = channel_apis.get(eid, {})
        channels: Dict[str, Dict[str, Any]] = {}

        for plat in ENTITY_PLATFORMS:
            api_row = oppo_row if plat == "oppo" else api_map.get(plat)
            if plat == "oppo" and not api_row:
                api_row = api_map.get("oppo")
            ch_info = _channel_info_from_api(api_row)

            ov = overrides.get((eid, plat))
            ov_status = (ov.get("manual_status") or "").strip() if ov else ""
            if ov and ov_status:
                locked = bool(int(ov.get("manual_locked") or 0) == 1)
                freeze_until = (ov.get("freeze_until") or "").strip()
                note = (ov.get("manual_note") or "").strip()
                prefix = "人工锁定" if locked else "人工自定义"
                detail_parts = [f"{prefix}：{ov_status}"]
                if freeze_until:
                    detail_parts.append(f"冻结至 {freeze_until}")
                if note:
                    detail_parts.append(note)
                if ch_info["raw_api_status"] and ch_info["raw_api_status"] != ov_status:
                    detail_parts.append(f"原 API：{ch_info['raw_api_status']}")
                ch_info.update({
                    "account_status": ov_status,
                    "source": "manual_override",
                    "freeze_until": freeze_until,
                    "is_manual_override": True,
                    "manual_status": ov_status,
                    "manual_locked": locked,
                    "manual_note": note,
                    "manual_updated_by": (ov.get("updated_by") or "").strip(),
                    "manual_updated_at": (ov.get("updated_at") or "").strip(),
                    "detail": " · ".join(detail_parts),
                })

            channels[plat] = ch_info
        channels["harmony"] = dict(channels.get("huawei") or _channel_info_from_api(None))

        api_sts = [
            channels[p]["account_status"]
            for p in ENTITY_PLATFORMS
            if channels[p]["source"] in ("open_platform", "manual_override")
        ]
        # 纳入已配开放平台 API 或存在人工渠道自定义状态的主体
        if not api_sts and eid not in snap_entities:
            continue

        if not api_sts:
            eff_status = "待完善"
        elif any(any(k in s for k in ("冻结", "封禁", "拉黑")) for s in api_sts):
            eff_status = "冻结预警"
        elif any(
            s in ("账号风控受限", "异常", "已停用", "无法登录", "已注销")
            or any(k in s for k in ("无法登录", "异常", "停用"))
            for s in api_sts
        ):
            eff_status = "部分异常"
        elif any(s in ("未认证", "待完善", "待核实", "待验证", "待同步") for s in api_sts):
            eff_status = "待完善"
        elif all(s == "正常" for s in api_sts):
            eff_status = "正常"
        else:
            eff_status = "待完善"

        result_entities[eid] = {"entity_status": eff_status, "channels": channels}
        entity_status_counts[eff_status] = entity_status_counts.get(eff_status, 0) + 1
        for p in ENTITY_PLATFORMS:
            if channels[p]["source"] in ("open_platform", "manual_override"):
                st = channels[p]["account_status"]
                account_status_counts[st] = account_status_counts.get(st, 0) + 1

    return {
        "entities": result_entities,
        "entity_status_counts": entity_status_counts,
        "account_status_counts": account_status_counts,
    }


def canonical_verify_group(status_text: Any) -> str:
    """将开放平台状态与邮件状态归一到可对比的分组。"""
    s = str(status_text or "").strip()
    if not s or "权限审核可忽略" in s or "可忽略" in s:
        return ""
    if any(k in s for k in ("冻结", "拉黑", "L3", "L4", "永久下架", "封禁")):
        return "冻结拉黑"
    if "已解冻" in s:
        return "已解冻"
    if s.startswith("已上架") or s in ("上架", "在架", "已发布", "发布成功", "上线"):
        return "已上架"
    if any(k in s for k in ("不通过", "未通过", "驳回", "拒绝")):
        return "驳回"
    if "整改" in s:
        return "需整改"
    if any(k in s for k in ("下架", "下线", "停架", "退市")):
        return "已下架"
    if any(k in s for k in ("审核中", "待审核", "机审", "复审")):
        return "审核中"
    if any(k in s for k in ("未上架", "未发布", "草稿", "待上架")):
        return "未上架"
    return "其他"


def _snapshot_time(row: Dict[str, Any]) -> str:
    return (row.get("operation_time") or row.get("synced_at") or "").strip()


def sync_app_cross_verification(
    conn,
    entity_id: Optional[int] = None,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """邮箱已与核心台账完全隔离，不再执行开放平台×邮件交叉验证（保留空操作接口以兼容旧调用）。"""
    return {
        "checked": 0,
        "conflict": 0,
        "matched": 0,
        "platform_only": 0,
        "email_only": 0,
        "updated": 0,
        "disabled": True,
    }


def _utcnow() -> str:
    from backend.security import utcnow_iso

    return utcnow_iso()


_FREEZE_DATE_RE = re.compile(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})")


def _extract_freeze_date(text: str) -> str:
    if not text or not any(k in text for k in ("冻结", "封禁", "拉黑", "解冻", "截止")):
        return ""
    m = _FREEZE_DATE_RE.search(text)
    if not m:
        return ""
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def _build_listing_indexes(conn) -> Tuple[set, set, set, set, Dict[int, str]]:
    """构建已有台账去重索引与 entity_id->short_name 映射。"""
    ent_names = {
        r["id"]: (r["short_name"] or r["full_name"] or "")
        for r in conn.execute("SELECT id, short_name, full_name FROM entities").fetchall()
    }
    by_eid_pkg, by_eid_name, by_ch_pkg, by_ch_name = set(), set(), set(), set()
    for r in conn.execute("SELECT entity_id, channel, package_name, app_name FROM app_listings").fetchall():
        ch = (r["channel"] or "").strip()
        eid = r["entity_id"]
        pkg = (r["package_name"] or "").strip()
        nm = (r["app_name"] or "").strip()
        if pkg:
            by_eid_pkg.add((eid, ch, pkg))
            by_ch_pkg.add((ch, pkg))
        if nm:
            by_eid_name.add((eid, ch, nm))
            by_ch_name.add((ch, nm))
    return by_eid_pkg, by_eid_name, by_ch_pkg, by_ch_name, ent_names


def _purge_excel_orphans_and_legacy(conn) -> int:
    """删除无任何开放平台 API 配置/快照的主体，并清空旧台账、整改表与同步变更队列表。"""
    orphans = conn.execute(
        """
        SELECT id FROM entities e
        WHERE NOT EXISTS (SELECT 1 FROM oppo_sync_accounts o WHERE o.entity_id = e.id AND (o.client_id != '' OR o.last_sync_at != ''))
          AND NOT EXISTS (SELECT 1 FROM entity_channel_apis c WHERE c.entity_id = e.id AND (c.client_id != '' OR c.last_sync_at != ''))
          AND NOT EXISTS (SELECT 1 FROM oppo_app_snapshots os WHERE os.entity_id = e.id)
          AND NOT EXISTS (SELECT 1 FROM channel_app_snapshots cs WHERE cs.entity_id = e.id)
        """
    ).fetchall()
    orphan_ids = [r["id"] for r in orphans]
    if orphan_ids:
        ph = ",".join("?" for _ in orphan_ids)
        # 邮箱完全隔离保留历史邮件记录，仅解除无效主体外键
        conn.execute(f"UPDATE inbox_messages SET entity_id = NULL WHERE entity_id IN ({ph})", orphan_ids)
        conn.execute(f"DELETE FROM entities WHERE id IN ({ph})", orphan_ids)

    conn.execute("DELETE FROM app_listings")
    conn.execute("DELETE FROM rectification_records")
    conn.execute("DELETE FROM sync_events")
    conn.execute(
        """
        UPDATE developer_accounts
        SET raw_status = '', complaint_reason = '', freeze_until = '',
            extra_accounts_json = '', notes = ''
        """
    )
    return len(orphan_ids)


def _rebuild_from_oppo_snapshots(conn, ent_names: Dict[int, str], now: str) -> int:
    created = 0
    seen_keys = set()
    rows = conn.execute(
        "SELECT * FROM oppo_app_snapshots ORDER BY operation_time DESC, synced_at DESC, id DESC"
    ).fetchall()
    for r in rows:
        d = dict(r)
        eid = d.get("entity_id")
        pkg = (d.get("package_name") or "").strip()
        aid = (d.get("app_id") or "").strip()
        dedup = (eid, pkg or aid)
        if not dedup[1] or dedup in seen_keys:
            continue
        seen_keys.add(dedup)

        st = map_snapshot_to_listing_status(d) or "待定"
        grp = normalize_listing_status_group(st) or "其他"
        is_online = d.get("online_status") == "在架" or st.startswith("已上架")
        ov = (d.get("online_version_name") or "").strip() if is_online else ""
        reason = (d.get("reject_reason") or "").strip() or (d.get("modify_advice") or "").strip()
        rect_reason = reason if grp in ("需整改", "冻结拉黑", "已下架") else ""
        extra = {}
        if d.get("privacy_report_url"):
            extra["privacy_url"] = d["privacy_report_url"]

        conn.execute(
            """
            INSERT INTO app_listings (
                sheet_name, sheet_type, app_code, app_name, app_id, raw_company, entity_id,
                package_name, channel, online_version_name, online_version_code,
                listing_status, status_group, update_version_name, update_version_code,
                submit_time, reject_reason, rectify_reason, freeze_until, extra_json,
                source_row_key, last_synced_at, created_at, updated_at
            ) VALUES (?, '商店', ?, ?, ?, ?, ?, ?, 'oppo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "OPPO开放平台",
                (d.get("extracted_app_code") or "").strip(),
                (d.get("app_name") or pkg or aid).strip(),
                aid,
                ent_names.get(eid, ""),
                eid,
                pkg,
                ov,
                (d.get("online_version_code") or "").strip() if is_online else "",
                st,
                grp,
                (d.get("latest_version_name") or "").strip(),
                (d.get("latest_version_code") or "").strip(),
                (d.get("operation_time") or "").strip(),
                reason if grp == "驳回" or "驳回" in st else "",
                rect_reason,
                _extract_freeze_date(reason),
                json.dumps(extra, ensure_ascii=False),
                f"oppo_snap|{eid}|{pkg or aid}|{d['id']}",
                (d.get("synced_at") or now).strip(),
                now,
                now,
            ),
        )
        created += 1
    return created


def _rebuild_from_channel_snapshots(conn, ent_names: Dict[int, str], now: str) -> int:
    created = 0
    seen_keys = set()
    rows = conn.execute(
        "SELECT * FROM channel_app_snapshots ORDER BY operation_time DESC, synced_at DESC, id DESC"
    ).fetchall()
    for r in rows:
        d = dict(r)
        plat = (d.get("platform") or "").strip().lower()
        if not plat:
            continue
        ch = "harmony" if (plat == "huawei" and (d.get("app_type") or "") == "鸿蒙") else plat
        eid = d.get("entity_id")
        pkg = (d.get("package_name") or "").strip()
        aid = (d.get("app_id") or "").strip()
        dedup = (ch, eid, pkg or aid)
        if not dedup[2] or dedup in seen_keys:
            continue
        seen_keys.add(dedup)

        st = (d.get("listing_status") or "").strip() or "未发布"
        grp = normalize_listing_status_group(st) or normalize_listing_status_group(d.get("status_group")) or "未提交/待定"
        raw_ov = (d.get("online_version_name") or "").strip()
        latest_ver = (d.get("latest_version_name") or "").strip()
        ov = raw_ov if (st.startswith("已上架") or (raw_ov and raw_ov != latest_ver)) else ""
        reason = (d.get("reject_reason") or "").strip()
        rect_reason = reason if grp in ("需整改", "冻结拉黑", "已下架") else ""
        ch_lbl = "鸿蒙" if ch == "harmony" else PLATFORM_LABELS.get(ch, ch)
        extra: Dict[str, Any] = {}
        if plat == "huawei" and d.get("app_type"):
            extra["huawei_app_type"] = d["app_type"]
        if d.get("privacy_url"):
            extra["privacy_url"] = d["privacy_url"]

        conn.execute(
            """
            INSERT INTO app_listings (
                sheet_name, sheet_type, app_code, app_name, app_id, raw_company, entity_id,
                package_name, channel, online_version_name, listing_status, status_group,
                update_version_name, submit_time, reject_reason, rectify_reason, freeze_until,
                extra_json, source_row_key, last_synced_at, created_at, updated_at
            ) VALUES (?, '商店', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"{ch_lbl}开放平台",
                (d.get("extracted_app_code") or "").strip(),
                (d.get("app_name") or pkg or aid).strip(),
                aid,
                ent_names.get(eid, ""),
                eid,
                pkg,
                ch,
                ov,
                st,
                grp,
                latest_ver,
                (d.get("operation_time") or "").strip(),
                reason if grp == "驳回" or "驳回" in st else "",
                rect_reason,
                _extract_freeze_date(reason),
                json.dumps(extra, ensure_ascii=False),
                f"{ch}_snap|{eid}|{pkg or aid}|{d['id']}",
                (d.get("synced_at") or now).strip(),
                now,
                now,
            ),
        )
        created += 1
    return created


_EMAIL_NOISE_KEYWORDS = (
    "资格证书",
    "营业执照",
    "许可证",
    "软件包管理",
    "隐私政策",
    "用户协议",
    "软著",
    "备案号",
)

_VER_LABEL_RE = re.compile(r"版本(?:号)?\s*[:：是为]?\s*[vV]?(\d+(?:\.\d+){1,3})")
_VER_VPREFIX_RE = re.compile(r"(?:^|[\s(（【\[,，:：])([vV]\d+(?:\.\d+){1,3})(?=$|[\s)）】\]，,。；;、])")
_VER_TRIPLE_RE = re.compile(r"(?<![.\d])(\d{1,3}\.\d{1,4}\.\d{1,4}(?:\.\d{1,4})?)(?![.\d])")


def _clean_version_str(raw: str) -> str:
    s = (raw or "").strip().lstrip("vV").strip()
    if not s or len(s) > 24:
        return ""
    parts = s.split(".")
    if len(parts) < 2:
        return ""
    try:
        first = int(parts[0])
    except ValueError:
        return ""
    if first >= 1900:
        return ""
    return s


def _extract_version_from_text(*texts: str) -> str:
    """从文本（邮件主题/正文/驳回原因等）中提取版本号，避免把日期或包名误判为版本。"""
    combined = "\n".join((t or "") for t in texts if t)
    if not combined.strip():
        return ""
    for pat in (_VER_LABEL_RE, _VER_VPREFIX_RE, _VER_TRIPLE_RE):
        for m in pat.finditer(combined):
            ver = _clean_version_str(m.group(1))
            if ver:
                return ver
    return ""


def _supplement_from_inbox_emails(conn, now: str) -> int:
    by_eid_pkg, by_eid_name, by_ch_pkg, by_ch_name, ent_names = _build_listing_indexes(conn)
    created = 0
    rows = conn.execute(
        """
        SELECT id, channel, entity_id, app_name, package_name, subject, snippet, body_text,
               proposed_status, received_at
        FROM inbox_messages
        WHERE channel IN ('oppo', 'vivo', 'huawei', 'rongyao', 'xiaomi')
          AND category NOT IN ('verification_code', 'account_notice')
        ORDER BY received_at DESC, id DESC
        """
    ).fetchall()
    for m in rows:
        base_ch = (m["channel"] or "").strip().lower()
        subj = (m["subject"] or "").strip()
        snip = (m["snippet"] or "").strip()
        body = (m["body_text"] or "").strip() or snip
        det = _detect_status(subj, snip)
        st = det["status"] or (m["proposed_status"] or "").strip()
        if not st or canonical_verify_group(st) == "":
            continue

        cands = _extract_app_name_candidates(subj, body)
        stored = (m["app_name"] or "").strip()
        app_name = cands[0] if cands else ("" if _is_noise_app_name(stored) else stored)
        pkg = (m["package_name"] or "").strip()
        if not pkg and (len(app_name) < 2 or any(kw in app_name for kw in _EMAIL_NOISE_KEYWORDS)):
            continue

        eid = m["entity_id"]
        ch = "harmony" if (base_ch == "huawei" and any(k in (subj + body) for k in ("鸿蒙", "HarmonyOS", "Harmony"))) else base_ch
        check_chs = ("huawei", "harmony") if ch in ("huawei", "harmony") else (ch,)

        if any(
            (pkg and ((eid, cc, pkg) in by_eid_pkg or (cc, pkg) in by_ch_pkg))
            or (app_name and ((eid, cc, app_name) in by_eid_name or (cc, app_name) in by_ch_name))
            for cc in check_chs
        ):
            continue

        grp = normalize_listing_status_group(st) or "其他"
        ch_lbl = "鸿蒙" if ch == "harmony" else PLATFORM_LABELS.get(ch, ch)
        reason_text = snip[:400] if grp in ("驳回", "需整改", "冻结拉黑", "已下架") else ""
        ver_str = _extract_version_from_text(subj, snip, body)
        ov_str = ver_str if grp == "已上架" else ""
        conn.execute(
            """
            INSERT INTO app_listings (
                sheet_name, sheet_type, app_code, app_name, raw_company, entity_id,
                package_name, channel, online_version_name, listing_status, status_group,
                update_version_name, submit_time, reject_reason, rectify_reason, freeze_until,
                source_row_key, last_synced_at, created_at, updated_at
            ) VALUES (?, '商店', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"{ch_lbl}邮箱直采",
                app_name or pkg,
                ent_names.get(eid, ""),
                eid,
                pkg,
                ch,
                ov_str,
                st,
                grp,
                ver_str,
                (m["received_at"] or "").strip(),
                reason_text if grp == "驳回" else "",
                reason_text if grp in ("需整改", "冻结拉黑", "已下架") else "",
                _extract_freeze_date(subj + " " + body),
                f"email_rebuild|{ch}|{eid or 0}|{pkg or app_name}|{m['id']}",
                (m["received_at"] or now).strip(),
                now,
                now,
            ),
        )
        if pkg:
            by_eid_pkg.add((eid, ch, pkg))
            by_ch_pkg.add((ch, pkg))
        if app_name:
            by_eid_name.add((eid, ch, app_name))
            by_ch_name.add((ch, app_name))
        created += 1
    return created


def backfill_missing_versions_from_sources(conn) -> Dict[str, Any]:
    """严格仅从开放平台快照及 API 原因文本回填缺失版本号（不采信邮箱数据）。"""
    snap_by_ch_eid_pkg: Dict[Tuple[str, Any, str], Dict[str, str]] = {}
    snap_by_ch_pkg: Dict[Tuple[str, str], Dict[str, str]] = {}
    snap_by_ch_eid_name: Dict[Tuple[str, Any, str], Dict[str, str]] = {}

    for r in conn.execute(
        "SELECT entity_id, package_name, app_name, online_version_name, latest_version_name "
        "FROM oppo_app_snapshots ORDER BY synced_at DESC, id DESC"
    ).fetchall():
        ov = _clean_version_str(r["online_version_name"] or "")
        uv = _clean_version_str(r["latest_version_name"] or "")
        if not ov and not uv:
            continue
        info = {"ov": ov, "uv": uv or ov}
        eid = r["entity_id"]
        pkg = (r["package_name"] or "").strip()
        nm = (r["app_name"] or "").strip()
        if pkg:
            snap_by_ch_eid_pkg.setdefault(("oppo", eid, pkg), info)
            snap_by_ch_pkg.setdefault(("oppo", pkg), info)
        if nm:
            snap_by_ch_eid_name.setdefault(("oppo", eid, nm), info)

    for r in conn.execute(
        "SELECT platform, app_type, entity_id, package_name, app_name, online_version_name, latest_version_name "
        "FROM channel_app_snapshots ORDER BY operation_time DESC, synced_at DESC, id DESC"
    ).fetchall():
        plat = (r["platform"] or "").strip().lower()
        ch = "harmony" if (plat == "huawei" and (r["app_type"] or "") == "鸿蒙") else plat
        ov = _clean_version_str(r["online_version_name"] or "")
        uv = _clean_version_str(r["latest_version_name"] or "")
        if not ch or (not ov and not uv):
            continue
        info = {"ov": ov, "uv": uv or ov}
        eid = r["entity_id"]
        pkg = (r["package_name"] or "").strip()
        nm = (r["app_name"] or "").strip()
        if pkg:
            snap_by_ch_eid_pkg.setdefault((ch, eid, pkg), info)
            snap_by_ch_pkg.setdefault((ch, pkg), info)
        if nm:
            snap_by_ch_eid_name.setdefault((ch, eid, nm), info)

    now = _utcnow()
    updated_online = 0
    updated_update = 0
    listings = conn.execute(
        """
        SELECT id, channel, entity_id, package_name, app_name, status_group,
               online_version_name, update_version_name, reject_reason, rectify_reason
        FROM app_listings
        WHERE online_version_name = '' OR update_version_name = ''
        """
    ).fetchall()
    for r in listings:
        ch = (r["channel"] or "").strip().lower()
        eid = r["entity_id"]
        pkg = (r["package_name"] or "").strip()
        nm = (r["app_name"] or "").strip()
        grp = (r["status_group"] or "").strip()
        cur_ov = (r["online_version_name"] or "").strip()
        cur_uv = (r["update_version_name"] or "").strip()

        snap = (
            (snap_by_ch_eid_pkg.get((ch, eid, pkg)) if pkg else None)
            or (snap_by_ch_pkg.get((ch, pkg)) if pkg else None)
            or (snap_by_ch_eid_name.get((ch, eid, nm)) if nm else None)
            or {}
        )
        reason_ver = _extract_version_from_text(r["reject_reason"] or "", r["rectify_reason"] or "")

        new_ov = cur_ov
        new_uv = cur_uv
        if not new_uv:
            new_uv = snap.get("uv") or snap.get("ov") or reason_ver or cur_ov
        if not new_ov and grp == "已上架":
            new_ov = snap.get("ov") or snap.get("uv") or cur_uv or reason_ver
        elif not new_ov and snap.get("ov"):
            new_ov = snap.get("ov")

        if new_ov != cur_ov or new_uv != cur_uv:
            conn.execute(
                """
                UPDATE app_listings
                SET online_version_name = ?, update_version_name = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_ov, new_uv, now, r["id"]),
            )
            if new_ov != cur_ov:
                updated_online += 1
            if new_uv != cur_uv:
                updated_update += 1

    return {"updated_online": updated_online, "updated_update": updated_update}


def _rebuild_rectifications(conn, now: str) -> int:
    created = 0
    risk_rows = conn.execute(
        """
        SELECT * FROM app_listings
        WHERE status_group IN ('需整改', '冻结拉黑', '已下架')
           OR freeze_until != ''
           OR rectify_reason != ''
        ORDER BY updated_at DESC, id DESC
        """
    ).fetchall()
    for r in risk_rows:
        d = dict(r)
        ch = d.get("channel") or ""
        eid = d.get("entity_id")
        pkg = d.get("package_name") or ""
        nm = d.get("app_name") or ""
        dedup_key = f"rect|{ch}|{eid or 0}|{pkg or nm}|{d['id']}"
        conn.execute(
            """
            INSERT INTO rectification_records (
                source_sheet, app_code, app_name, raw_company, entity_id,
                package_name, channel, version_name, version_code,
                rectify_status, reason, event_time, freeze_until, notes,
                dedup_key, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedup_key) DO NOTHING
            """,
            (
                d.get("sheet_name") or "开放平台同步",
                d.get("app_code") or "",
                nm,
                d.get("raw_company") or "",
                eid,
                pkg,
                ch,
                d.get("online_version_name") or d.get("update_version_name") or "",
                d.get("online_version_code") or d.get("update_version_code") or "",
                d.get("listing_status") or d.get("status_group") or "需整改",
                d.get("rectify_reason") or d.get("reject_reason") or "",
                d.get("submit_time") or now,
                d.get("freeze_until") or "",
                f"来源：{d.get('sheet_name') or ch}",
                dedup_key,
                now,
                now,
            ),
        )
        created += 1
    return created


def rebuild_listings_from_authoritative_sources(conn) -> Dict[str, Any]:
    """彻底清空非开放平台 API 数据与邮箱同步事件，100% 基于开放平台 API 快照重建核心四模块台账。"""
    now = _utcnow()
    orphans_deleted = _purge_excel_orphans_and_legacy(conn)
    ent_names = {
        r["id"]: (r["short_name"] or r["full_name"] or "")
        for r in conn.execute("SELECT id, short_name, full_name FROM entities").fetchall()
    }
    oppo_created = _rebuild_from_oppo_snapshots(conn, ent_names, now)
    channel_created = _rebuild_from_channel_snapshots(conn, ent_names, now)
    email_created = 0
    version_backfill = backfill_missing_versions_from_sources(conn)

    catalog_match: Dict[str, Any] = {}
    has_cat_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_category_catalog'"
    ).fetchone()
    if has_cat_tbl:
        cat_cnt = conn.execute("SELECT COUNT(*) FROM app_category_catalog").fetchone()[0]
        if cat_cnt:
            from backend.services.category_catalog import apply_category_catalog_to_listings
            catalog_match = apply_category_catalog_to_listings(conn)

    cv_stats = {"enabled": False, "matched": 0, "conflict": 0}
    rect_created = _rebuild_rectifications(conn, now)

    for eid in list(ent_names.keys()):
        recompute_entity_status(conn, eid)

    return {
        "entities_remaining": len(ent_names),
        "orphan_entities_deleted": orphans_deleted,
        "oppo_listings": oppo_created,
        "channel_listings": channel_created,
        "email_listings": email_created,
        "version_backfill": version_backfill,
        "total_listings": oppo_created + channel_created,
        "rectifications_created": rect_created,
        "cross_verify": cv_stats,
        "catalog_match": catalog_match,
    }
