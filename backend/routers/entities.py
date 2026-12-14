# -*- coding: utf-8 -*-
"""主体与开发者账号查询、实时修改与按需凭证解密路由。"""

import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.config import PLATFORM_LABELS
from backend.db import ensure_entity_channel_overrides_table, recompute_entity_status, write_audit_log
from backend.deps import get_db, require_permission, require_user, require_view_permission
from backend.permissions import user_has_permission
from backend.security import decrypt_text, encrypt_text, mask_email, mask_phone, mask_text_secrets, utcnow_iso
from backend.services.cross_verify import ENTITY_PLATFORMS, _channel_info_from_api, get_effective_entity_statuses
from backend.services.status_normalizer import (
    extract_company_short_name,
    normalize_channel,
    normalize_listing_status_group,
)

router = APIRouter(prefix="/api", tags=["entities"])


class EntityCreateReq(BaseModel):
    full_name: str
    short_name: str = ""
    manual_status_override: str = ""
    notes: str = ""


class EntityPatchReq(BaseModel):
    short_name: Optional[str] = None
    manual_status_override: Optional[str] = None
    entity_status: Optional[str] = None
    notes: Optional[str] = None


class AccountPatchReq(BaseModel):
    account_status: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    password: Optional[str] = None
    portal_url: Optional[str] = None
    complaint_reason: Optional[str] = None
    freeze_until: Optional[str] = None
    notes: Optional[str] = None


def _serialize_account(row: Any) -> Dict[str, Any]:
    """统一脱敏序列化开发者账号（绝不向列表/详情暴露明文密码与未脱敏联系方式）。"""
    d = dict(row)
    has_pwd = bool(d.pop("password_enc", ""))
    has_extra = bool(d.pop("extra_accounts_json", ""))
    d["phone_masked"] = mask_phone(d.pop("phone", ""))
    d["email_masked"] = mask_email(d.pop("email", ""))
    d["complaint_reason_safe"] = mask_text_secrets(d.pop("complaint_reason", ""))
    d["has_password"] = has_pwd
    d["has_extra_accounts"] = has_extra
    return d


