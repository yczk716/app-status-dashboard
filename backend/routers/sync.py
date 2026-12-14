# -*- coding: utf-8 -*-
"""邮箱同步、开发者平台 API 同步、待审核变更队列与审计日志路由。"""

import asyncio
import json
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from backend.config import PLATFORM_LABELS
from backend.db import write_audit_log
from backend.deps import get_db, require_permission_actor
from backend.security import encrypt_text, utcnow_iso
from backend.services.email_parser import (
    apply_sync_event,
    parse_notification_email,
    reparse_pending_sync_events,
    resolve_live_event_target,
)
from backend.services.email_rules import (
    CATEGORY_LABELS,
    ensure_default_email_rules,
    evaluate_email_with_rules,
    load_active_email_rules,
    reapply_email_rules_to_inbox,
)
from backend.services.email_sync import (
    QQ_IMAP_HOST,
    QQ_IMAP_PORT,
    _now_cn_str,
    get_realtime_listener_status,
    is_qq_email,
    notify_email_watcher_reload,
    subscribe_inbox_events,
    sync_all_enabled_emails,
    sync_email_config,
    test_email_connection,
    unsubscribe_inbox_events,
)
from backend.services.platform_api import sync_platform_api_config, test_platform_api

router = APIRouter(prefix="/api", tags=["sync"])


class EmailConfigReq(BaseModel):
    name: str = "QQ统一监听邮箱"
    protocol: str = "IMAP"
    host: str = QQ_IMAP_HOST
    port: int = QQ_IMAP_PORT
    use_ssl: bool = True
    username: str
    password: str = ""
    folder: str = "INBOX"
    linked_entity_id: Optional[int] = None
    enabled: bool = True
    auto_apply: bool = True
    poll_interval_minutes: int = 0


class EmailConfigPatchReq(BaseModel):
    name: Optional[str] = None
    protocol: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    use_ssl: Optional[bool] = None
    username: Optional[str] = None
    password: Optional[str] = None
    folder: Optional[str] = None
    linked_entity_id: Optional[int] = None
    enabled: Optional[bool] = None
    auto_apply: Optional[bool] = None
    poll_interval_minutes: Optional[int] = None


class EmailParsePreviewReq(BaseModel):
    subject: str
    sender: str = ""
    recipient: str = ""
    received_at: str = ""
    body: str
    enqueue: bool = False
    apply_now: bool = False


class PlatformConfigReq(BaseModel):
    name: str
    entity_id: Optional[int] = None
    platform: str
    client_id: str
    client_secret: str = ""
    extra_config: Dict[str, Any] = {}
    enabled: bool = False
    auto_apply: bool = False
    poll_interval_minutes: int = 60


class PlatformConfigPatchReq(BaseModel):
    name: Optional[str] = None
    entity_id: Optional[int] = None
    platform: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    extra_config: Optional[Dict[str, Any]] = None
    enabled: Optional[bool] = None
    auto_apply: Optional[bool] = None
    poll_interval_minutes: Optional[int] = None


class ApplyEventReq(BaseModel):
    override_target_id: Optional[int] = None
    override_status: Optional[str] = None
    override_freeze_until: Optional[str] = None
    override_target_type: Optional[str] = None


class BatchApplyEventsReq(BaseModel):
    ids: List[int]


class BatchRejectEventsReq(BaseModel):
    ids: List[int] = []
    mode: str = "ids"


class InboxPullReq(BaseModel):
    config_id: Optional[int] = None
    max_messages: int = 25


class EmailRuleReq(BaseModel):
    name: str
    priority: int = 100
    enabled: bool = True
    match_mode: str = "any"
    sender_pattern: str = ""
    recipient_pattern: str = ""
    subject_pattern: str = ""
    body_pattern: str = ""
    exclude_pattern: str = ""
    target_channel: str = ""
    target_category: str = "other"
    target_category_label: str = ""
    target_judgment: str = ""
    notes: str = ""


class EmailRulePatchReq(BaseModel):
    name: Optional[str] = None
    priority: Optional[int] = None
    enabled: Optional[bool] = None
    match_mode: Optional[str] = None
    sender_pattern: Optional[str] = None
    recipient_pattern: Optional[str] = None
    subject_pattern: Optional[str] = None
    body_pattern: Optional[str] = None
    exclude_pattern: Optional[str] = None
    target_channel: Optional[str] = None
    target_category: Optional[str] = None
    target_category_label: Optional[str] = None
    target_judgment: Optional[str] = None
    notes: Optional[str] = None


class EmailRuleTestReq(BaseModel):
    message_id: Optional[int] = None
    sender: str = ""
    recipient: str = ""
    subject: str = ""
    body: str = ""


class EmailRuleReapplyReq(BaseModel):
    limit: int = 0


