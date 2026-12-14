# -*- coding: utf-8 -*-
"""OPPO 官方 OpenAPI 纯只读全自动同步路由（32 主体 7x24 托管）。"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.db import write_audit_log
from backend.deps import get_db, require_permission_actor
from backend.security import decrypt_text, encrypt_text, mask_email, mask_phone, utcnow_iso
from backend.services.oppo_sync import (
    sync_all_configured_oppo_entities,
    sync_oppo_entity_openapi,
    test_oppo_openapi_credentials,
)

router = APIRouter(prefix="/api/sync/oppo", tags=["oppo_sync"])


class OppoOpenApiConfigReq(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    enabled: bool = True
    poll_interval_minutes: int = 30
    sync_now: bool = False


class OppoOpenApiTestReq(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    sample_pkg: str = ""


@router.get("/overview")
def get_oppo_overview(admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """返回全部配置了 OPPO 开发者账号的主体 OpenAPI 接入进度与快照统计。"""
    rows = conn.execute(
        """
        SELECT e.id AS entity_id, e.full_name, e.short_name, e.entity_status,
               d.phone, d.email,
               o.dev_id, o.company_name, o.client_id, o.client_secret_enc,
               o.sync_mode, o.session_status,
               o.last_sync_at, o.last_sync_summary, o.last_error,
               o.total_apps, o.online_apps, o.reviewing_apps, o.rejected_apps, o.frozen_apps, o.offline_apps,
               o.enabled, o.poll_interval_minutes,
               (SELECT COUNT(*) FROM app_listings a WHERE a.entity_id = e.id AND a.channel = 'oppo') AS db_oppo_count
        FROM developer_accounts d
        JOIN entities e ON d.entity_id = e.id
        LEFT JOIN oppo_sync_accounts o ON o.entity_id = e.id
        WHERE d.platform = 'oppo'
        ORDER BY e.id ASC
        """
    ).fetchall()

    items = []
    configured_entities = 0
    synced_entities = 0
    total_apps = 0
    total_online = 0
    total_reviewing = 0
    total_rejected = 0
    total_frozen = 0

    for r in rows:
        has_creds = bool((r["client_id"] or "").strip() and (r["client_secret_enc"] or "").strip())
        if has_creds:
            configured_entities += 1
        if r["last_sync_at"]:
            synced_entities += 1
        total_apps += r["total_apps"] or 0
        total_online += r["online_apps"] or 0
        total_reviewing += r["reviewing_apps"] or 0
        total_rejected += r["rejected_apps"] or 0
        total_frozen += r["frozen_apps"] or 0

        items.append({
            "entity_id": r["entity_id"],
            "full_name": r["full_name"],
            "short_name": r["short_name"] or r["full_name"],
            "entity_status": r["entity_status"],
            "phone_masked": mask_phone(r["phone"]),
            "email_masked": mask_email(r["email"]),
            "dev_id": r["dev_id"] or "",
            "client_id": r["client_id"] or "",
            "has_credentials": has_creds,
            "sync_mode": r["sync_mode"] or "openapi",
            "session_status": r["session_status"] or ("待同步" if has_creds else "未配置"),
            "last_sync_at": r["last_sync_at"] or "",
            "last_sync_summary": r["last_sync_summary"] or "",
            "last_error": r["last_error"] or "",
            "total_apps": r["total_apps"] or 0,
            "online_apps": r["online_apps"] or 0,
            "reviewing_apps": r["reviewing_apps"] or 0,
            "rejected_apps": r["rejected_apps"] or 0,
            "frozen_apps": r["frozen_apps"] or 0,
            "offline_apps": r["offline_apps"] or 0,
            "enabled": bool(r["enabled"]),
            "poll_interval_minutes": r["poll_interval_minutes"] or 30,
            "db_oppo_count": r["db_oppo_count"] or 0,
        })

    return {
        "total_entities": len(items),
        "configured_entities": configured_entities,
        "synced_entities": synced_entities,
        "total_apps": total_apps,
        "total_online": total_online,
        "total_reviewing": total_reviewing,
        "total_rejected": total_rejected,
        "total_frozen": total_frozen,
        "items": items,
    }


@router.post("/entities/{entity_id}/config")
def save_entity_openapi_config(
    entity_id: int,
    payload: OppoOpenApiConfigReq,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """保存指定主体 OPPO OpenAPI 凭证（Fernet 加密），可选立即全量同步。"""
    ent = conn.execute("SELECT id, full_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    existing = conn.execute(
        "SELECT client_id, client_secret_enc FROM oppo_sync_accounts WHERE entity_id = ?",
        (entity_id,),
    ).fetchone()

    client_id = payload.client_id.strip() or (existing["client_id"] if existing else "")
    secret_plain = payload.client_secret.strip()
    secret_enc = encrypt_text(secret_plain) if secret_plain else (existing["client_secret_enc"] if existing else "")

    if not client_id or not secret_enc:
        raise HTTPException(status_code=400, detail="请填写完整的 OPPO OpenAPI client_id 和 client_secret")

    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO oppo_sync_accounts (
            entity_id, dev_id, company_name, client_id, client_secret_enc,
            sync_mode, session_status, enabled, poll_interval_minutes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'openapi', '待验证', ?, ?, ?, ?)
        ON CONFLICT(entity_id) DO UPDATE SET
            dev_id = excluded.client_id,
            company_name = excluded.company_name,
            client_id = excluded.client_id,
            client_secret_enc = excluded.client_secret_enc,
            sync_mode = 'openapi',
            enabled = excluded.enabled,
            poll_interval_minutes = excluded.poll_interval_minutes,
            updated_at = excluded.updated_at
        """,
        (
            entity_id,
            client_id,
            ent["full_name"],
            client_id,
            secret_enc,
            1 if payload.enabled else 0,
            max(5, int(payload.poll_interval_minutes or 30)),
            now,
            now,
        ),
    )
    write_audit_log(
        conn,
        admin,
        "oppo_sync_account",
        entity_id,
        ent["full_name"],
        "update",
        {},
        {"client_id": client_id, "enabled": payload.enabled, "poll_interval_minutes": payload.poll_interval_minutes},
        now,
    )
    conn.commit()

    sync_res = None
    if payload.sync_now:
        try:
            sync_res = sync_oppo_entity_openapi(conn, entity_id, actor=f"oppo_cfg:{admin}")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"凭证已保存，但立即同步失败：{exc}")
    return {"ok": True, "sync_result": sync_res}