def _apply_effective_account_status(acc: Dict[str, Any], ent_eff: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """用开放平台真实状态覆盖账号展示状态，保留数据库原值与来源说明。"""
    plat = acc.get("platform") or ""
    ch = ((ent_eff or {}).get("channels") or {}).get(plat)
    acc["db_account_status"] = acc.get("account_status") or ""
    if ch:
        acc["account_status"] = ch.get("account_status") or acc["db_account_status"]
        acc["account_status_source"] = ch.get("source") or ""
        acc["account_status_detail"] = ch.get("detail") or ""
        if ch.get("freeze_until"):
            acc["freeze_until"] = ch["freeze_until"]
    else:
        acc["account_status_source"] = "developer_account"
        acc["account_status_detail"] = ""
    return acc


def _build_open_platform_accounts(eid: int, ent_eff: Optional[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """基于开放平台 API 同步记录及人工自定义状态生成主体名下渠道账号列表。"""
    ch_map = (ent_eff or {}).get("channels") or {}
    accs: list[Dict[str, Any]] = []
    for plat in ("vivo", "oppo", "rongyao", "huawei", "xiaomi"):
        ch = ch_map.get(plat) or {}
        if ch.get("source") not in ("open_platform", "manual_override"):
            continue
        accs.append({
            "id": f"{eid}:{plat}",
            "entity_id": eid,
            "platform": plat,
            "platform_label": PLATFORM_LABELS.get(plat, plat),
            "account_status": ch.get("account_status") or "待同步",
            "raw_api_status": ch.get("raw_api_status") or "",
            "account_status_source": ch.get("source") or "open_platform",
            "account_status_detail": ch.get("detail") or "",
            "last_sync_at": ch.get("last_sync_at") or "",
            "api_total_apps": ch.get("api_total_apps") or 0,
            "api_online_apps": ch.get("api_online_apps") or 0,
            "api_reviewing_apps": ch.get("api_reviewing_apps") or 0,
            "api_rejected_apps": ch.get("api_rejected_apps") or 0,
            "api_frozen_apps": ch.get("api_frozen_apps") or 0,
            "api_offline_apps": ch.get("api_offline_apps") or 0,
            "has_credentials": bool(ch.get("has_credentials")),
            "freeze_until": ch.get("freeze_until") or "",
            "is_manual_override": bool(ch.get("is_manual_override")),
            "manual_status": ch.get("manual_status") or "",
            "manual_locked": bool(ch.get("manual_locked")),
            "manual_note": ch.get("manual_note") or "",
            "manual_updated_by": ch.get("manual_updated_by") or "",
            "manual_updated_at": ch.get("manual_updated_at") or "",
        })
    return accs


def _build_all_channel_cards(eid: int, ent_eff: Optional[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """返回主体在 5 大开放平台的完整渠道卡片（包含未配 API 但可人工自定义状态锁定的渠道）。"""
    ch_map = (ent_eff or {}).get("channels") or {}
    cards: list[Dict[str, Any]] = []
    for plat in ("vivo", "oppo", "rongyao", "huawei", "xiaomi"):
        ch = ch_map.get(plat) or _channel_info_from_api(None)
        cards.append({
            "id": f"{eid}:{plat}",
            "entity_id": eid,
            "platform": plat,
            "platform_label": PLATFORM_LABELS.get(plat, plat),
            "account_status": ch.get("account_status") or "未接入API",
            "raw_api_status": ch.get("raw_api_status") or "",
            "account_status_source": ch.get("source") or "",
            "account_status_detail": ch.get("detail") or "",
            "last_sync_at": ch.get("last_sync_at") or "",
            "api_total_apps": ch.get("api_total_apps") or 0,
            "api_online_apps": ch.get("api_online_apps") or 0,
            "api_reviewing_apps": ch.get("api_reviewing_apps") or 0,
            "api_rejected_apps": ch.get("api_rejected_apps") or 0,
            "api_frozen_apps": ch.get("api_frozen_apps") or 0,
            "api_offline_apps": ch.get("api_offline_apps") or 0,
            "has_credentials": bool(ch.get("has_credentials")),
            "freeze_until": ch.get("freeze_until") or "",
            "is_manual_override": bool(ch.get("is_manual_override")),
            "manual_status": ch.get("manual_status") or "",
            "manual_locked": bool(ch.get("manual_locked")),
            "manual_note": ch.get("manual_note") or "",
            "manual_updated_by": ch.get("manual_updated_by") or "",
            "manual_updated_at": ch.get("manual_updated_at") or "",
        })
    cards.sort(
        key=lambda c: (
            0 if (c["has_credentials"] or c["is_manual_override"]) else 1,
            0 if c["manual_locked"] else 1,
        )
    )
    return cards


def _require_status_override_actor(user: Dict[str, Any] = Depends(require_user)) -> str:
    """允许具备应用管理或同步中心权限的管理员执行主体渠道状态自定义与锁定。"""
    if user_has_permission(user, "apps_edit") or user_has_permission(user, "sync"):
        return user["username"]
    raise HTTPException(status_code=403, detail="权限不足：需要应用管理或 API 同步中心权限")


class ChannelStatusOverrideReq(BaseModel):
    manual_status: str = ""
    manual_locked: bool = True
    freeze_until: str = ""
    manual_note: str = ""
    sync_apps_status: str = ""


@router.get("/entities")
def list_entities(
    q: str = Query("", description="主体名称/简称/别名搜索"),
    entity_status: str = Query("", description="主体状态过滤"),
    platform: str = Query("", description="按平台账号存在或异常过滤"),
    account_status: str = Query("", description="按名下账号状态过滤"),
    only_with_accounts: bool = Query(False, description="仅显示已接入开放平台 API 或已自定义渠道状态的主体"),
    include_unconfigured: bool = Query(False, description="是否包含未接入开放平台 API 且未自定义状态的全部历史主体"),
    _viewer=Depends(require_view_permission("entities")),
    conn=Depends(get_db),
):
    effective = get_effective_entity_statuses(conn)
    eff_entities = effective["entities"]

    entities = conn.execute("SELECT * FROM entities ORDER BY id ASC").fetchall()

    app_stats_by_eid = {}
    for row in conn.execute(
        """
        SELECT entity_id,
               COUNT(*) AS total,
               SUM(CASE WHEN status_group='已上架' THEN 1 ELSE 0 END) AS online,
               SUM(CASE WHEN status_group='审核中' THEN 1 ELSE 0 END) AS reviewing,
               SUM(CASE WHEN status_group='待验证' THEN 1 ELSE 0 END) AS pending_verify,
               SUM(CASE WHEN status_group='需整改' THEN 1 ELSE 0 END) AS rectify,
               SUM(CASE WHEN status_group='驳回' THEN 1 ELSE 0 END) AS rejected,
               SUM(CASE WHEN status_group='已下架' THEN 1 ELSE 0 END) AS offline,
               SUM(CASE WHEN status_group='冻结拉黑' THEN 1 ELSE 0 END) AS frozen
        FROM app_listings
        WHERE entity_id IS NOT NULL
        GROUP BY entity_id
        """
    ).fetchall():
        app_stats_by_eid[row["entity_id"]] = dict(row)

    q_low = q.strip().lower()
    default_channels = {p: _channel_info_from_api(None) for p in (*ENTITY_PLATFORMS, "harmony")}
    items = []
    for ent in entities:
        eid = ent["id"]
        if eid not in eff_entities and (only_with_accounts or not include_unconfigured):
            continue
        ent_eff = eff_entities.get(eid) or {
            "entity_status": ent["entity_status"] or "待完善",
            "channels": default_channels,
        }
        accs = _build_open_platform_accounts(eid, ent_eff)
        if only_with_accounts and not accs:
            continue
        ent_eff_status = ent_eff.get("entity_status") or "待完善"
        if entity_status:
            ok_status = ent_eff_status == entity_status or (
                entity_status == "待核实" and ent_eff_status in ("待核实", "待完善")
            )
            if not ok_status:
                continue
        if q_low:
            hay = " ".join([ent["full_name"], ent["short_name"], ent["aliases_json"], ent["notes"]]).lower()
            if q_low not in hay:
                continue
        if platform or account_status:
            matched = False
            for a in accs:
                ok_p = (not platform or a["platform"] == platform)
                ok_s = (not account_status or a["account_status"] == account_status)
                if ok_p and ok_s:
                    matched = True
                    break
            if not matched:
                continue

        stats = app_stats_by_eid.get(
            eid,
            {"total": 0, "online": 0, "reviewing": 0, "pending_verify": 0, "rectify": 0, "rejected": 0, "offline": 0, "frozen": 0},
        )
        ent_channels = ent_eff.get("channels") or {}
        channel_statuses = {
            p: {
                "account_status": (ch or {}).get("account_status") or "未接入API",
                "source": (ch or {}).get("source") or "",
                "detail": (ch or {}).get("detail") or "",
                "is_manual_override": bool((ch or {}).get("is_manual_override")),
                "manual_locked": bool((ch or {}).get("manual_locked")),
                "manual_note": (ch or {}).get("manual_note") or "",
                "freeze_until": (ch or {}).get("freeze_until") or "",
            }
            for p, ch in ent_channels.items()
        }
        items.append({
            "id": eid,
            "full_name": ent["full_name"],
            "short_name": ent["short_name"] or ent["full_name"],
            "aliases": json.loads(ent["aliases_json"] or "[]"),
            "entity_status": ent_eff_status,
            "manual_status_override": ent["manual_status_override"],
            "notes": ent["notes"],
            "updated_at": ent["updated_at"],
            "accounts": accs,
            "channel_statuses": channel_statuses,
            "app_stats": stats,
        })

    items.sort(key=lambda x: (-len(x["accounts"]), -(x["app_stats"]["total"] or 0), x["id"]))
    return {"total": len(items), "items": items}


@router.get("/entities/{entity_id}")
def get_entity_detail(entity_id: int, _viewer=Depends(require_view_permission("entities")), conn=Depends(get_db)):
    ent = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")
    eff_entities = get_effective_entity_statuses(conn)["entities"]
    ent_eff = eff_entities.get(entity_id) or {}
    accs = _build_open_platform_accounts(entity_id, ent_eff)
    channel_cards = _build_all_channel_cards(entity_id, ent_eff)
    channel_summary = [
        dict(r)
        for r in conn.execute(
            """
            SELECT channel,
                   COUNT(*) AS total,
                   SUM(CASE WHEN status_group='已上架' THEN 1 ELSE 0 END) AS online,
                   SUM(CASE WHEN status_group='驳回' THEN 1 ELSE 0 END) AS rejected,
                   SUM(CASE WHEN status_group='需整改' THEN 1 ELSE 0 END) AS rectify,
                   SUM(CASE WHEN status_group='已下架' THEN 1 ELSE 0 END) AS offline,
                   SUM(CASE WHEN status_group='冻结拉黑' THEN 1 ELSE 0 END) AS frozen
            FROM app_listings
            WHERE entity_id = ?
            GROUP BY channel
            ORDER BY total DESC
            """,
            (entity_id,),
        ).fetchall()
    ]
    recent_apps = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, sheet_name, app_code, app_name, package_name, channel,
                   online_version_name, listing_status, status_group, promo_status,
                   freeze_until, updated_at
            FROM app_listings
            WHERE entity_id = ?
            ORDER BY id DESC
            LIMIT 100
            """,
            (entity_id,),
        ).fetchall()
    ]
    rects = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM rectification_records WHERE entity_id = ? ORDER BY id DESC LIMIT 50",
            (entity_id,),
        ).fetchall()
    ]
    return {
        "entity": {
            "id": ent["id"],
            "full_name": ent["full_name"],
            "short_name": ent["short_name"] or ent["full_name"],
            "aliases": json.loads(ent["aliases_json"] or "[]"),
            "entity_status": ent_eff.get("entity_status") or ent["entity_status"],
            "manual_status_override": ent["manual_status_override"],
            "notes": ent["notes"],
            "updated_at": ent["updated_at"],
        },
        "accounts": accs,
        "channel_cards": channel_cards,
        "channel_statuses": {
            p: {
                "account_status": (ch or {}).get("account_status") or "未登记",
                "source": (ch or {}).get("source") or "",
                "detail": (ch or {}).get("detail") or "",
                "is_manual_override": bool((ch or {}).get("is_manual_override")),
                "manual_locked": bool((ch or {}).get("manual_locked")),
                "manual_note": (ch or {}).get("manual_note") or "",
                "freeze_until": (ch or {}).get("freeze_until") or "",
            }
            for p, ch in (ent_eff.get("channels") or {}).items()
        },
        "channel_summary": channel_summary,
        "recent_apps": recent_apps,
        "rectifications": rects,
    }


@router.get("/entities/{entity_id}/accounts/{acc_id}/secrets")
def get_account_secrets(entity_id: int, acc_id: int, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    """管理员专属：按需解密查看账号明文密码、手机号、邮箱与第三方账号。"""
    row = conn.execute(
        "SELECT * FROM developer_accounts WHERE id = ? AND entity_id = ?",
        (acc_id, entity_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="开发者账号不存在")
    extra_raw = decrypt_text(row["extra_accounts_json"])
    try:
        extra_parsed = json.loads(extra_raw) if extra_raw else {}
    except Exception:
        extra_parsed = {"raw": extra_raw}
    return {
        "id": row["id"],
        "platform": row["platform"],
        "phone": row["phone"],
        "email": row["email"],
        "password": decrypt_text(row["password_enc"]),
        "complaint_reason": row["complaint_reason"],
        "extra_accounts": extra_parsed,
    }


@router.post("/entities")
def create_entity(payload: EntityCreateReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    full = payload.full_name.strip()
    if not full:
        raise HTTPException(status_code=400, detail="主体全称不能为空")
    exists = conn.execute("SELECT id FROM entities WHERE full_name = ?", (full,)).fetchone()
    if exists:
        raise HTTPException(status_code=400, detail="该主体已存在")
    now = utcnow_iso()
    short = payload.short_name.strip() or extract_company_short_name(full)
    status = payload.manual_status_override.strip() or "待完善"
    cur = conn.execute(
        """
        INSERT INTO entities (full_name, short_name, aliases_json, entity_status, manual_status_override, notes, created_at, updated_at)
        VALUES (?, ?, '[]', ?, ?, ?, ?, ?)
        """,
        (full, short, status, payload.manual_status_override.strip(), payload.notes.strip(), now, now),
    )
    eid = cur.lastrowid
    write_audit_log(conn, admin, "entity", eid, full, "create", {}, payload.model_dump(), summary=f"新增主体 {full}")
    conn.commit()
    return {"id": eid, "full_name": full, "short_name": short, "entity_status": status}


@router.patch("/entities/{entity_id}")
def update_entity(entity_id: int, payload: EntityPatchReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    row = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="主体不存在")
    before = dict(row)
    short = payload.short_name.strip() if payload.short_name is not None else row["short_name"]
    notes = payload.notes if payload.notes is not None else row["notes"]
    override = payload.manual_status_override.strip() if payload.manual_status_override is not None else row["manual_status_override"]
    if payload.entity_status is not None and payload.manual_status_override is None:
        override = payload.entity_status.strip()

    now = utcnow_iso()
    conn.execute(
        "UPDATE entities SET short_name = ?, manual_status_override = ?, notes = ?, updated_at = ? WHERE id = ?",
        (short, override, notes, now, entity_id),
    )
    new_status = recompute_entity_status(conn, entity_id)
    after = {"short_name": short, "manual_status_override": override, "entity_status": new_status, "notes": notes}
    write_audit_log(
        conn, admin, "entity", entity_id, row["full_name"], "update", before, after,
        summary=f"更新主体 {row['short_name'] or row['full_name']} 状态为 {new_status}",
    )
    conn.commit()
    return {"id": entity_id, "entity_status": new_status, "manual_status_override": override, "short_name": short, "notes": notes}


@router.patch("/developer-accounts/{acc_id}")
def update_developer_account(acc_id: int, payload: AccountPatchReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    row = conn.execute(
        """
        SELECT d.*, e.full_name
        FROM developer_accounts d JOIN entities e ON d.entity_id = e.id
        WHERE d.id = ?
        """,
        (acc_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="开发者账号不存在")

    before = {
        "account_status": row["account_status"],
        "freeze_until": row["freeze_until"],
        "complaint_reason": row["complaint_reason"],
        "notes": row["notes"],
    }
    now = utcnow_iso()
    acc_status = payload.account_status.strip() if payload.account_status is not None else row["account_status"]
    phone = payload.phone.strip() if payload.phone is not None else row["phone"]
    email = payload.email.strip() if payload.email is not None else row["email"]
    pwd_enc = encrypt_text(payload.password) if payload.password is not None and payload.password != "" else row["password_enc"]
    portal_url = payload.portal_url.strip() if payload.portal_url is not None else row["portal_url"]
    complaint = payload.complaint_reason if payload.complaint_reason is not None else row["complaint_reason"]
    freeze_until = payload.freeze_until.strip() if payload.freeze_until is not None else row["freeze_until"]
    notes = payload.notes if payload.notes is not None else row["notes"]

    conn.execute(
        """
        UPDATE developer_accounts
        SET account_status = ?, raw_status = ?, phone = ?, email = ?, password_enc = ?,
            portal_url = ?, complaint_reason = ?, freeze_until = ?, notes = ?, updated_at = ?
        WHERE id = ?
        """,
        (acc_status, acc_status, phone, email, pwd_enc, portal_url, complaint, freeze_until, notes, now, acc_id),
    )
    entity_status = recompute_entity_status(conn, row["entity_id"])
    after = {"account_status": acc_status, "freeze_until": freeze_until, "complaint_reason": complaint, "notes": notes}
    write_audit_log(
        conn, admin, "developer_account", acc_id, f"{row['full_name']} / {row['platform']}",
        "update", before, after,
        summary=f"修改 {row['full_name']} ({row['platform']}) 账号状态为 {acc_status}",
    )
    conn.commit()
    return {"id": acc_id, "account_status": acc_status, "entity_status": entity_status}


def _validate_entity_channel_plat(platform: str) -> str:
    plat = (platform or "").strip().lower()
    alias_map = {"oppo": "oppo", "vivo": "vivo", "荣耀": "rongyao", "rongyao": "rongyao", "honor": "rongyao", "华为": "huawei", "huawei": "huawei", "小米": "xiaomi", "xiaomi": "xiaomi"}
    plat = alias_map.get(plat, plat)
    if plat not in ENTITY_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"不支持的开放平台渠道: {platform}")
    return plat


@router.put("/entities/{entity_id}/channels/{platform}/status-override")
def set_entity_channel_status_override(
    entity_id: int,
    platform: str,
    payload: ChannelStatusOverrideReq,
    actor: str = Depends(_require_status_override_actor),
    conn=Depends(get_db),
):
    """为主体指定开放平台渠道设置人工自定义状态与锁定保护（支持未配置 API 的永久冻结/无法登录账号）。"""
    plat = _validate_entity_channel_plat(platform)
    ent = conn.execute("SELECT id, full_name, short_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    ensure_entity_channel_overrides_table(conn)
    manual_status = (payload.manual_status or "").strip()
    manual_locked = 1 if payload.manual_locked else 0
    freeze_until = (payload.freeze_until or "").strip()
    manual_note = (payload.manual_note or "").strip()
    sync_apps_status = (payload.sync_apps_status or "").strip()
    if sync_apps_status not in ("", "被下架冻结", "被下架", "主动下架"):
        raise HTTPException(status_code=400, detail="不支持的联动 App 状态取值")

    old_row = conn.execute(
        "SELECT * FROM entity_channel_status_overrides WHERE entity_id = ? AND platform = ?",
        (entity_id, plat),
    ).fetchone()
    before_data = dict(old_row) if old_row else {}

    if not manual_status:
        conn.execute(
            "DELETE FROM entity_channel_status_overrides WHERE entity_id = ? AND platform = ?",
            (entity_id, plat),
        )
        new_ent_status = recompute_entity_status(conn, entity_id)
        write_audit_log(
            conn,
            actor,
            "entity_channel_override",
            entity_id,
            f"{ent['short_name'] or ent['full_name']} / {PLATFORM_LABELS.get(plat, plat)}",
            "delete",
            before_data,
            {"cleared": True, "entity_status": new_ent_status},
            summary=f"清除 {ent['short_name'] or ent['full_name']} 的 {PLATFORM_LABELS.get(plat, plat)} 人工状态覆盖，恢复自动同步",
        )
        conn.commit()
        return {"ok": True, "entity_id": entity_id, "platform": plat, "override": None, "apps_synced": 0, "entity_status": new_ent_status}

    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO entity_channel_status_overrides (
            entity_id, platform, manual_status, manual_locked, freeze_until,
            manual_note, updated_by, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(entity_id, platform) DO UPDATE SET
            manual_status = excluded.manual_status,
            manual_locked = excluded.manual_locked,
            freeze_until = excluded.freeze_until,
            manual_note = excluded.manual_note,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (entity_id, plat, manual_status, manual_locked, freeze_until, manual_note, actor, now, now),
    )

    apps_synced = 0
    if sync_apps_status:
        target_group = normalize_listing_status_group(sync_apps_status)
        if freeze_until:
            cur = conn.execute(
                """
                UPDATE app_listings
                SET listing_status = ?, status_group = ?, freeze_until = ?, updated_at = ?
                WHERE entity_id = ? AND channel = ? AND status_group IN ('已上架', '审核中', '需整改', '驳回', '待验证')
                """,
                (sync_apps_status, target_group, freeze_until, now, entity_id, plat),
            )
        else:
            cur = conn.execute(
                """
                UPDATE app_listings
                SET listing_status = ?, status_group = ?, updated_at = ?
                WHERE entity_id = ? AND channel = ? AND status_group IN ('已上架', '审核中', '需整改', '驳回', '待验证')
                """,
                (sync_apps_status, target_group, now, entity_id, plat),
            )
        apps_synced = int(cur.rowcount or 0)

    new_ent_status = recompute_entity_status(conn, entity_id)
    after_data = {
        "manual_status": manual_status,
        "manual_locked": bool(manual_locked),
        "freeze_until": freeze_until,
        "manual_note": manual_note,
        "apps_synced": apps_synced,
        "entity_status": new_ent_status,
    }
    lock_txt = "并开启锁定保护" if manual_locked else "（未锁定）"
    write_audit_log(
        conn,
        actor,
        "entity_channel_override",
        entity_id,
        f"{ent['short_name'] or ent['full_name']} / {PLATFORM_LABELS.get(plat, plat)}",
        "override",
        before_data,
        after_data,
        summary=f"设置 {ent['short_name'] or ent['full_name']} 的 {PLATFORM_LABELS.get(plat, plat)} 渠道状态为「{manual_status}」{lock_txt}" + (f"（联动更新 {apps_synced} 款 App）" if apps_synced else ""),
    )
    conn.commit()
    return {
        "ok": True,
        "entity_id": entity_id,
        "platform": plat,
        "override": after_data,
        "apps_synced": apps_synced,
        "entity_status": new_ent_status,
    }


@router.delete("/entities/{entity_id}/channels/{platform}/status-override")
def clear_entity_channel_status_override(
    entity_id: int,
    platform: str,
    actor: str = Depends(_require_status_override_actor),
    conn=Depends(get_db),
):
    """清除主体指定渠道的人工自定义状态与锁定保护，恢复开放平台自动同步口径。"""
    plat = _validate_entity_channel_plat(platform)
    ent = conn.execute("SELECT id, full_name, short_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")
    ensure_entity_channel_overrides_table(conn)
    old_row = conn.execute(
        "SELECT * FROM entity_channel_status_overrides WHERE entity_id = ? AND platform = ?",
        (entity_id, plat),
    ).fetchone()
    before_data = dict(old_row) if old_row else {}
    conn.execute(
        "DELETE FROM entity_channel_status_overrides WHERE entity_id = ? AND platform = ?",
        (entity_id, plat),
    )
    new_ent_status = recompute_entity_status(conn, entity_id)
    write_audit_log(
        conn,
        actor,
        "entity_channel_override",
        entity_id,
        f"{ent['short_name'] or ent['full_name']} / {PLATFORM_LABELS.get(plat, plat)}",
        "delete",
        before_data,
        {"cleared": True, "entity_status": new_ent_status},
        summary=f"解除 {ent['short_name'] or ent['full_name']} 的 {PLATFORM_LABELS.get(plat, plat)} 人工锁定，恢复自动同步",
    )
    conn.commit()
    return {"ok": True, "entity_id": entity_id, "platform": plat, "entity_status": new_ent_status}