def _safe_email_cfg(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["has_password"] = bool(d.pop("password_enc", ""))
    return d


def _safe_platform_cfg(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["has_secret"] = bool(d.pop("client_secret_enc", ""))
    try:
        d["extra_config"] = json.loads(d.pop("extra_config_json", "{}") or "{}")
    except Exception:
        d["extra_config"] = {}
    return d


# ================= 邮箱同步配置 =================

@router.get("/sync/email-configs")
def list_email_configs(admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    rows = conn.execute(
        """
        SELECT c.*, e.short_name AS entity_short, e.full_name AS entity_full
        FROM email_sync_configs c
        LEFT JOIN entities e ON c.linked_entity_id = e.id
        ORDER BY c.id DESC
        """
    ).fetchall()
    rt_map = get_realtime_listener_status()
    items = []
    for r in rows:
        item = _safe_email_cfg(r)
        rt = rt_map.get(r["id"]) or {
            "state": "未启用" if not r["enabled"] else "连接中",
            "mode": "IMAP IDLE 7×24 长连接" if r["enabled"] else "已停用",
            "connected_since": "",
            "last_heartbeat_at": "",
            "last_event_at": "",
            "last_error": "",
            "total_received": 0,
        }
        item["realtime_status"] = rt
        item["realtime_state"] = rt.get("state") or ""
        item["realtime_mode"] = rt.get("mode") or ""
        items.append(item)
    return {"items": items}


@router.post("/sync/email-configs")
def create_email_config(payload: EmailConfigReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    username = payload.username.strip()
    if not is_qq_email(username):
        raise HTTPException(status_code=400, detail="仅支持接入 QQ 邮箱（@qq.com / @foxmail.com）")
    now = utcnow_iso()
    pwd_enc = encrypt_text(payload.password)
    cur = conn.execute(
        """
        INSERT INTO email_sync_configs (
            name, protocol, host, port, use_ssl, username, password_enc, folder,
            linked_entity_id, enabled, auto_apply, poll_interval_minutes, created_at, updated_at
        ) VALUES (?, 'IMAP', ?, ?, 1, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (
            payload.name.strip() or "QQ实时监听邮箱",
            QQ_IMAP_HOST,
            QQ_IMAP_PORT,
            username,
            pwd_enc,
            payload.folder.strip() or "INBOX",
            payload.linked_entity_id,
            1 if payload.enabled else 0,
            1 if payload.auto_apply else 0,
            now,
            now,
        ),
    )
    cid = cur.lastrowid
    write_audit_log(
        conn, admin, "email_config", cid, payload.name, "create", {},
        {"username": username, "host": QQ_IMAP_HOST, "mode": "realtime"},
        summary=f"新增 QQ 实时监听邮箱 {username}",
    )
    conn.commit()
    notify_email_watcher_reload()
    return {"id": cid}


@router.patch("/sync/email-configs/{cfg_id}")
def update_email_config(cfg_id: int, payload: EmailConfigPatchReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM email_sync_configs WHERE id = ?", (cfg_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮箱配置不存在")
    data = payload.model_dump(exclude_unset=True)
    if "username" in data and data["username"] is not None:
        if not is_qq_email(data["username"]):
            raise HTTPException(status_code=400, detail="仅支持接入 QQ 邮箱（@qq.com / @foxmail.com）")
    updates: Dict[str, Any] = {
        "updated_at": utcnow_iso(),
        "protocol": "IMAP",
        "host": QQ_IMAP_HOST,
        "port": QQ_IMAP_PORT,
        "use_ssl": 1,
        "poll_interval_minutes": 0,
    }
    for k in ("name", "username", "folder", "linked_entity_id"):
        if k in data and data[k] is not None:
            updates[k] = data[k].strip() if isinstance(data[k], str) else data[k]
    for b in ("enabled", "auto_apply"):
        if b in data and data[b] is not None:
            updates[b] = 1 if data[b] else 0
    if "password" in data and data["password"]:
        updates["password_enc"] = encrypt_text(data["password"])

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE email_sync_configs SET {set_clause} WHERE id = ?", list(updates.values()) + [cfg_id])
    conn.commit()
    notify_email_watcher_reload()
    return {"ok": True}


@router.delete("/sync/email-configs/{cfg_id}")
def delete_email_config(cfg_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    conn.execute("DELETE FROM email_sync_configs WHERE id = ?", (cfg_id,))
    conn.commit()
    notify_email_watcher_reload()
    return {"ok": True}


@router.post("/sync/email-configs/{cfg_id}/test")
def test_email_cfg(cfg_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM email_sync_configs WHERE id = ?", (cfg_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮箱配置不存在")
    return test_email_connection(dict(row))


@router.post("/sync/email-configs/{cfg_id}/run")
def run_email_cfg(cfg_id: int, max_messages: int = Query(50, ge=1, le=200), admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    return sync_email_config(conn, cfg_id, max_messages=max_messages)


@router.post("/sync/email-parse-preview")
def email_parse_preview(payload: EmailParsePreviewReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """在线粘贴通知邮件文本，实时测试智能解析，并可选写入待审队列或立即应用。"""
    parsed = parse_notification_email(
        subject=payload.subject,
        body=payload.body,
        sender=payload.sender,
        recipient=payload.recipient,
        received_at=payload.received_at,
        conn=conn,
    )
    event_id = None
    applied_result = None
    if payload.enqueue or payload.apply_now:
        now = utcnow_iso()
        ext_id = f"manual_paste:{uuid.uuid4().hex[:16]}"
        cur = conn.execute(
            """
            INSERT INTO sync_events (
                source_type, source_config_id, external_id, raw_subject, raw_sender,
                raw_received_at, raw_snippet, detected_platform, detected_entity_id,
                detected_app_name, detected_package_name, target_type, target_id,
                proposed_status, proposed_status_group, proposed_reason,
                proposed_freeze_until, confidence, review_state, created_at
            ) VALUES ('email', NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                ext_id, payload.subject[:200], payload.sender[:150],
                payload.received_at or now, payload.body[:800],
                parsed["detected_platform"], parsed["detected_entity_id"],
                parsed["detected_app_name"], parsed["detected_package_name"],
                parsed["target_type"], parsed["target_id"],
                parsed["proposed_status"], parsed["proposed_status_group"],
                parsed["proposed_reason"], parsed["proposed_freeze_until"],
                parsed["confidence"], now,
            ),
        )
        event_id = cur.lastrowid
        conn.commit()
        if payload.apply_now and parsed["target_id"] and parsed["proposed_status"]:
            applied_result = apply_sync_event(conn, event_id, actor=admin)

    return {"parsed": parsed, "event_id": event_id, "applied": applied_result}


# ================= 开发者平台开放 API 配置 =================

@router.get("/sync/platform-configs")
def list_platform_configs(admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    rows = conn.execute(
        """
        SELECT p.*, e.short_name AS entity_short, e.full_name AS entity_full
        FROM platform_api_configs p
        LEFT JOIN entities e ON p.entity_id = e.id
        ORDER BY p.id DESC
        """
    ).fetchall()
    return {"items": [_safe_platform_cfg(r) for r in rows]}


@router.post("/sync/platform-configs")
def create_platform_config(payload: PlatformConfigReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    now = utcnow_iso()
    sec_enc = encrypt_text(payload.client_secret)
    cur = conn.execute(
        """
        INSERT INTO platform_api_configs (
            name, entity_id, platform, client_id, client_secret_enc, extra_config_json,
            enabled, auto_apply, poll_interval_minutes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.name.strip(), payload.entity_id, payload.platform.lower().strip(),
            payload.client_id.strip(), sec_enc, json.dumps(payload.extra_config, ensure_ascii=False),
            1 if payload.enabled else 0, 1 if payload.auto_apply else 0,
            max(5, payload.poll_interval_minutes), now, now,
        ),
    )
    cid = cur.lastrowid
    write_audit_log(conn, admin, "platform_api_config", cid, payload.name, "create", {}, {"platform": payload.platform}, summary=f"新增平台 API 配置 {payload.name}")
    conn.commit()
    return {"id": cid}


@router.patch("/sync/platform-configs/{cfg_id}")
def update_platform_config(cfg_id: int, payload: PlatformConfigPatchReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM platform_api_configs WHERE id = ?", (cfg_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="平台 API 配置不存在")
    data = payload.model_dump(exclude_unset=True)
    updates: Dict[str, Any] = {"updated_at": utcnow_iso()}
    for k in ("name", "entity_id", "platform", "client_id", "poll_interval_minutes"):
        if k in data and data[k] is not None:
            updates[k] = data[k].lower() if k == "platform" else data[k]
    for b in ("enabled", "auto_apply"):
        if b in data and data[b] is not None:
            updates[b] = 1 if data[b] else 0
    if "client_secret" in data and data["client_secret"]:
        updates["client_secret_enc"] = encrypt_text(data["client_secret"])
    if "extra_config" in data and data["extra_config"] is not None:
        updates["extra_config_json"] = json.dumps(data["extra_config"], ensure_ascii=False)

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE platform_api_configs SET {set_clause} WHERE id = ?", list(updates.values()) + [cfg_id])
    conn.commit()
    return {"ok": True}


@router.delete("/sync/platform-configs/{cfg_id}")
def delete_platform_config(cfg_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    conn.execute("DELETE FROM platform_api_configs WHERE id = ?", (cfg_id,))
    conn.commit()
    return {"ok": True}


@router.post("/sync/platform-configs/{cfg_id}/test")
def test_platform_cfg(cfg_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM platform_api_configs WHERE id = ?", (cfg_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="平台 API 配置不存在")
    return test_platform_api(dict(row))


@router.post("/sync/platform-configs/{cfg_id}/run")
def run_platform_cfg(cfg_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    return sync_platform_api_config(conn, cfg_id)


# ================= 同步变更审核队列 =================

@router.get("/sync/events")
def list_sync_events(
    review_state: str = Query("pending"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    pending_count = conn.execute("SELECT COUNT(*) AS c FROM sync_events WHERE review_state = 'pending'").fetchone()["c"]
    clauses = []
    params: List[Any] = []
    if review_state and review_state != "all":
        clauses.append("s.review_state = ?")
        params.append(review_state)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = conn.execute(f"SELECT COUNT(*) AS c FROM sync_events s {where_sql}", params).fetchone()["c"]
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        SELECT s.*, COALESCE(e.short_name, e.full_name, '') AS entity_short
        FROM sync_events s
        LEFT JOIN entities e ON s.detected_entity_id = e.id
        {where_sql}
        ORDER BY COALESCE(NULLIF(s.raw_received_at, ''), s.created_at) DESC, s.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [page_size, offset],
    ).fetchall()
    items = [dict(r) for r in rows]
    from backend.services.oppo_sync import map_snapshot_to_listing_status
    from backend.services.status_normalizer import normalize_listing_status_group

    for it in items:
        it["raw_proposed_status"] = (it.get("proposed_status") or "").strip()
        live_tid, live_lbl, live_ok = resolve_live_event_target(conn, it)
        it["target_id"] = live_tid
        it["target_valid"] = live_ok
        it["target_label"] = live_lbl
        if it["raw_proposed_status"] == "权限审核可忽略":
            it["proposed_status_group"] = "可忽略"
            continue
        plat = (it.get("detected_platform") or "").strip().lower()
        if plat not in ("vivo", "oppo", "rongyao", "huawei", "xiaomi"):
            continue
        if plat == "xiaomi":
            it["proposed_status"] = "待定"
            it["proposed_status_group"] = "未提交/待定"
            continue
        pkg = (it.get("detected_package_name") or "").strip()
        aname = (it.get("detected_app_name") or "").strip()
        if not aname:
            from backend.services.email_parser import _extract_app_name_candidates
            cands = _extract_app_name_candidates(it.get("raw_subject") or "", it.get("raw_snippet") or "")
            if cands:
                aname = cands[0]
                it["detected_app_name"] = aname
        eid = it.get("detected_entity_id")
        snap_st = ""
        if pkg or aname:
            if plat == "oppo":
                if pkg:
                    sr = conn.execute(
                        "SELECT * FROM oppo_app_snapshots WHERE package_name = ? ORDER BY CASE WHEN entity_id = ? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                        (pkg, eid or -1),
                    ).fetchone()
                else:
                    sr = None
                if not sr and aname:
                    sr = conn.execute(
                        "SELECT * FROM oppo_app_snapshots WHERE app_name = ? ORDER BY CASE WHEN entity_id = ? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                        (aname, eid or -1),
                    ).fetchone()
                if sr:
                    snap_st = map_snapshot_to_listing_status(dict(sr)) or ""
            else:
                if pkg:
                    sr = conn.execute(
                        "SELECT listing_status FROM channel_app_snapshots WHERE platform = ? AND package_name = ? ORDER BY CASE WHEN entity_id = ? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                        (plat, pkg, eid or -1),
                    ).fetchone()
                else:
                    sr = None
                if not sr and aname:
                    sr = conn.execute(
                        "SELECT listing_status FROM channel_app_snapshots WHERE platform = ? AND app_name = ? ORDER BY CASE WHEN entity_id = ? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                        (plat, aname, eid or -1),
                    ).fetchone()
                if sr:
                    snap_st = (sr["listing_status"] or "").strip()
        if snap_st:
            it["proposed_status"] = snap_st
            it["proposed_status_group"] = normalize_listing_status_group(snap_st) or "未提交/待定"
        else:
            it["proposed_status"] = "待定"
            it["proposed_status_group"] = "未提交/待定"
    return {"total": total, "pending_count": pending_count, "items": items}


@router.get("/sync/events/candidates")
def list_sync_event_candidates(
    target_type: str = Query("app_listing"),
    q: str = Query(""),
    platform: str = Query(""),
    entity_id: Optional[int] = Query(None),
    limit: int = Query(30, ge=1, le=100),
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """检索审核弹窗下拉可选的 App 上架记录或开发者账号候选列表。"""
    tt = (target_type or "app_listing").strip()
    kw = (q or "").strip()
    plat = (platform or "").strip().lower()

    if tt == "developer_account":
        clauses: List[str] = []
        params: List[Any] = []
        if plat and plat in ("oppo", "vivo", "huawei", "rongyao", "xiaomi"):
            clauses.append("d.platform = ?")
            params.append(plat)
        if entity_id:
            clauses.append("d.entity_id = ?")
            params.append(entity_id)
        if kw:
            like = f"%{kw}%"
            clauses.append(
                "(COALESCE(e.short_name,'') LIKE ? OR COALESCE(e.full_name,'') LIKE ? "
                "OR d.platform LIKE ? OR d.phone LIKE ? OR d.email LIKE ? OR d.notes LIKE ?)"
            )
            params.extend([like] * 6)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"""
            SELECT d.id, d.platform, d.account_status, d.phone, d.email, d.entity_id,
                   COALESCE(e.short_name, e.full_name, '') AS entity_short
            FROM developer_accounts d
            LEFT JOIN entities e ON d.entity_id = e.id
            {where_sql}
            ORDER BY CASE WHEN d.platform = ? THEN 0 ELSE 1 END, d.updated_at DESC, d.id DESC
            LIMIT ?
            """,
            params + [plat, limit],
        ).fetchall()
        if not rows and (plat or entity_id):
            fallback_clauses: List[str] = []
            fallback_params: List[Any] = []
            if kw:
                like = f"%{kw}%"
                fallback_clauses.append(
                    "(COALESCE(e.short_name,'') LIKE ? OR COALESCE(e.full_name,'') LIKE ? OR d.platform LIKE ? OR d.phone LIKE ? OR d.email LIKE ?)"
                )
                fallback_params.extend([like] * 5)
            fw_sql = ("WHERE " + " AND ".join(fallback_clauses)) if fallback_clauses else ""
            rows = conn.execute(
                f"""
                SELECT d.id, d.platform, d.account_status, d.phone, d.email, d.entity_id,
                       COALESCE(e.short_name, e.full_name, '') AS entity_short
                FROM developer_accounts d
                LEFT JOIN entities e ON d.entity_id = e.id
                {fw_sql}
                ORDER BY d.updated_at DESC, d.id DESC
                LIMIT ?
                """,
                fallback_params + [limit],
            ).fetchall()
        out = []
        for r in rows:
            plbl = PLATFORM_LABELS.get(r["platform"], r["platform"])
            ent = r["entity_short"] or "未知主体"
            st = r["account_status"] or "未填写"
            contact = r["phone"] or r["email"] or ""
            contact_part = f" ({contact})" if contact else ""
            out.append({
                "id": r["id"],
                "label": f"[{plbl}] {ent} 开发者账号{contact_part} · 当前:{st}",
                "platform": r["platform"],
                "entity_short": ent,
                "current_status": st,
            })
        return {"items": out}

    clauses = []
    params = []
    if plat in ("oppo", "vivo", "huawei", "rongyao", "xiaomi", "harmony"):
        if plat == "huawei":
            clauses.append("a.channel IN ('huawei', 'harmony')")
        else:
            clauses.append("a.channel = ?")
            params.append(plat)
    if entity_id:
        clauses.append("a.entity_id = ?")
        params.append(entity_id)
    if kw:
        like = f"%{kw}%"
        clauses.append(
            "(a.app_name LIKE ? OR a.package_name LIKE ? OR a.app_code LIKE ? "
            "OR COALESCE(e.short_name,'') LIKE ? OR COALESCE(e.full_name,'') LIKE ? OR a.raw_company LIKE ?)"
        )
        params.extend([like] * 6)

    def _query_apps(w_sql: str, p_list: List[Any]):
        return conn.execute(
            f"""
            SELECT a.id, a.app_name, a.package_name, a.channel, a.listing_status, a.status_group,
                   COALESCE(e.short_name, e.full_name, a.raw_company, '') AS entity_short
            FROM app_listings a
            LEFT JOIN entities e ON a.entity_id = e.id
            {w_sql}
            ORDER BY CASE WHEN a.entity_id = ? THEN 0 ELSE 1 END,
                     CASE WHEN a.channel = ? THEN 0 ELSE 1 END,
                     a.updated_at DESC, a.id DESC
            LIMIT ?
            """,
            p_list + [entity_id or -1, plat, limit],
        ).fetchall()

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = _query_apps(where_sql, params)
    if not rows and (plat or entity_id):
        # 放宽平台/主体过滤再检索，确保手动搜索必能找到目标记录
        fallback_clauses: List[str] = []
        fallback_params: List[Any] = []
        if kw:
            like = f"%{kw}%"
            fallback_clauses.append(
                "(a.app_name LIKE ? OR a.package_name LIKE ? OR a.app_code LIKE ? "
                "OR COALESCE(e.short_name,'') LIKE ? OR COALESCE(e.full_name,'') LIKE ? OR a.raw_company LIKE ?)"
            )
            fallback_params.extend([like] * 6)
        fw_sql = ("WHERE " + " AND ".join(fallback_clauses)) if fallback_clauses else ""
        rows = _query_apps(fw_sql, fallback_params)

    out = []
    for r in rows:
        ch_lbl = PLATFORM_LABELS.get(r["channel"], r["channel"])
        pkg_lbl = r["package_name"] or "-"
        ent_lbl = r["entity_short"] or "未知主体"
        st_lbl = r["listing_status"] or "未填写"
        out.append({
            "id": r["id"],
            "label": f"[{ch_lbl}] {r['app_name']} · {pkg_lbl} · {ent_lbl} (当前:{st_lbl})",
            "channel": r["channel"],
            "app_name": r["app_name"],
            "package_name": r["package_name"],
            "entity_short": ent_lbl,
            "current_status": st_lbl,
            "status_group": r["status_group"],
        })
    return {"items": out}


@router.post("/sync/events/{event_id}/apply")
def apply_event_endpoint(event_id: int, payload: ApplyEventReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    try:
        return apply_sync_event(
            conn,
            event_id,
            actor=admin,
            override_target_id=payload.override_target_id,
            override_status=payload.override_status,
            override_freeze_until=payload.override_freeze_until,
            override_target_type=payload.override_target_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/sync/events/{event_id}/reject")
def reject_event_endpoint(event_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    row = conn.execute("SELECT id FROM sync_events WHERE id = ?", (event_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="同步事件不存在")
    conn.execute(
        "UPDATE sync_events SET review_state = 'rejected', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
        (admin, utcnow_iso(), event_id),
    )
    conn.commit()
    return {"ok": True}


@router.post("/sync/events/batch-apply")
def batch_apply_events(payload: BatchApplyEventsReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    applied = 0
    failed = []
    skipped = 0
    for eid in payload.ids[:100]:
        ev = conn.execute("SELECT proposed_status FROM sync_events WHERE id = ?", (eid,)).fetchone()
        if ev and (ev["proposed_status"] or "") == "权限审核可忽略":
            skipped += 1
            continue
        try:
            apply_sync_event(conn, eid, actor=admin)
            applied += 1
        except Exception as exc:
            failed.append({"id": eid, "error": str(exc)})
    return {"ok": True, "applied": applied, "failed": failed, "skipped": skipped}


@router.post("/sync/events/batch-reject")
def batch_reject_events(payload: BatchRejectEventsReq, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """批量忽略勾选项，或一键清理权限审核/活动营销/ICP备案等噪声待审通知。"""
    now = utcnow_iso()
    if (payload.mode or "").strip().lower() == "noise":
        cur = conn.execute(
            """
            UPDATE sync_events
            SET review_state = 'rejected', reviewed_by = ?, reviewed_at = ?
            WHERE review_state = 'pending'
              AND (
                proposed_status IN ('', '权限审核可忽略')
                OR detected_platform IN ('icp', 'csj')
                OR raw_subject LIKE '%暖冬兑礼%'
                OR raw_subject LIKE '%暖冬礼遇%'
                OR raw_subject LIKE '%ACL权限申请%'
                OR raw_subject LIKE '%工单反馈通知%'
                OR raw_subject LIKE '%退款管理通知%'
              )
            """,
            (admin, now),
        )
        rejected = cur.rowcount or 0
        summary_msg = f"一键忽略噪声与权限通知 {rejected} 条"
    else:
        clean_ids = [int(x) for x in (payload.ids or [])[:200] if x]
        if not clean_ids:
            return {"ok": True, "rejected": 0}
        ph = ",".join("?" for _ in clean_ids)
        cur = conn.execute(
            f"""
            UPDATE sync_events
            SET review_state = 'rejected', reviewed_by = ?, reviewed_at = ?
            WHERE review_state = 'pending' AND id IN ({ph})
            """,
            [admin, now] + clean_ids,
        )
        rejected = cur.rowcount or 0
        summary_msg = f"批量忽略待审通知 {rejected} 条"

    write_audit_log(
        conn,
        admin,
        "sync_event",
        None,
        "同步变更审核队列",
        "batch_reject",
        {},
        {"mode": payload.mode, "rejected": rejected},
        summary=summary_msg,
    )
    conn.commit()
    return {"ok": True, "rejected": rejected}


@router.post("/sync/events/reparse-pending")
def reparse_pending_events(admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """按最新 5 条状态解析规则重刷全部 pending sync_events 与 inbox_messages。"""
    stats = reparse_pending_sync_events(conn)
    return {"ok": True, **stats}


# ================= 审计日志 =================

@router.get("/audit-logs")
def list_audit_logs(
    target_type: str = Query(""),
    q: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    clauses = []
    params: List[Any] = []
    if target_type.strip():
        clauses.append("target_type = ?")
        params.append(target_type.strip())
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(actor LIKE ? OR target_label LIKE ? OR summary LIKE ?)")
        params.extend([like] * 3)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = conn.execute(f"SELECT COUNT(*) AS c FROM audit_logs {where_sql}", params).fetchone()["c"]
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"SELECT * FROM audit_logs {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
        params + [page_size, offset],
    ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


# ================= 验证码收码工具与分渠道邮件归纳统计 =================

_INBOX_CHANNELS = (
    ("vivo", "vivo"),
    ("oppo", "OPPO"),
    ("rongyao", "荣耀"),
    ("huawei", "华为"),
    ("xiaomi", "小米"),
    ("csj", "穿山甲 CSJ"),
    ("icp", "备案/工信部"),
    ("other", "其他/通用"),
)


@router.get("/sync/inbox/otp")
def list_inbox_otp_codes(
    channel: str = Query(""),
    q: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    admin: str = Depends(require_permission_actor("inbox")),
    conn=Depends(get_db),
):
    """管理员专属：查询近期收到的各渠道验证码记录与邮箱状态。"""
    clauses = ["m.category = 'verification_code'"]
    params: List[Any] = []
    if channel.strip():
        clauses.append("m.channel = ?")
        params.append(channel.strip())
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(m.verification_code LIKE ? OR m.entity_name LIKE ? OR m.subject LIKE ? OR m.original_recipients LIKE ? OR m.sender LIKE ?)")
        params.extend([like] * 5)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT m.id, m.source_config_id, m.channel, m.category, m.category_label,
               m.verification_code, m.entity_id,
               COALESCE(NULLIF(m.entity_name, ''), e.short_name, e.full_name, '') AS entity_name,
               m.subject, m.sender, m.original_recipients, m.received_at, m.snippet, m.created_at
        FROM inbox_messages m
        LEFT JOIN entities e ON m.entity_id = e.id
        WHERE {where_sql}
        ORDER BY m.received_at DESC, m.id DESC
        LIMIT ?
        """,
        params + [limit],
    ).fetchall()

    cfg_stat = conn.execute(
        "SELECT COUNT(*) AS enabled_cnt, COALESCE(MAX(last_sync_at), '') AS last_sync_at FROM email_sync_configs WHERE enabled = 1"
    ).fetchone()
    total_cfg = conn.execute("SELECT COUNT(*) AS total_cnt FROM email_sync_configs").fetchone()["total_cnt"]
    rt_map = get_realtime_listener_status()
    active_watchers = [v for v in rt_map.values() if v.get("state") == "监听中"]

    return {
        "items": [dict(r) for r in rows],
        "total": len(rows),
        "enabled_mailboxes": cfg_stat["enabled_cnt"] if cfg_stat else 0,
        "total_mailboxes": total_cfg,
        "last_sync_at": cfg_stat["last_sync_at"] if cfg_stat else "",
        "realtime_listening": len(active_watchers) > 0,
        "realtime_mode": next((v.get("mode") for v in active_watchers if v.get("mode")), "IMAP IDLE 7×24 长连接"),
        "realtime_heartbeat_at": max((v.get("last_heartbeat_at") or "" for v in active_watchers), default=""),
        "realtime_states": list(rt_map.values()),
        "server_now": _now_cn_str(),
    }


@router.get("/sync/inbox/stream")
async def stream_inbox_events(
    request: Request,
    admin: str = Depends(require_permission_actor("inbox")),
):
    """SSE 实时推送流：QQ 邮箱收到新验证码或新邮件后毫秒级推送至前端。"""
    loop = asyncio.get_running_loop()
    q = subscribe_inbox_events(loop)

    async def _event_stream():
        try:
            rt_map = get_realtime_listener_status()
            active_watchers = [v for v in rt_map.values() if v.get("state") == "监听中"]
            init_payload = {
                "realtime_listening": len(active_watchers) > 0,
                "realtime_mode": next((v.get("mode") for v in active_watchers if v.get("mode")), "IMAP IDLE 7×24 长连接"),
                "realtime_heartbeat_at": max((v.get("last_heartbeat_at") or "" for v in active_watchers), default=""),
                "server_now": _now_cn_str(),
            }
            yield f"event: connected\ndata: {json.dumps(init_payload, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    rt_now = get_realtime_listener_status()
                    act_now = [v for v in rt_now.values() if v.get("state") == "监听中"]
                    ping_payload = {
                        "server_now": _now_cn_str(),
                        "realtime_listening": len(act_now) > 0,
                        "realtime_mode": next((v.get("mode") for v in act_now if v.get("mode")), "IMAP IDLE 7×24 长连接"),
                        "realtime_heartbeat_at": max((v.get("last_heartbeat_at") or "" for v in act_now), default=""),
                    }
                    yield f"event: ping\ndata: {json.dumps(ping_payload, ensure_ascii=False)}\n\n"
        finally:
            unsubscribe_inbox_events(loop, q)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/sync/inbox/pull-now")
def pull_inbox_now(
    payload: Optional[InboxPullReq] = None,
    admin: str = Depends(require_permission_actor("inbox")),
    conn=Depends(get_db),
):
    """管理员专属：立即触发全部已启用邮箱（或指定邮箱）拉取并分类归档。"""
    cid = payload.config_id if payload else None
    max_msg = min(max(1, int(payload.max_messages if payload else 25)), 100)
    return sync_all_enabled_emails(conn, max_messages=max_msg, config_id=cid)


@router.get("/sync/inbox/summary")
def get_inbox_channel_summary(admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    """管理员专属：按 vivo/OPPO/荣耀/华为/小米/其他 分渠道归纳统计邮件数量与分类拆分。"""
    today_prefix = _now_cn_str()[:10]
    rows = conn.execute(
        """
        SELECT channel, category, COUNT(*) AS cnt,
               SUM(CASE WHEN substr(received_at, 1, 10) = ? THEN 1 ELSE 0 END) AS today_cnt
        FROM inbox_messages
        GROUP BY channel, category
        """,
        (today_prefix,),
    ).fetchall()

    bucket: Dict[str, Dict[str, Any]] = {
        ch: {
            "channel": ch,
            "label": lbl,
            "total": 0,
            "business_total": 0,
            "otp_count": 0,
            "today_count": 0,
            "categories": {
                "review_result": 0,
                "compliance_offline": 0,
                "account_notice": 0,
                "verification_code": 0,
                "other": 0,
            },
        }
        for ch, lbl in _INBOX_CHANNELS
    }

    for r in rows:
        ch = r["channel"] if r["channel"] in bucket else "other"
        cat = r["category"] if r["category"] in bucket[ch]["categories"] else "other"
        cnt = int(r["cnt"] or 0)
        tcnt = int(r["today_cnt"] or 0)
        bucket[ch]["total"] += cnt
        bucket[ch]["today_count"] += tcnt
        bucket[ch]["categories"][cat] += cnt
        if cat == "verification_code":
            bucket[ch]["otp_count"] += cnt
        else:
            bucket[ch]["business_total"] += cnt

    channels = [bucket[ch] for ch, _ in _INBOX_CHANNELS]

    month_rows = conn.execute(
        """
        SELECT substr(received_at, 1, 7) AS month,
               COUNT(*) AS total,
               SUM(CASE WHEN category != 'verification_code' THEN 1 ELSE 0 END) AS business_total,
               SUM(CASE WHEN category = 'verification_code' THEN 1 ELSE 0 END) AS otp_count,
               SUM(CASE WHEN category = 'compliance_offline' THEN 1 ELSE 0 END) AS compliance_offline,
               SUM(CASE WHEN category = 'review_result' THEN 1 ELSE 0 END) AS review_result,
               SUM(CASE WHEN category = 'account_notice' THEN 1 ELSE 0 END) AS account_notice
        FROM inbox_messages
        WHERE length(received_at) >= 7
        GROUP BY substr(received_at, 1, 7)
        ORDER BY month DESC
        LIMIT 12
        """
    ).fetchall()

    ent_rows = conn.execute(
        """
        SELECT m.entity_id,
               COALESCE(NULLIF(m.entity_name, ''), e.short_name, e.full_name, '') AS entity_name,
               COUNT(*) AS total,
               SUM(CASE WHEN m.category != 'verification_code' THEN 1 ELSE 0 END) AS business_total,
               SUM(CASE WHEN m.category = 'review_result' THEN 1 ELSE 0 END) AS review_result,
               SUM(CASE WHEN m.category = 'compliance_offline' THEN 1 ELSE 0 END) AS compliance_offline,
               SUM(CASE WHEN m.category = 'account_notice' THEN 1 ELSE 0 END) AS account_notice,
               SUM(CASE WHEN m.category = 'verification_code' THEN 1 ELSE 0 END) AS otp_count
        FROM inbox_messages m
        LEFT JOIN entities e ON m.entity_id = e.id
        WHERE COALESCE(NULLIF(m.entity_name, ''), e.short_name, e.full_name, '') != ''
        GROUP BY COALESCE(NULLIF(m.entity_name, ''), e.short_name, e.full_name, '')
        ORDER BY business_total DESC, total DESC
        LIMIT 20
        """
    ).fetchall()

    risk_rows = conn.execute(
        """
        SELECT m.channel,
               COALESCE(NULLIF(m.app_name, ''), m.package_name) AS app_label,
               MAX(m.package_name) AS package_name,
               SUM(CASE WHEN m.category = 'compliance_offline' THEN 1 ELSE 0 END) AS risk_count,
               SUM(CASE WHEN m.category = 'review_result' THEN 1 ELSE 0 END) AS review_count,
               COUNT(*) AS total_alerts
        FROM inbox_messages m
        WHERE m.category IN ('compliance_offline', 'review_result')
          AND (m.package_name != '' OR (
              m.app_name != ''
              AND m.app_name NOT LIKE 'http%'
              AND m.app_name NOT LIKE '%个人信息保护%'
              AND m.app_name NOT LIKE '%中华人民共和国%'
              AND m.app_name NOT LIKE '%驳回原因%'
              AND m.app_name NOT LIKE '%管理办法%'
          ))
        GROUP BY m.channel, app_label
        ORDER BY risk_count DESC, total_alerts DESC
        LIMIT 15
        """
    ).fetchall()

    dr = conn.execute(
        "SELECT COALESCE(MIN(NULLIF(received_at, '')), '') AS min_at, COALESCE(MAX(NULLIF(received_at, '')), '') AS max_at FROM inbox_messages"
    ).fetchone()

    by_judgment = [
        dict(r)
        for r in conn.execute(
            """
            SELECT COALESCE(NULLIF(judgment_label, ''), NULLIF(category_label, ''), '未判定') AS judgment_label,
                   COUNT(*) AS cnt
            FROM inbox_messages
            GROUP BY COALESCE(NULLIF(judgment_label, ''), NULLIF(category_label, ''), '未判定')
            ORDER BY cnt DESC
            LIMIT 25
            """
        ).fetchall()
    ]
    by_category_label = [
        dict(r)
        for r in conn.execute(
            """
            SELECT COALESCE(NULLIF(category_label, ''), '其他通知') AS category_label,
                   COUNT(*) AS cnt
            FROM inbox_messages
            GROUP BY COALESCE(NULLIF(category_label, ''), '其他通知')
            ORDER BY cnt DESC
            LIMIT 25
            """
        ).fetchall()
    ]
    ensure_default_email_rules(conn)
    rules_count = conn.execute("SELECT COUNT(*) FROM email_classification_rules").fetchone()[0]
    active_rules_count = conn.execute("SELECT COUNT(*) FROM email_classification_rules WHERE enabled = 1").fetchone()[0]

    return {
        "channels": channels,
        "total_messages": sum(x["total"] for x in channels),
        "total_otp": sum(x["otp_count"] for x in channels),
        "total_business": sum(x["business_total"] for x in channels),
        "today_total": sum(x["today_count"] for x in channels),
        "by_month": [dict(r) for r in month_rows],
        "top_entities": [dict(r) for r in ent_rows],
        "top_risk_apps": [dict(r) for r in risk_rows],
        "by_judgment": by_judgment,
        "by_category_label": by_category_label,
        "rules_count": rules_count,
        "active_rules_count": active_rules_count,
        "date_range": {"min_at": dr["min_at"] if dr else "", "max_at": dr["max_at"] if dr else ""},
        "server_now": _now_cn_str(),
    }


@router.get("/sync/inbox/messages")
def list_inbox_messages(
    channel: str = Query(""),
    category: str = Query(""),
    category_label: str = Query(""),
    judgment_label: str = Query(""),
    rule_id: Optional[int] = Query(None),
    entity_id: Optional[int] = Query(None),
    include_otp: bool = Query(False),
    q: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    admin: str = Depends(require_permission_actor("inbox")),
    conn=Depends(get_db),
):
    """管理员专属：按渠道、自定义归类、判定结果及规则筛选独立归档邮件列表。"""
    clauses: List[str] = []
    params: List[Any] = []

    if channel.strip():
        clauses.append("m.channel = ?")
        params.append(channel.strip())
    if category.strip():
        clauses.append("m.category = ?")
        params.append(category.strip())
    elif not include_otp and not category_label.strip() and not judgment_label.strip() and rule_id is None:
        clauses.append("m.category != 'verification_code'")
    if category_label.strip():
        clauses.append("m.category_label = ?")
        params.append(category_label.strip())
    if judgment_label.strip():
        clauses.append("m.judgment_label = ?")
        params.append(judgment_label.strip())
    if rule_id is not None:
        clauses.append("m.matched_rule_id = ?")
        params.append(rule_id)
    if entity_id is not None:
        clauses.append("m.entity_id = ?")
        params.append(entity_id)
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append(
            "(m.subject LIKE ? OR m.snippet LIKE ? OR m.sender LIKE ? OR m.original_recipients LIKE ? "
            "OR m.entity_name LIKE ? OR m.app_name LIKE ? OR m.package_name LIKE ? "
            "OR m.judgment_label LIKE ? OR m.category_label LIKE ? OR m.matched_rule_name LIKE ? OR m.body_text LIKE ?)"
        )
        params.extend([like] * 11)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = conn.execute(f"SELECT COUNT(*) AS c FROM inbox_messages m {where_sql}", params).fetchone()["c"]
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        SELECT m.id, m.source_config_id, m.channel, m.category, m.category_label,
               m.verification_code, m.entity_id,
               COALESCE(NULLIF(m.entity_name, ''), e.short_name, e.full_name, '') AS entity_name,
               m.app_name, m.package_name, m.proposed_status, m.subject, m.sender,
               m.original_recipients, m.received_at, m.snippet, m.linked_sync_event_id,
               m.matched_rule_id, m.matched_rule_name,
               COALESCE(NULLIF(m.judgment_label, ''), m.category_label, '') AS judgment_label
        FROM inbox_messages m
        LEFT JOIN entities e ON m.entity_id = e.id
        {where_sql}
        ORDER BY m.received_at DESC, m.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [page_size, offset],
    ).fetchall()

    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


@router.get("/sync/inbox/messages/{msg_id}")
def get_inbox_message_detail(msg_id: int, admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    """管理员专属：读取单封归档邮件完整正文、转发头与规则判定详情。"""
    row = conn.execute(
        """
        SELECT m.*, COALESCE(NULLIF(m.entity_name, ''), e.short_name, e.full_name, '') AS entity_full_label
        FROM inbox_messages m
        LEFT JOIN entities e ON m.entity_id = e.id
        WHERE m.id = ?
        """,
        (msg_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮件记录不存在")
    return dict(row)


@router.get("/sync/inbox/rules")
def list_email_rules(admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    """获取全部自定义邮件归类与判定规则。"""
    ensure_default_email_rules(conn)
    rows = conn.execute(
        "SELECT * FROM email_classification_rules ORDER BY priority ASC, id ASC"
    ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/sync/inbox/rules")
def create_email_rule(payload: EmailRuleReq, admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="规则名称不能为空")
    if not any(
        (payload.sender_pattern.strip(), payload.recipient_pattern.strip(), payload.subject_pattern.strip(), payload.body_pattern.strip())
    ):
        raise HTTPException(status_code=400, detail="至少填写一项匹配条件（发件人/收件人/主题/正文）")

    now = utcnow_iso()
    cat = (payload.target_category or "other").strip() or "other"
    cat_label = payload.target_category_label.strip() or CATEGORY_LABELS.get(cat, "其他通知")
    judgment = payload.target_judgment.strip() or cat_label
    mode = "all" if (payload.match_mode or "").strip().lower() == "all" else "any"

    cur = conn.execute(
        """
        INSERT INTO email_classification_rules (
            name, priority, enabled, match_mode,
            sender_pattern, recipient_pattern, subject_pattern, body_pattern, exclude_pattern,
            target_channel, target_category, target_category_label, target_judgment,
            notes, hit_count, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (
            name,
            int(payload.priority or 100),
            1 if payload.enabled else 0,
            mode,
            payload.sender_pattern.strip(),
            payload.recipient_pattern.strip(),
            payload.subject_pattern.strip(),
            payload.body_pattern.strip(),
            payload.exclude_pattern.strip(),
            payload.target_channel.strip(),
            cat,
            cat_label,
            judgment,
            payload.notes.strip(),
            now,
            now,
        ),
    )
    rid = cur.lastrowid
    write_audit_log(conn, admin, "email_rule", rid, name, "create", {}, {"category_label": cat_label, "judgment": judgment}, summary=f"新建邮件规则：{name}")
    conn.commit()
    return {"ok": True, "id": rid}


@router.patch("/sync/inbox/rules/{rule_id}")
def update_email_rule(rule_id: int, payload: EmailRulePatchReq, admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM email_classification_rules WHERE id = ?", (rule_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="规则不存在")

    fields: Dict[str, Any] = {}
    for col in (
        "name", "priority", "match_mode",
        "sender_pattern", "recipient_pattern", "subject_pattern", "body_pattern", "exclude_pattern",
        "target_channel", "target_category", "target_category_label", "target_judgment", "notes",
    ):
        val = getattr(payload, col)
        if val is not None:
            fields[col] = val.strip() if isinstance(val, str) else int(val)
    if payload.enabled is not None:
        fields["enabled"] = 1 if payload.enabled else 0
    if "match_mode" in fields:
        fields["match_mode"] = "all" if str(fields["match_mode"]).lower() == "all" else "any"
    if fields:
        fields["updated_at"] = utcnow_iso()
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE email_classification_rules SET {sets} WHERE id = ?", list(fields.values()) + [rule_id])
        conn.commit()
    return {"ok": True}


@router.delete("/sync/inbox/rules/{rule_id}")
def delete_email_rule(rule_id: int, admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    row = conn.execute("SELECT id, name FROM email_classification_rules WHERE id = ?", (rule_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="规则不存在")
    conn.execute("UPDATE inbox_messages SET matched_rule_id = NULL, matched_rule_name = '' WHERE matched_rule_id = ?", (rule_id,))
    conn.execute("DELETE FROM email_classification_rules WHERE id = ?", (rule_id,))
    write_audit_log(conn, admin, "email_rule", rule_id, row["name"], "delete", {}, {}, summary=f"删除邮件规则：{row['name']}")
    conn.commit()
    return {"ok": True}


@router.post("/sync/inbox/rules/test")
def test_email_rules(payload: EmailRuleTestReq, admin: str = Depends(require_permission_actor("inbox")), conn=Depends(get_db)):
    """针对指定归档邮件 ID 或测试文本试跑自定义归类与判定规则。"""
    sender = payload.sender
    recipient = payload.recipient
    subject = payload.subject
    body = payload.body
    default_parsed: Dict[str, Any] = {}

    if payload.message_id:
        m = conn.execute("SELECT * FROM inbox_messages WHERE id = ?", (payload.message_id,)).fetchone()
        if not m:
            raise HTTPException(status_code=404, detail="邮件记录不存在")
        sender = sender or (m["sender"] or "")
        recipient = recipient or (m["original_recipients"] or "")
        subject = subject or (m["subject"] or "")
        body = body or (m["body_text"] or m["snippet"] or "")
        default_parsed = {
            "channel": m["channel"] or "other",
            "category": m["category"] or "other",
            "category_label": m["category_label"] or "",
            "proposed_status": m["proposed_status"] or "",
        }
    else:
        default_parsed = parse_notification_email(
            subject=subject,
            body=body,
            sender=sender,
            recipient=recipient,
            conn=conn,
        )

    rules = load_active_email_rules(conn)
    result = evaluate_email_with_rules(
        rules,
        sender=sender,
        recipient=recipient,
        subject=subject,
        body=body,
        default_parsed=default_parsed,
    )
    return {"ok": True, "result": result}


@router.post("/sync/inbox/rules/reapply")
def reapply_email_rules_endpoint(
    payload: Optional[EmailRuleReapplyReq] = None,
    admin: str = Depends(require_permission_actor("inbox")),
    conn=Depends(get_db),
):
    """一键按当前自定义规则重算历史归档邮件的归类与判定结果。"""
    lim = int(payload.limit) if payload else 0
    stats = reapply_email_rules_to_inbox(conn, limit=lim)
    write_audit_log(
        conn,
        admin,
        "email_rule",
        None,
        "独立邮件规则引擎",
        "reapply",
        {},
        stats,
        summary=f"按规则重算邮件：扫描 {stats['scanned']}，命中规则 {stats['matched']}，更新 {stats['updated']}",
    )
    conn.commit()
    return {"ok": True, **stats}