@router.post("/entities/{entity_id}/test")
def test_entity_openapi_config(
    entity_id: int,
    payload: Optional[OppoOpenApiTestReq] = None,
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """验证指定主体 OPPO OpenAPI client_id/client_secret 是否有效，并探测一个库内包名。"""
    ent = conn.execute("SELECT id, full_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    existing = conn.execute(
        "SELECT client_id, client_secret_enc FROM oppo_sync_accounts WHERE entity_id = ?",
        (entity_id,),
    ).fetchone()

    cid = (payload.client_id.strip() if payload and payload.client_id else "") or (existing["client_id"] if existing else "")
    csec = (payload.client_secret.strip() if payload and payload.client_secret else "") or (
        decrypt_text(existing["client_secret_enc"]) if existing and existing["client_secret_enc"] else ""
    )
    if not cid or not csec:
        raise HTTPException(status_code=400, detail="请先填入 client_id 和 client_secret")

    sample_pkg = payload.sample_pkg.strip() if payload and payload.sample_pkg else ""
    if not sample_pkg:
        row = conn.execute(
            "SELECT package_name FROM app_listings WHERE entity_id = ? AND channel = 'oppo' AND package_name != '' LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row:
            sample_pkg = row["package_name"]

    try:
        res = test_oppo_openapi_credentials(cid, csec, sample_pkg=sample_pkg)
        if existing:
            conn.execute(
                "UPDATE oppo_sync_accounts SET session_status = '正常', last_error = '', updated_at = ? WHERE entity_id = ?",
                (utcnow_iso(), entity_id),
            )
            conn.commit()
        return res
    except Exception as exc:
        if existing:
            conn.execute(
                "UPDATE oppo_sync_accounts SET session_status = '异常', last_error = ?, updated_at = ? WHERE entity_id = ?",
                (str(exc)[:500], utcnow_iso(), entity_id),
            )
            conn.commit()
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/entities/{entity_id}/run")
def run_entity_openapi_sync(entity_id: int, admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """立即对指定主体执行一次全量 OPPO OpenAPI 只读同步。"""
    try:
        return sync_oppo_entity_openapi(conn, entity_id, actor=f"oppo_run:{admin}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"OPPO OpenAPI 同步失败: {exc}")


@router.post("/run-all")
def run_all_openapi_sync(admin: str = Depends(require_permission_actor("sync")), conn=Depends(get_db)):
    """一键并发同步全部已配置 OpenAPI 凭证的 OPPO 主体。"""
    return sync_all_configured_oppo_entities(conn, actor=f"oppo_run_all:{admin}", only_enabled=False)


@router.get("/entities/{entity_id}/snapshots")
def list_entity_oppo_snapshots(
    entity_id: int,
    q: str = Query(""),
    online_status: str = Query(""),
    audit_status: str = Query(""),
    admin: str = Depends(require_permission_actor("sync")),
    conn=Depends(get_db),
):
    """查询指定主体的 OPPO OpenAPI 快照全量明细（在架/审核/时间/原因/修改建议/隐私报告）。"""
    ent = conn.execute("SELECT id, full_name, short_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise HTTPException(status_code=404, detail="主体不存在")

    acc = conn.execute(
        """
        SELECT dev_id, company_name, client_id, sync_mode, session_status, last_sync_at, last_sync_summary,
               last_error, total_apps, online_apps, reviewing_apps, rejected_apps, frozen_apps, offline_apps,
               enabled, poll_interval_minutes
        FROM oppo_sync_accounts WHERE entity_id = ?
        """,
        (entity_id,),
    ).fetchone()

    clauses = ["entity_id = ?"]
    params = [entity_id]
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(app_name LIKE ? OR package_name LIKE ? OR app_id LIKE ? OR reject_reason LIKE ? OR modify_advice LIKE ?)")
        params.extend([like, like, like, like, like])
    if online_status.strip():
        clauses.append("online_status = ?")
        params.append(online_status.strip())
    if audit_status.strip():
        clauses.append("audit_status_name = ?")
        params.append(audit_status.strip())

    rows = conn.execute(
        f"""
        SELECT id, entity_id, dev_id, app_id, app_name, package_name,
               audit_status, audit_status_name, latest_version_name, latest_version_code,
               online_status, online_version_name, online_version_code, online_time, is_freeze,
               operation_time, reject_reason, modify_advice, privacy_report_url, extracted_app_code, synced_at
        FROM oppo_app_snapshots
        WHERE {" AND ".join(clauses)}
        ORDER BY COALESCE(NULLIF(operation_time, ''), synced_at) DESC, id DESC
        """,
        params,
    ).fetchall()

    return {
        "entity": dict(ent),
        "account_summary": dict(acc) if acc else None,
        "total": len(rows),
        "items": [dict(r) for r in rows],
    }
