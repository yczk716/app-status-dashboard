# -*- coding: utf-8 -*-
"""全主体多渠道全自动只读同步路由（覆盖全部主体 × OPPO/华为含鸿蒙/荣耀/vivo/小米 + 邮箱实时遥测）。"""

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.db import load_entity_channel_overrides, write_audit_log
from backend.deps import get_db, require_permission_actor
from backend.security import decrypt_text, encrypt_text, mask_email, mask_phone, utcnow_iso
from backend.services.cross_verify import get_effective_entity_statuses
from backend.services.multi_channel_sync import (
    CHANNEL_LABELS,
    CHANNELS_ORDER,
    sync_all_configured_channels,
    sync_entity_channel,
    test_entity_channel_credentials,
)
from backend.services.status_normalizer import extract_company_short_name

router = APIRouter(prefix="/api/sync/entities", tags=["entity_sync"])


class ChannelApiConfigReq(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    extra_config_json: str = "{}"
    phone: str = ""
    email: str = ""
    enabled: bool = True
    poll_interval_minutes: int = 30
    sync_now: bool = False


class SyncEntityCreateReq(BaseModel):
    full_name: str
    short_name: str = ""
    notes: str = ""
    platform: str = ""
    client_id: str = ""
    client_secret: str = ""
    extra_config_json: str = "{}"
    phone: str = ""
    email: str = ""
    enabled: bool = True
    poll_interval_minutes: int = 30
    sync_now: bool = False


class ChannelApiTestReq(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    extra_config_json: str = "{}"
    sample_pkg: str = ""


def _validate_platform(platform: str) -> str:
    plat = (platform or "").strip().lower()
    if plat not in CHANNELS_ORDER:
        raise HTTPException(status_code=400, detail=f"不支持的同步渠道: {platform}")
    return plat


@router.get("/overview")
def get_all_entities_sync_overview(admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """返回系统内全部主体的 5 大渠道 API 状态、台账数量与最近邮箱告警汇总（按最新动态时间倒序）。"""
    entity_rows = conn.execute(
        "SELECT id, full_name, short_name, entity_status, updated_at FROM entities ORDER BY id ASC"
    ).fetchall()

    # 各主体开发者账号联系方式（脱敏）
    dev_map: Dict[int, Dict[str, Dict[str, str]]] = {}
    for r in conn.execute("SELECT entity_id, platform, phone, email FROM developer_accounts").fetchall():
        dev_map.setdefault(r["entity_id"], {})[r["platform"]] = {
            "phone": r["phone"] or "",
            "email": r["email"] or "",
            "phone_masked": mask_phone(r["phone"]),
            "email_masked": mask_email(r["email"]),
        }

    # 台账内各主体各渠道当前记录数（仅辅助参考，以各渠道 API 与邮箱实时消息为准）
    db_counts: Dict[int, Dict[str, int]] = {}
    for r in conn.execute(
        """
        SELECT entity_id,
               CASE WHEN channel = 'harmony' THEN 'huawei' ELSE channel END AS ch,
               COUNT(*) AS cnt
        FROM app_listings
        WHERE entity_id IS NOT NULL
        GROUP BY entity_id, ch
        """
    ).fetchall():
        db_counts.setdefault(r["entity_id"], {})[r["ch"]] = (
            db_counts.get(r["entity_id"], {}).get(r["ch"], 0) + int(r["cnt"] or 0)
        )

    # OPPO 已接入账号与统计
    oppo_map: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM oppo_sync_accounts").fetchall():
        oppo_map[r["entity_id"]] = dict(r)

    # 华为/荣耀/vivo/小米 已接入账号与统计
    ch_api_map: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for r in conn.execute("SELECT * FROM entity_channel_apis").fetchall():
        ch_api_map.setdefault(r["entity_id"], {})[r["platform"]] = dict(r)

    overrides = load_entity_channel_overrides(conn)
    eff_entities = get_effective_entity_statuses(conn)["entities"]

    # 邮箱实时监控统计（按主体归集最新邮件时间与各类告警数）
    email_map: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(
        """
        SELECT entity_id,
               COUNT(*) AS total,
               SUM(CASE WHEN category = 'compliance_offline' THEN 1 ELSE 0 END) AS compliance_offline,
               SUM(CASE WHEN category = 'review_result' THEN 1 ELSE 0 END) AS review_result,
               SUM(CASE WHEN category = 'account_notice' THEN 1 ELSE 0 END) AS account_notice,
               SUM(CASE WHEN category = 'verification_code' THEN 1 ELSE 0 END) AS otp_count,
               MAX(received_at) AS latest_at
        FROM inbox_messages
        WHERE entity_id IS NOT NULL
        GROUP BY entity_id
        """
    ).fetchall():
        email_map[r["entity_id"]] = dict(r)

    latest_subj_map: Dict[int, str] = {}
    for r in conn.execute(
        """
        SELECT m.entity_id, m.subject
        FROM inbox_messages m
        INNER JOIN (
            SELECT entity_id, MAX(received_at || '|' || printf('%010d', id)) AS mx
            FROM inbox_messages
            WHERE entity_id IS NOT NULL
            GROUP BY entity_id
        ) t ON m.entity_id = t.entity_id AND (m.received_at || '|' || printf('%010d', m.id)) = t.mx
        """
    ).fetchall():
        latest_subj_map[r["entity_id"]] = r["subject"] or ""

    channel_summaries: Dict[str, Dict[str, Any]] = {
        ch: {
            "platform": ch,
            "label": CHANNEL_LABELS[ch],
            "configured_entities": 0,
            "synced_entities": 0,
            "total_apps": 0,
            "online_apps": 0,
            "reviewing_apps": 0,
            "rejected_apps": 0,
            "frozen_apps": 0,
            "offline_apps": 0,
        }
        for ch in CHANNELS_ORDER
    }

    items: List[Dict[str, Any]] = []
    for ent in entity_rows:
        eid = ent["id"]
        channels: Dict[str, Any] = {}
        latest_sync_at = ""
        configured_channels = 0
        total_apps_all = 0
        total_online_all = 0
        total_reviewing_all = 0
        total_rejected_all = 0
        total_frozen_all = 0
        total_offline_all = 0
        total_risk_all = 0

        for ch in CHANNELS_ORDER:
            dev_info = dev_map.get(eid, {}).get(ch, {"phone": "", "email": "", "phone_masked": "", "email_masked": ""})
            db_cnt = db_counts.get(eid, {}).get(ch, 0)
            row = oppo_map.get(eid) if ch == "oppo" else ch_api_map.get(eid, {}).get(ch)

            if row:
                has_creds = bool((row.get("client_id") or "").strip() and (row.get("client_secret_enc") or "").strip())
                sync_at = row.get("last_sync_at") or ""
                sess_st = row.get("session_status") or ("待同步" if has_creds else "未配置")
                total_apps = int(row.get("total_apps") or 0)
                online_apps = int(row.get("online_apps") or 0)
                reviewing_apps = int(row.get("reviewing_apps") or 0)
                rejected_apps = int(row.get("rejected_apps") or 0)
                frozen_apps = int(row.get("frozen_apps") or 0)
                offline_apps = int(row.get("offline_apps") or 0)
                last_summary = row.get("last_sync_summary") or ""
                last_error = row.get("last_error") or ""
                client_id = row.get("client_id") or ""
                client_secret = decrypt_text(row.get("client_secret_enc") or "") if has_creds else ""
                enabled = bool(row.get("enabled"))
                poll_min = int(row.get("poll_interval_minutes") or 30)
                extra_json = "{}" if ch == "oppo" else (row.get("extra_config_json") or "{}")
            else:
                has_creds = False
                sync_at = ""
                sess_st = "未配置"
                total_apps = online_apps = reviewing_apps = rejected_apps = frozen_apps = offline_apps = 0
                last_summary = ""
                last_error = ""
                client_id = ""
                client_secret = ""
                enabled = True
                poll_min = 30
                extra_json = "{}"

            if has_creds:
                configured_channels += 1
                channel_summaries[ch]["configured_entities"] += 1
            if sync_at:
                channel_summaries[ch]["synced_entities"] += 1
                if sync_at > latest_sync_at:
                    latest_sync_at = sync_at

            channel_summaries[ch]["total_apps"] += total_apps
            channel_summaries[ch]["online_apps"] += online_apps
            channel_summaries[ch]["reviewing_apps"] += reviewing_apps
            channel_summaries[ch]["rejected_apps"] += rejected_apps
            channel_summaries[ch]["frozen_apps"] += frozen_apps
            channel_summaries[ch]["offline_apps"] += offline_apps

            total_apps_all += total_apps
            total_online_all += online_apps
            total_reviewing_all += reviewing_apps
            total_rejected_all += rejected_apps
            total_frozen_all += frozen_apps
            total_offline_all += offline_apps
            total_risk_all += rejected_apps + frozen_apps + offline_apps

            ov = overrides.get((eid, ch))
            ov_status = (ov.get("manual_status") or "").strip() if ov else ""
            is_ov = bool(ov and ov_status)
            ov_locked = bool(is_ov and int(ov.get("manual_locked") or 0) == 1)
            ov_note = (ov.get("manual_note") or "").strip() if ov else ""
            ov_freeze = (ov.get("freeze_until") or "").strip() if ov else ""
            eff_st = ov_status if is_ov else sess_st

            channels[ch] = {
                "platform": ch,
                "label": CHANNEL_LABELS[ch],
                "has_credentials": has_creds,
                "has_dev_account": ch in dev_map.get(eid, {}),
                "phone": dev_info["phone"],
                "email": dev_info["email"],
                "phone_masked": dev_info["phone_masked"],
                "email_masked": dev_info["email_masked"],
                "client_id": client_id,
                "client_secret": client_secret,
                "extra_config_json": extra_json,
                "session_status": sess_st,
                "effective_status": eff_st,
                "is_manual_override": is_ov,
                "manual_status": ov_status,
                "manual_locked": ov_locked,
                "freeze_until": ov_freeze,
                "manual_note": ov_note,
                "manual_updated_by": (ov.get("updated_by") or "").strip() if ov else "",
                "manual_updated_at": (ov.get("updated_at") or "").strip() if ov else "",
                "last_sync_at": sync_at,
                "last_sync_summary": last_summary,
                "last_error": last_error,
                "total_apps": total_apps,
                "online_apps": online_apps,
                "reviewing_apps": reviewing_apps,
                "rejected_apps": rejected_apps,
                "frozen_apps": frozen_apps,
                "offline_apps": offline_apps,
                "enabled": enabled,
                "poll_interval_minutes": poll_min,
                "db_count": db_cnt,
            }

        em = email_map.get(eid, {})
        latest_email_at = em.get("latest_at") or ""
        latest_activity_at = max(latest_sync_at, latest_email_at)

        items.append({
            "entity_id": eid,
            "full_name": ent["full_name"],
            "short_name": ent["short_name"] or ent["full_name"],
            "entity_status": (eff_entities.get(eid) or {}).get("entity_status") or ent["entity_status"],
            "configured_channels": configured_channels,
            "total_apps_all": total_apps_all,
            "total_online_all": total_online_all,
            "total_reviewing_all": total_reviewing_all,
            "total_rejected_all": total_rejected_all,
            "total_frozen_all": total_frozen_all,
            "total_offline_all": total_offline_all,
            "total_risk_all": total_risk_all,
            "latest_sync_at": latest_sync_at,
            "latest_activity_at": latest_activity_at,
            "email_stats": {
                "total": int(em.get("total") or 0),
                "compliance_offline": int(em.get("compliance_offline") or 0),
                "review_result": int(em.get("review_result") or 0),
                "account_notice": int(em.get("account_notice") or 0),
                "otp_count": int(em.get("otp_count") or 0),
                "latest_at": latest_email_at,
                "latest_subject": latest_subj_map.get(eid, ""),
            },
            "channels": channels,
        })

    # 最新动态（API同步或邮箱新消息）排在最上方，尚未同步的按配置数量与 ID 排序
    items.sort(key=lambda x: (x["latest_activity_at"] or "", x["configured_channels"], -x["entity_id"]), reverse=True)

    return {
        "total_entities": len(items),
        "configured_any_entities": sum(1 for i in items if i["configured_channels"] > 0),
        "excel_reference_note": "初始导入表《app_records.xlsx》中的状态仅作历史留档，不作为准确权威状态；当前以各主体渠道 API 自动同步及 QQ 邮箱实时抓取结果为准。",
        "channel_summaries": channel_summaries,
        "items": items,
    }


def _upsert_dev_contact(conn, entity_id: int, plat: str, phone: str, email: str, now: str) -> None:
    """将绑定手机号或邮箱幂等同步至 developer_accounts，仅覆盖非空字段。"""
    p = (phone or "").strip()
    em = (email or "").strip()
    if not p and not em:
        return
    existing = conn.execute(
        "SELECT id, phone, email FROM developer_accounts WHERE entity_id = ? AND platform = ?",
        (entity_id, plat),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE developer_accounts SET phone = ?, email = ?, updated_at = ? WHERE id = ?",
            (p or existing["phone"], em or existing["email"], now, existing["id"]),
        )
    else:
        conn.execute(
            """
            INSERT INTO developer_accounts (
                entity_id, platform, phone, email, account_status, raw_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, '正常', '正常', ?, ?)
            """,
            (entity_id, plat, p, em, now, now),
        )


def _save_channel_config_core(
    conn,
    *,
    entity_id: int,
    full_name: str,
    plat: str,
    client_id: str,
    client_secret: str,
    extra_config_json: str,
    phone: str,
    email: str,
    enabled: bool,
    poll_interval_minutes: int,
    admin: str,
    sync_now: bool,
) -> Optional[Dict[str, Any]]:
    now = utcnow_iso()
    cid = (client_id or "").strip()
    csec = (client_secret or "").strip()

    if plat == "oppo":
        existing = conn.execute("SELECT * FROM oppo_sync_accounts WHERE entity_id = ?", (entity_id,)).fetchone()
        if not cid and existing:
            cid = existing["client_id"]
        if not cid:
            raise HTTPException(status_code=400, detail="请填写 Client ID")
        enc = encrypt_text(csec) if csec else (existing["client_secret_enc"] if existing else "")
        if not enc:
            raise HTTPException(status_code=400, detail="首次配置请填写 Client Secret")
        conn.execute(
            """
            INSERT INTO oppo_sync_accounts (
                entity_id, company_name, client_id, client_secret_enc,
                sync_mode, session_status, enabled, poll_interval_minutes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'openapi', '待同步', ?, ?, ?, ?)
            ON CONFLICT(entity_id) DO UPDATE SET
                client_id = excluded.client_id,
                client_secret_enc = excluded.client_secret_enc,
                sync_mode = 'openapi',
                enabled = excluded.enabled,
                poll_interval_minutes = excluded.poll_interval_minutes,
                updated_at = excluded.updated_at
            """,
            (entity_id, full_name, cid, enc, 1 if enabled else 0, max(5, int(poll_interval_minutes or 30)), now, now),
        )
    else:
        existing = conn.execute(
            "SELECT * FROM entity_channel_apis WHERE entity_id = ? AND platform = ?",
            (entity_id, plat),
        ).fetchone()
        if not cid and existing:
            cid = existing["client_id"]
        if not cid:
            raise HTTPException(status_code=400, detail="请填写 Client ID / App Key")
        enc = encrypt_text(csec) if csec else (existing["client_secret_enc"] if existing else "")
        if not enc:
            raise HTTPException(status_code=400, detail="首次配置请填写 Client Secret / Key")
        try:
            extra_obj = json.loads(extra_config_json or "{}")
            extra_str = json.dumps(extra_obj if isinstance(extra_obj, dict) else {}, ensure_ascii=False)
        except Exception:
            extra_str = "{}"
        conn.execute(
            """
            INSERT INTO entity_channel_apis (
                entity_id, platform, client_id, client_secret_enc, extra_config_json,
                session_status, enabled, poll_interval_minutes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, '待同步', ?, ?, ?, ?)
            ON CONFLICT(entity_id, platform) DO UPDATE SET
                client_id = excluded.client_id,
                client_secret_enc = excluded.client_secret_enc,
                extra_config_json = excluded.extra_config_json,
                enabled = excluded.enabled,
                poll_interval_minutes = excluded.poll_interval_minutes,
                updated_at = excluded.updated_at
            """,
            (entity_id, plat, cid, enc, extra_str, 1 if enabled else 0, max(5, int(poll_interval_minutes or 30)), now, now),
        )

    _upsert_dev_contact(conn, entity_id, plat, phone, email, now)
    write_audit_log(
        conn,
        admin,
        f"{plat}_sync",
        entity_id,
        full_name,
        "config",
        {},
        {"client_id": cid, "enabled": enabled},
        summary=f"配置 {full_name} 的 {CHANNEL_LABELS.get(plat, plat)} OpenAPI 凭证",
    )
    conn.commit()

    if sync_now:
        return sync_entity_channel(conn, entity_id, plat, actor=f"entity_cfg:{admin}")
    return None


@router.post("")
def create_sync_entity(
    payload: SyncEntityCreateReq,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """在同步中心新建主体档案，并可选一步绑定首个开放平台 API 凭证。"""
    full = payload.full_name.strip()
    if not full:
        raise HTTPException(status_code=400, detail="主体公司全称不能为空")

    exists = conn.execute("SELECT id FROM entities WHERE full_name = ?", (full,)).fetchone()
    if exists:
        raise HTTPException(status_code=409, detail=f"主体「{full}」已存在")

    plat = (payload.platform or "").strip().lower()
    if plat:
        plat = _validate_platform(plat)
        if not payload.client_id.strip() or not payload.client_secret.strip():
            raise HTTPException(status_code=400, detail="配置首个开放平台 API 时请填写完整的 Client ID 与 Client Secret")

    short = payload.short_name.strip() or extract_company_short_name(full)
    now = utcnow_iso()
    cur = conn.execute(
        """
        INSERT INTO entities (full_name, short_name, aliases_json, entity_status, manual_status_override, notes, created_at, updated_at)
        VALUES (?, ?, '[]', '待完善', '', ?, ?, ?)
        """,
        (full, short, payload.notes.strip(), now, now),
    )
    eid = int(cur.lastrowid)
    write_audit_log(
        conn,
        admin,
        "entity",
        eid,
        full,
        "create",
        {},
        {"full_name": full, "short_name": short, "notes": payload.notes.strip()},
        summary=f"在同步中心新增主体 {short} ({full})",
    )
    conn.commit()

    sync_res = None
    if plat:
        sync_res = _save_channel_config_core(
            conn,
            entity_id=eid,
            full_name=full,
            plat=plat,
            client_id=payload.client_id,
            client_secret=payload.client_secret,
            extra_config_json=payload.extra_config_json,
            phone=payload.phone,
            email=payload.email,
            enabled=payload.enabled,
            poll_interval_minutes=payload.poll_interval_minutes,
            admin=admin,
            sync_now=payload.sync_now,
        )

    return {
        "ok": True,
        "entity_id": eid,
        "full_name": full,
        "short_name": short,
        "api_configured": bool(plat),
        "sync_result": sync_res,
    }


@router.post("/{entity_id}/channels/{platform}/config")
def save_entity_channel_config(
    entity_id: int,
    platform: str,
    payload: ChannelApiConfigReq,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """保存/更新指定主体指定渠道的 OpenAPI 凭证，并可选立即执行只读同步。"""
    plat = _validate_platform(platform)
    ent = conn.execute("SELECT id, full_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    sync_res = _save_channel_config_core(
        conn,
        entity_id=entity_id,
        full_name=ent["full_name"],
        plat=plat,
        client_id=payload.client_id,
        client_secret=payload.client_secret,
        extra_config_json=payload.extra_config_json,
        phone=payload.phone,
        email=payload.email,
        enabled=payload.enabled,
        poll_interval_minutes=payload.poll_interval_minutes,
        admin=admin,
        sync_now=payload.sync_now,
    )
    return {"ok": True, "entity_id": entity_id, "platform": plat, "sync_result": sync_res}


@router.delete("/{entity_id}/channels/{platform}/config")
def delete_entity_channel_config(
    entity_id: int,
    platform: str,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """删除指定主体指定渠道的 OpenAPI 凭证配置（保留已有主体和历史应用数据）。"""
    plat = _validate_platform(platform)
    ent = conn.execute("SELECT id, full_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    if plat == "oppo":
        cur = conn.execute("DELETE FROM oppo_sync_accounts WHERE entity_id = ?", (entity_id,))
    else:
        cur = conn.execute("DELETE FROM entity_channel_apis WHERE entity_id = ? AND platform = ?", (entity_id, plat))
    if (cur.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="该渠道尚未配置 API 凭证")

    write_audit_log(
        conn,
        admin,
        f"{plat}_sync",
        entity_id,
        ent["full_name"],
        "delete",
        {},
        {"platform": plat},
        summary=f"移除 {ent['full_name']} 的 {CHANNEL_LABELS.get(plat, plat)} OpenAPI 凭证",
    )
    conn.commit()
    return {"ok": True}


@router.post("/{entity_id}/channels/{platform}/test")
def test_entity_channel_config(
    entity_id: int,
    platform: str,
    payload: ChannelApiTestReq,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """测试指定主体指定渠道凭证连通性（不会写入或更改应用状态）。"""
    plat = _validate_platform(platform)
    cid = payload.client_id.strip()
    csec = payload.client_secret.strip()
    extra_str = payload.extra_config_json or "{}"
    if not cid or not csec:
        table = "oppo_sync_accounts" if plat == "oppo" else "entity_channel_apis"
        sql = f"SELECT client_id, client_secret_enc{'' if plat == 'oppo' else ', extra_config_json'} FROM {table} WHERE entity_id = ?"
        params: List[Any] = [entity_id]
        if plat != "oppo":
            sql += " AND platform = ?"
            params.append(plat)
        row = conn.execute(sql, params).fetchone()
        if row:
            from backend.security import decrypt_text
            cid = cid or (row["client_id"] or "")
            csec = csec or decrypt_text(row["client_secret_enc"] or "")
            if plat != "oppo" and (not payload.extra_config_json or payload.extra_config_json == "{}"):
                extra_str = row["extra_config_json"] or "{}"
    try:
        extra_obj = json.loads(extra_str) if extra_str else {}
    except Exception:
        extra_obj = {}
    return test_entity_channel_credentials(plat, cid, csec, extra_config=extra_obj, sample_pkg=payload.sample_pkg)


@router.post("/{entity_id}/channels/{platform}/run")
def run_entity_channel_sync(
    entity_id: int,
    platform: str,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """立即对指定主体指定渠道执行一次全自动只读同步。"""
    plat = _validate_platform(platform)
    try:
        return sync_entity_channel(conn, entity_id, plat, actor=f"entity_run:{admin}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"{CHANNEL_LABELS.get(plat, plat)} API 同步失败: {exc}")


@router.post("/run-all")
def run_all_entities_channels(
    platform: str = Query(""),
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """一键同步全部已配置主体（可按渠道过滤）。"""
    plat = platform.strip().lower()
    if plat and plat not in CHANNELS_ORDER:
        raise HTTPException(status_code=400, detail=f"不支持的同步渠道: {platform}")
    return sync_all_configured_channels(conn, platform=plat, actor=f"entity_run_all:{admin}", only_enabled=False)


@router.get("/{entity_id}/channels/{platform}/snapshots")
def list_entity_channel_snapshots(
    entity_id: int,
    platform: str,
    q: str = Query(""),
    status_group: str = Query(""),
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """查询指定主体指定渠道的最新同步快照与关联实时邮件（按时间倒序）。"""
    plat = _validate_platform(platform)
    ent = conn.execute("SELECT id, full_name, short_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    items: List[Dict[str, Any]] = []
    if plat == "oppo":
        clauses = ["entity_id = ?"]
        params: List[Any] = [entity_id]
        if q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(app_name LIKE ? OR package_name LIKE ? OR app_id LIKE ? OR reject_reason LIKE ? OR modify_advice LIKE ?)")
            params.extend([like] * 5)
        rows = conn.execute(
            f"""
            SELECT id, entity_id, app_id, app_name, package_name, 'Android' AS app_type,
                   online_status, audit_status_name,
                   CASE WHEN is_freeze = 1 THEN '被下架冻结'
                        WHEN online_status = '在架' THEN '已上架'
                        WHEN online_status = '已下架' THEN '被下架'
                        ELSE COALESCE(NULLIF(audit_status_name, ''), online_status) END AS listing_status,
                   latest_version_name, online_version_name,
                   operation_time, reject_reason, modify_advice, privacy_report_url AS privacy_url,
                   extracted_app_code, synced_at
            FROM oppo_app_snapshots
            WHERE {" AND ".join(clauses)}
            ORDER BY COALESCE(NULLIF(operation_time, ''), synced_at) DESC, id DESC
            """,
            params,
        ).fetchall()
        items = [dict(r) for r in rows]
    else:
        clauses = ["entity_id = ?", "platform = ?"]
        params = [entity_id, plat]
        if q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(app_name LIKE ? OR package_name LIKE ? OR app_id LIKE ? OR reject_reason LIKE ?)")
            params.extend([like] * 4)
        if status_group.strip():
            clauses.append("status_group = ?")
            params.append(status_group.strip())
        rows = conn.execute(
            f"""
            SELECT id, entity_id, platform, app_id, app_name, package_name, app_type,
                   release_state, listing_status, status_group,
                   latest_version_name, online_version_name,
                   operation_time, reject_reason, privacy_url, extracted_app_code, synced_at
            FROM channel_app_snapshots
            WHERE {" AND ".join(clauses)}
            ORDER BY COALESCE(NULLIF(operation_time, ''), synced_at) DESC, id DESC
            """,
            params,
        ).fetchall()
        items = [dict(r) for r in rows]

    recent_emails = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, channel, category, category_label, app_name, package_name,
                   proposed_status, subject, sender, received_at, snippet
            FROM inbox_messages
            WHERE entity_id = ? AND (? = '' OR channel = ?)
            ORDER BY received_at DESC, id DESC
            LIMIT 25
            """,
            (entity_id, plat, plat),
        ).fetchall()
    ]

    return {
        "entity": dict(ent),
        "platform": plat,
        "label": CHANNEL_LABELS[plat],
        "total": len(items),
        "items": items,
        "recent_emails": recent_emails,
    }
