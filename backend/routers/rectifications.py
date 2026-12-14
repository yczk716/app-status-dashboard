# -*- coding: utf-8 -*-
"""整改、下架与冻结台账路由。"""

import hashlib
from datetime import date, datetime
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.config import PLATFORM_LABELS
from backend.db import write_audit_log
from backend.deps import get_db, require_permission, require_view_permission
from backend.security import utcnow_iso
from backend.services.status_normalizer import normalize_channel

router = APIRouter(prefix="/api/rectifications", tags=["rectifications"])


class RectCreateReq(BaseModel):
    app_code: str = ""
    app_name: str
    entity_id: Optional[int] = None
    raw_company: str = ""
    package_name: str = ""
    channel: str
    version_name: str = ""
    version_code: str = ""
    rectify_status: str = "需整改"
    reason: str = ""
    event_time: str = ""
    freeze_until: str = ""
    notes: str = ""


class RectPatchReq(BaseModel):
    rectify_status: Optional[str] = None
    reason: Optional[str] = None
    freeze_until: Optional[str] = None
    notes: Optional[str] = None


def _calc_freeze_state(freeze_until: str) -> tuple[Optional[int], str]:
    if not freeze_until or len(freeze_until) < 10:
        return None, "无期限"
    try:
        target = datetime.strptime(freeze_until[:10], "%Y-%m-%d").date()
        diff = (target - date.today()).days
        if diff > 0:
            return diff, f"冻结中(剩{diff}天)"
        if diff == 0:
            return 0, "今日解冻"
        return diff, "已过冻结期"
    except Exception:
        return None, freeze_until


@router.get("")
def list_rectifications(
    q: str = Query(""),
    channel: str = Query(""),
    entity_id: Optional[str] = Query(None),
    freeze_state: str = Query("all", description="all / freezing / expired"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _viewer=Depends(require_view_permission("rectifications")),
    conn=Depends(get_db),
):
    clauses = []
    params: List[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(c.app_name LIKE ? OR c.package_name LIKE ? OR c.raw_company LIKE ? OR c.reason LIKE ? OR c.entity_full LIKE ?)")
        params.extend([like] * 5)
    if channel.strip():
        clauses.append("c.channel = ?")
        params.append(channel.strip())
    if entity_id is not None and entity_id.strip():
        try:
            clauses.append("c.entity_id = ?")
            params.append(int(entity_id.strip()))
        except ValueError:
            raise HTTPException(status_code=400, detail="无效的 entity_id")

    today_str = date.today().strftime("%Y-%m-%d")
    if freeze_state == "freezing":
        clauses.append("c.freeze_until != '' AND c.freeze_until >= ?")
        params.append(today_str)
    elif freeze_state == "expired":
        clauses.append("c.freeze_until != '' AND c.freeze_until < ?")
        params.append(today_str)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    cte_sql = """
        WITH combined AS (
            SELECT a.id AS id, a.id AS app_listing_id, 'app_listing' AS record_source,
                   a.sheet_name AS source_sheet, a.app_code, a.app_name, a.raw_company, a.entity_id,
                   a.package_name, a.channel,
                   COALESCE(NULLIF(a.online_version_name, ''), a.update_version_name) AS version_name,
                   COALESCE(NULLIF(a.online_version_code, ''), a.update_version_code) AS version_code,
                   CASE WHEN a.listing_status != '' THEN a.listing_status ELSE a.status_group END AS rectify_status,
                   CASE WHEN a.rectify_reason != '' THEN a.rectify_reason ELSE a.reject_reason END AS reason,
                   a.submit_time AS event_time, a.freeze_until, '' AS notes,
                   a.updated_at AS updated_at,
                   COALESCE(NULLIF(TRIM(a.submit_time), ''), NULLIF(TRIM(a.freeze_until), ''), TRIM(a.updated_at)) AS sort_time,
                   COALESCE(e.short_name, a.raw_company) AS entity_short,
                   COALESCE(e.full_name, '') AS entity_full
            FROM app_listings a
            LEFT JOIN entities e ON a.entity_id = e.id
            WHERE a.status_group IN ('需整改', '冻结拉黑', '已下架') OR a.rectify_reason != '' OR a.freeze_until != ''
        )
    """
    total = conn.execute(f"{cte_sql} SELECT COUNT(*) AS c FROM combined c {where_sql}", params).fetchone()["c"]
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        {cte_sql}
        SELECT c.*
        FROM combined c
        {where_sql}
        ORDER BY
          CASE WHEN c.sort_time != '' THEN 0 ELSE 1 END ASC,
          c.sort_time DESC,
          c.updated_at DESC,
          c.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [page_size, offset],
    ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        days_left, freeze_badge = _calc_freeze_state(d["freeze_until"])
        d["days_left"] = days_left
        d["freeze_badge"] = freeze_badge
        d["channel_label"] = PLATFORM_LABELS.get(d["channel"], d["channel"])
        items.append(d)
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.post("")
def create_rectification(payload: RectCreateReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    ch, _ = normalize_channel(payload.channel)
    now = utcnow_iso()
    dedup = hashlib.sha1(f"manual|{payload.app_name}|{payload.package_name}|{ch}|{now}".encode("utf-8")).hexdigest()[:24]
    raw_comp = payload.raw_company.strip()
    if payload.entity_id and not raw_comp:
        ent = conn.execute("SELECT short_name, full_name FROM entities WHERE id = ?", (payload.entity_id,)).fetchone()
        if ent:
            raw_comp = ent["short_name"] or ent["full_name"]
    cur = conn.execute(
        """
        INSERT INTO rectification_records (
            source_sheet, app_code, app_name, raw_company, entity_id, package_name,
            channel, version_name, version_code, rectify_status, reason,
            event_time, freeze_until, notes, dedup_key, created_at, updated_at
        ) VALUES ('手动登记', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.app_code.strip(), payload.app_name.strip(), raw_comp, payload.entity_id,
            payload.package_name.strip(), ch, payload.version_name.strip(), payload.version_code.strip(),
            payload.rectify_status.strip(), payload.reason, payload.event_time.strip() or now[:10],
            payload.freeze_until.strip(), payload.notes, dedup, now, now,
        ),
    )
    rid = cur.lastrowid
    write_audit_log(
        conn, admin, "rectification", rid, f"{payload.app_name} ({ch})",
        "create", {}, payload.model_dump(), summary=f"新增整改/下架记录：{payload.app_name} [{payload.rectify_status}]",
    )
    conn.commit()
    return {"id": rid}


@router.patch("/{rec_id}")
def update_rectification(rec_id: int, payload: RectPatchReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    row = conn.execute("SELECT * FROM rectification_records WHERE id = ?", (rec_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="整改记录不存在")
    old = dict(row)
    data = payload.model_dump(exclude_unset=True)
    if not data:
        return {"id": rec_id}
    data["updated_at"] = utcnow_iso()
    set_clause = ", ".join(f"{k} = ?" for k in data)
    conn.execute(f"UPDATE rectification_records SET {set_clause} WHERE id = ?", list(data.values()) + [rec_id])
    write_audit_log(
        conn, admin, "rectification", rec_id, f"{old['app_name']} ({old['channel']})",
        "update", {k: old.get(k) for k in data if k != "updated_at"},
        {k: data[k] for k in data if k != "updated_at"},
        summary=f"更新整改记录 #{rec_id}（{data.get('rectify_status', old['rectify_status'])}）",
    )
    conn.commit()
    return {"id": rec_id}
