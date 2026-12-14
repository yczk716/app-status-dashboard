# -*- coding: utf-8 -*-
"""总览看板与主体×平台健康矩阵统计路由。"""

from datetime import date, datetime
from fastapi import APIRouter, Depends

from backend.config import MAIN_PLATFORMS, PLATFORM_LABELS
from backend.deps import get_db, require_view_permission
from backend.services.cross_verify import get_effective_entity_statuses

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


def _days_left(freeze_until: str) -> int | None:
    if not freeze_until or len(freeze_until) < 10:
        return None
    try:
        target = datetime.strptime(freeze_until[:10], "%Y-%m-%d").date()
        return (target - date.today()).days
    except Exception:
        return None


@router.get("/overview")
def dashboard_overview(_viewer=Depends(require_view_permission("dashboard")), conn=Depends(get_db)):
    effective = get_effective_entity_statuses(conn)
    entity_status_counts = dict(effective["entity_status_counts"])
    eff_entities = effective["entities"]
    total_entities = len(eff_entities)

    account_status_counts = dict(effective["account_status_counts"])
    total_accounts = sum(account_status_counts.values())
    entities_with_accounts = sum(
        1
        for ent_info in eff_entities.values()
        if any(
            (ch or {}).get("source") in ("open_platform", "manual_override")
            for plat, ch in (ent_info.get("channels") or {}).items()
            if plat in ("oppo", "vivo", "rongyao", "huawei", "xiaomi")
        )
    )

    app_totals = conn.execute(
        """
        SELECT COUNT(*) AS total_listings,
               COUNT(DISTINCT CASE WHEN package_name != '' THEN package_name END) AS unique_packages,
               COUNT(DISTINCT CASE WHEN app_code != '' THEN app_code END) AS unique_app_codes,
               COUNT(DISTINCT CASE WHEN app_code != '' AND status_group = '已上架' THEN app_code END) AS online_app_codes,
               COUNT(DISTINCT sheet_name) AS total_sheets
        FROM app_listings
        """
    ).fetchone()

    status_group_rows = conn.execute(
        "SELECT status_group, COUNT(*) AS c FROM app_listings GROUP BY status_group ORDER BY c DESC"
    ).fetchall()
    status_group_counts = {r["status_group"]: r["c"] for r in status_group_rows}

    channel_rows = conn.execute(
        """
        SELECT channel,
               COUNT(*) AS total,
               SUM(CASE WHEN status_group='已上架' THEN 1 ELSE 0 END) AS online,
               SUM(CASE WHEN status_group='审核中' THEN 1 ELSE 0 END) AS reviewing,
               SUM(CASE WHEN status_group='需整改' THEN 1 ELSE 0 END) AS rectify,
               SUM(CASE WHEN status_group='驳回' THEN 1 ELSE 0 END) AS rejected,
               SUM(CASE WHEN status_group='已下架' THEN 1 ELSE 0 END) AS offline,
               SUM(CASE WHEN status_group='冻结拉黑' THEN 1 ELSE 0 END) AS frozen
        FROM app_listings
        WHERE channel != ''
        GROUP BY channel
        ORDER BY total DESC
        LIMIT 12
        """
    ).fetchall()
    channel_stats = [
        {**dict(r), "label": PLATFORM_LABELS.get(r["channel"], r["channel"])}
        for r in channel_rows
    ]

    top_sheets = [
        dict(r)
        for r in conn.execute(
            """
            SELECT sheet_name, sheet_type,
                   COUNT(*) AS total,
                   SUM(CASE WHEN status_group='已上架' THEN 1 ELSE 0 END) AS online,
                   SUM(CASE WHEN status_group IN ('驳回','需整改','已下架','冻结拉黑') THEN 1 ELSE 0 END) AS issue
            FROM app_listings
            GROUP BY sheet_name, sheet_type
            ORDER BY total DESC
            LIMIT 20
            """
        ).fetchall()
    ]

    # 主体 × 5 大渠道矩阵（严格只取已接入开放平台 API 的主体）
    eff_eids = list(eff_entities.keys())
    entities_list = []
    if eff_eids:
        ph = ",".join("?" for _ in eff_eids)
        entities_list = conn.execute(
            f"""
            SELECT e.id, e.full_name, e.short_name, e.entity_status,
                   COUNT(a.id) AS app_cnt
            FROM entities e
            LEFT JOIN app_listings a ON a.entity_id = e.id
            WHERE e.id IN ({ph})
            GROUP BY e.id
            ORDER BY app_cnt DESC, e.id ASC
            """,
            eff_eids,
        ).fetchall()

    app_matrix_map = {}
    for r in conn.execute(
        """
        SELECT entity_id, channel,
               COUNT(*) AS total,
               SUM(CASE WHEN status_group='已上架' THEN 1 ELSE 0 END) AS online,
               SUM(CASE WHEN status_group IN ('需整改','驳回','已下架','冻结拉黑') THEN 1 ELSE 0 END) AS issue
        FROM app_listings
        WHERE entity_id IS NOT NULL AND channel IN ('vivo','oppo','rongyao','huawei','harmony','xiaomi')
        GROUP BY entity_id, channel
        """
    ).fetchall():
        app_matrix_map[(r["entity_id"], r["channel"])] = {
            "total": r["total"],
            "online": r["online"],
            "issue": r["issue"],
        }

    matrix = []
    for ent in entities_list:
        ent_eff = eff_entities.get(ent["id"], {})
        ent_channels = ent_eff.get("channels", {})
        cells = {}
        api_acc_cnt = 0
        for plat in MAIN_PLATFORMS:
            ch_info = ent_channels.get(plat) or {}
            if plat != "harmony" and ch_info.get("source") in ("open_platform", "manual_override"):
                api_acc_cnt += 1
            app_info = app_matrix_map.get((ent["id"], plat), {"total": 0, "online": 0, "issue": 0})
            cells[plat] = {
                "account_status": ch_info.get("account_status") or "未接入API",
                "status_source": ch_info.get("source") or "",
                "status_detail": ch_info.get("detail") or "",
                "freeze_until": ch_info.get("freeze_until") or "",
                "is_manual_override": bool(ch_info.get("is_manual_override")),
                "manual_locked": bool(ch_info.get("manual_locked")),
                "manual_note": ch_info.get("manual_note") or "",
                **app_info,
            }
        matrix.append({
            "entity_id": ent["id"],
            "short_name": ent["short_name"] or ent["full_name"],
            "full_name": ent["full_name"],
            "entity_status": ent_eff.get("entity_status") or ent["entity_status"],
            "acc_cnt": api_acc_cnt,
            "app_cnt": ent["app_cnt"],
            "cells": cells,
        })
    matrix.sort(key=lambda x: (-x["acc_cnt"], -x["app_cnt"], x["entity_id"]))

    # 近期冻结预警（严格仅取开放平台 API 采集的 app_listings 冻结截止日期）
    freeze_rows = conn.execute(
        """
        SELECT a.id, a.app_name, a.package_name, a.channel,
               CASE WHEN a.listing_status != '' THEN a.listing_status ELSE a.status_group END AS rectify_status,
               a.freeze_until, a.raw_company, COALESCE(e.short_name, a.raw_company) AS entity_short
        FROM app_listings a
        LEFT JOIN entities e ON a.entity_id = e.id
        WHERE a.freeze_until != ''
        ORDER BY a.freeze_until DESC, a.id DESC
        LIMIT 80
        """
    ).fetchall()
    freeze_alerts = []
    seen_freeze = set()
    for r in freeze_rows:
        dedup_k = (r["package_name"] or r["app_name"], r["channel"], r["freeze_until"])
        if dedup_k in seen_freeze:
            continue
        seen_freeze.add(dedup_k)
        d = dict(r)
        d["days_left"] = _days_left(r["freeze_until"])
        freeze_alerts.append(d)
        if len(freeze_alerts) >= 25:
            break

    # 邮箱与变更队列已彻底隔离，核心看板不统计待审邮箱事件
    pending_sync = 0

    recent_audits = [
        dict(r)
        for r in conn.execute(
            "SELECT id, actor, target_type, target_label, action, summary, created_at FROM audit_logs ORDER BY id DESC LIMIT 12"
        ).fetchall()
    ]

    return {
        "kpis": {
            "total_entities": total_entities,
            "entities_with_accounts": entities_with_accounts,
            "entity_status_counts": entity_status_counts,
            "total_accounts": total_accounts,
            "account_status_counts": account_status_counts,
            "total_listings": app_totals["total_listings"] or 0,
            "unique_packages": app_totals["unique_packages"] or 0,
            "unique_app_codes": app_totals["unique_app_codes"] or 0,
            "online_app_codes": app_totals["online_app_codes"] or 0,
            "total_sheets": app_totals["total_sheets"] or 0,
            "pending_sync_events": pending_sync,
        },
        "status_group_counts": status_group_counts,
        "channel_stats": channel_stats,
        "top_sheets": top_sheets,
        "matrix": matrix,
        "freeze_alerts": freeze_alerts,
        "recent_audits": recent_audits,
    }
