# -*- coding: utf-8 -*-
"""OPPO 官方开放平台 OpenAPI 纯只读全自动同步引擎。

仅调用 OPPO 官方只读查询接口（https://oop-openapi-cn.heytapmobi.com）：
- GET /developer/v1/token
- GET /resource/v1/app/info

严禁调用任何发布、提交审核、修改、删除或上下架接口。
"""

import hashlib
import hmac
import html
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx

from backend.db import is_entity_channel_locked, recompute_entity_status, write_audit_log
from backend.security import decrypt_text, utcnow_iso
from backend.services.status_normalizer import normalize_listing_status_group

OPPO_OPENAPI_BASE = "https://oop-openapi-cn.heytapmobi.com"

OPPO_AUDIT_STATUS_MAP: Dict[str, str] = {
    "0": "未发布",
    "1": "审核中",
    "2": "审核通过",
    "3": "审核不通过",
    "4": "运营审核中",
    "5": "运营审核不通过",
    "6": "运营通过",
    "7": "定时发布",
    "00": "资质审核中",
    "11": "资质审核通过",
    "-11": "资质审核不通过",
    "22": "已冻结",
    "111": "上线",
    "222": "下线",
    "444": "审核不通过",
    "-22": "报备提交成功",
    "44": "报备提交成功",
    "55": "报备提交成功",
}


def _strip_html(val: Any) -> str:
    """将 OPPO 富文本 HTML 与转义换行转为可读纯文本。"""
    if val is None:
        return ""
    s = str(val).strip()
    if not s or s == "---":
        return ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    lines = [ln.strip() for ln in s.splitlines() if ln.strip() and ln.strip() != "---"]
    return "\n".join(lines).strip()


def _parse_php_serialized_texts(raw: Any) -> List[str]:
    """兼容解析 OPPO偶发返回的 PHP 序列化原因字符串（如 a:1:{i:0;s:123:"...";}）。"""
    if raw is None:
        return []
    s = str(raw).strip()
    if not s:
        return []
    if re.match(r"^(?:a:\d+:\{|s:\d+:)", s):
        extracted = re.findall(r's:\d+:"(.*?)";', s, flags=re.S)
        if extracted:
            return [x for x in extracted if x.strip()]
    return [s]


def _dedup_join(parts: List[str]) -> str:
    seen = set()
    cleaned: List[str] = []
    for p in parts:
        txt = _strip_html(p)
        if not txt or txt in seen:
            continue
        seen.add(txt)
        cleaned.append(txt)
    return "\n".join(cleaned)


def _norm_oppo_time(raw: Any) -> str:
    """规范化 OPPO 时间字符串（如 '2026年11月23日 15:28:15' -> '2026-11-23 15:28:15'）。"""
    if not raw:
        return ""
    s = str(raw).strip()
    m = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日\s*(.*)$", s)
    if m:
        rest = m.group(4).strip()
        ymd = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        return f"{ymd} {rest}".strip()
    return s[:32]


def _extract_app_code_from_url(url_val: Any) -> str:
    if not url_val:
        return ""
    s = str(url_val).strip()
    try:
        qs = parse_qs(urlparse(s).query)
        vals = qs.get("appCode") or qs.get("appcode")
        if vals and str(vals[0]).strip():
            return str(vals[0]).strip()
    except Exception:
        pass
    m = re.search(r"[?&]appCode=([^&#]+)", s, flags=re.I)
    return m.group(1).strip() if m else ""


def sign_oppo_query(client_secret: str, params: Dict[str, Any]) -> str:
    """按 OPPO OpenAPI 规范对查询参数做 ASCII 排序并计算 HMAC-SHA256 签名。"""
    canonical = "&".join(
        f"{k}={params[k]}"
        for k in sorted(params.keys())
        if params[k] is not None and str(params[k]) != ""
    )
    return hmac.new(
        client_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def fetch_oppo_token(
    client_id: str,
    client_secret: str,
    http_client: Optional[httpx.Client] = None,
    base_url: str = OPPO_OPENAPI_BASE,
) -> Dict[str, Any]:
    """向 OPPO OpenAPI 获取短期 access_token（纯只读鉴权）。"""
    cid = (client_id or "").strip()
    csec = (client_secret or "").strip()
    if not cid or not csec:
        raise ValueError("OPPO client_id 和 client_secret 不能为空")

    url = f"{base_url.rstrip('/')}/developer/v1/token"
    close_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        resp = client.get(url, params={"client_id": cid, "client_secret": csec})
        resp.raise_for_status()
        payload = resp.json()
    finally:
        if close_client:
            client.close()

    errno = payload.get("errno")
    data = payload.get("data") if isinstance(payload, dict) else None
    if errno not in (0, "0", None) or not isinstance(data, dict) or not data.get("access_token"):
        msg = (payload.get("data") if isinstance(payload.get("data"), str) else None) or payload.get("msg") or str(payload)
        raise RuntimeError(f"获取 OPPO access_token 失败 (errno={errno}): {msg}")

    return {
        "access_token": str(data["access_token"]),
        "expire_in": int(data.get("expire_in") or 172800),
    }


def fetch_oppo_app_info(
    client_secret: str,
    access_token: str,
    pkg_name: str,
    http_client: httpx.Client,
    version_code: Optional[str] = None,
    base_url: str = OPPO_OPENAPI_BASE,
) -> Dict[str, Any]:
    """调用 OPPO OpenAPI /resource/v1/app/info 查询单包实时详情（只读）。"""
    params: Dict[str, Any] = {
        "access_token": access_token,
        "pkg_name": pkg_name.strip(),
        "timestamp": str(int(time.time())),
    }
    if version_code:
        params["version_code"] = str(version_code)
    params["api_sign"] = sign_oppo_query(client_secret, params)

    url = f"{base_url.rstrip('/')}/resource/v1/app/info"
    resp = http_client.get(url, params=params, timeout=15.0)
    resp.raise_for_status()
    payload = resp.json()
    return payload if isinstance(payload, dict) else {}


def _extract_openapi_reasons(info: Dict[str, Any]) -> Tuple[str, str]:
    reasons: List[str] = []
    advices: List[str] = []

    for sugg_key in ("refuse_reason_with_sugg", "freeze_reason_with_sugg"):
        items = info.get(sugg_key)
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                if it.get("reason"):
                    reasons.append(str(it["reason"]))
                if it.get("advice"):
                    advices.append(str(it["advice"]))

    if not reasons:
        if info.get("refuse_reason"):
            reasons.append(str(info["refuse_reason"]))
        if info.get("freeze_reason"):
            reasons.extend(_parse_php_serialized_texts(info["freeze_reason"]))
        if info.get("level_reason"):
            reasons.append(str(info["level_reason"]))

    if not advices:
        if info.get("refuse_advice"):
            advices.append(str(info["refuse_advice"]))
        if info.get("freeze_advice"):
            advices.append(str(info["freeze_advice"]))

    return _dedup_join(reasons), _dedup_join(advices)


def parse_oppo_openapi_info(info: Dict[str, Any]) -> Dict[str, Any]:
    """将 /resource/v1/app/info 的 data 字段标准化为系统快照结构。"""
    app_id = str(info.get("app_id") or "").strip()
    app_name = str(info.get("app_name") or "").strip()
    pkg_name = str(info.get("pkg_name") or info.get("package_name") or "").strip()

    audit_status = str(info.get("audit_status") or "").strip()
    audit_status_name = str(
        info.get("audit_status_name") or OPPO_AUDIT_STATUS_MAP.get(audit_status, audit_status) or ""
    ).strip()

    latest_ver_name = str(info.get("version_name") or "").strip()
    latest_ver_code = str(info.get("version_code") or "").strip()

    is_freeze = 1 if (str(info.get("is_freeze") or "0") == "1" or audit_status == "22") else 0
    state_val = str(info.get("state") or "").strip()

    online_items = info.get("online_info_offline_apply")
    active_online_item = None
    if isinstance(online_items, list):
        for item in online_items:
            if isinstance(item, dict) and str(item.get("online_state") or "1") == "1":
                active_online_item = item
                break
        if active_online_item is None and online_items and isinstance(online_items[0], dict):
            active_online_item = online_items[0]

    online_time = _norm_oppo_time(
        info.get("online_time")
        or (active_online_item.get("online_time") if active_online_item else "")
        or ""
    )
    operation_time = _norm_oppo_time(info.get("update_time") or online_time or info.get("offline_time") or "")

    # 判定在架状态：冻结优先 -> online_info_offline_apply/state/audit_status -> 已下架 -> 未上架
    if is_freeze:
        online_status = "已冻结"
        online_ver_name = ""
        online_ver_code = ""
    elif active_online_item is not None or state_val == "1" or audit_status == "111":
        online_status = "在架"
        if state_val == "1" or audit_status in ("2", "6", "111"):
            online_ver_name = latest_ver_name
            online_ver_code = latest_ver_code
        else:
            # 最新提交处于驳回/审核中但线上仍有旧版本在架，不误把被拒版本号写成在架版本
            online_ver_name = ""
            online_ver_code = ""
    elif state_val == "2" or audit_status == "222" or info.get("offline_time"):
        online_status = "已下架"
        online_ver_name = ""
        online_ver_code = ""
    else:
        online_status = "未上架"
        online_ver_name = ""
        online_ver_code = ""

    reject_reason, modify_advice = _extract_openapi_reasons(info)
    privacy_report_url = str(info.get("skymirror_privacy_testing_report") or "").strip()
    extracted_app_code = _extract_app_code_from_url(info.get("privacy_source_url"))

    return {
        "app_id": app_id or (f"pkg:{pkg_name}" if pkg_name else ""),
        "app_name": app_name,
        "package_name": pkg_name,
        "audit_status": audit_status,
        "audit_status_name": audit_status_name,
        "latest_version_name": latest_ver_name,
        "latest_version_code": latest_ver_code,
        "online_status": online_status,
        "online_version_name": online_ver_name,
        "online_version_code": online_ver_code,
        "online_time": online_time,
        "is_freeze": is_freeze,
        "operation_time": operation_time,
        "reject_reason": reject_reason,
        "modify_advice": modify_advice,
        "privacy_report_url": privacy_report_url,
        "extracted_app_code": extracted_app_code,
        "raw_json": json.dumps(info, ensure_ascii=False)[:12000],
    }


def map_snapshot_to_listing_status(snap: Dict[str, Any]) -> str:
    """将 OPPO 原生在架/审核快照映射为台账 listing_status 文本。"""
    if snap.get("is_freeze") or snap.get("audit_status") == "22" or snap.get("online_status") == "已冻结":
        return "被下架冻结"
    ast = snap.get("audit_status_name") or ""
    if snap.get("online_status") == "在架":
        if "不通过" in ast or "驳回" in ast:
            return "已上架（更新驳回）"
        if "审核中" in ast:
            return "已上架（更新审核中）"
        return "已上架"
    if "不通过" in ast or "驳回" in ast:
        return "驳回"
    if "审核中" in ast:
        return "审核中"
    if snap.get("online_status") == "已下架" or ast == "下线":
        return "被下架"
    if ast in ("未发布", "审核通过", "运营通过", "定时发布"):
        return ast
    return ast or "待定"


def ingest_oppo_snapshots(
    conn,
    entity_id: int,
    snapshots: List[Dict[str, Any]],
    actor: str = "oppo_openapi_sync",
    dev_id: str = "",
    checked_packages: Optional[int] = None,
    sync_mode: str = "openapi",
    auto_create_missing: bool = False,
) -> Dict[str, Any]:
    """入库 OPPO OpenAPI 快照并回写 app_listings 台账中的对应 OPPO 记录。"""
    ent = conn.execute("SELECT id, full_name, short_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise ValueError(f"未找到主体 ID={entity_id}")

    now = utcnow_iso()
    listings_updated = 0
    listings_created = 0
    app_codes_filled = 0

    for snap in snapshots:
        pkg = snap.get("package_name") or ""
        app_id = snap.get("app_id") or (f"pkg:{pkg}" if pkg else "")
        if not app_id and not pkg:
            continue

        conn.execute(
            """
            INSERT INTO oppo_app_snapshots (
                entity_id, dev_id, app_id, app_name, package_name,
                audit_status, audit_status_name, latest_version_name, latest_version_code,
                online_status, online_version_name, online_version_code, online_time, is_freeze,
                operation_time, reject_reason, modify_advice, privacy_report_url, extracted_app_code,
                raw_json, synced_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_id, app_id) DO UPDATE SET
                dev_id = excluded.dev_id,
                app_name = excluded.app_name,
                package_name = excluded.package_name,
                audit_status = excluded.audit_status,
                audit_status_name = excluded.audit_status_name,
                latest_version_name = excluded.latest_version_name,
                latest_version_code = excluded.latest_version_code,
                online_status = excluded.online_status,
                online_version_name = CASE
                    WHEN excluded.online_version_name != '' THEN excluded.online_version_name
                    WHEN excluded.online_status = '在架' THEN oppo_app_snapshots.online_version_name
                    ELSE ''
                END,
                online_version_code = CASE
                    WHEN excluded.online_version_code != '' THEN excluded.online_version_code
                    WHEN excluded.online_status = '在架' THEN oppo_app_snapshots.online_version_code
                    ELSE ''
                END,
                online_time = CASE WHEN excluded.online_time != '' THEN excluded.online_time ELSE oppo_app_snapshots.online_time END,
                is_freeze = excluded.is_freeze,
                operation_time = excluded.operation_time,
                reject_reason = excluded.reject_reason,
                modify_advice = excluded.modify_advice,
                privacy_report_url = excluded.privacy_report_url,
                extracted_app_code = excluded.extracted_app_code,
                raw_json = excluded.raw_json,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                entity_id,
                str(dev_id or ""),
                app_id,
                snap.get("app_name", ""),
                pkg,
                snap.get("audit_status", ""),
                snap.get("audit_status_name", ""),
                snap.get("latest_version_name", ""),
                snap.get("latest_version_code", ""),
                snap.get("online_status", ""),
                snap.get("online_version_name", ""),
                snap.get("online_version_code", ""),
                snap.get("online_time", ""),
                int(snap.get("is_freeze") or 0),
                snap.get("operation_time", ""),
                snap.get("reject_reason", ""),
                snap.get("modify_advice", ""),
                snap.get("privacy_report_url", ""),
                snap.get("extracted_app_code", ""),
                snap.get("raw_json", "{}"),
                now,
                now,
                now,
            ),
        )

        if not pkg:
            continue

        rows = conn.execute(
            "SELECT * FROM app_listings WHERE channel = 'oppo' AND package_name = ? AND entity_id = ?",
            (pkg, entity_id),
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT * FROM app_listings WHERE channel = 'oppo' AND package_name = ?",
                (pkg,),
            ).fetchall()

        new_listing_st = map_snapshot_to_listing_status(snap)
        new_group = normalize_listing_status_group(new_listing_st)
        ver_name = snap.get("online_version_name") or ""
        ver_code = snap.get("online_version_code") or ""
        latest_ver_name = snap.get("latest_version_name") or ""
        latest_ver_code = snap.get("latest_version_code") or ""
        combined_rect = f"【OPPO修改建议】{snap['modify_advice']}" if snap.get("modify_advice") else ""
        extracted_code = snap.get("extracted_app_code") or ""

        if rows:
            for row in rows:
                try:
                    extra = json.loads(row["extra_json"] or "{}")
                except Exception:
                    extra = {}
                extra.update({
                    "oppo_online_status": snap.get("online_status", ""),
                    "oppo_online_version": ver_name or row["online_version_name"] or "",
                    "oppo_online_time": snap.get("online_time", ""),
                    "oppo_audit_status": snap.get("audit_status_name", ""),
                    "oppo_latest_version": latest_ver_name,
                    "oppo_operation_time": snap.get("operation_time", ""),
                    "oppo_modify_advice": snap.get("modify_advice", ""),
                    "oppo_privacy_report": snap.get("privacy_report_url", ""),
                })
                if snap.get("online_status") == "在架":
                    next_online_ver = ver_name or row["online_version_name"] or ""
                    next_online_code = ver_code or row["online_version_code"] or ""
                else:
                    next_online_ver = ""
                    next_online_code = ""

                upd_ver_name = latest_ver_name or row["update_version_name"]
                upd_ver_code = latest_ver_code or row["update_version_code"]
                should_fill_code = bool(extracted_code and not (row["app_code"] or "").strip())
                if should_fill_code:
                    app_codes_filled += 1

                conn.execute(
                    """
                    UPDATE app_listings
                    SET app_id = CASE WHEN ? != '' THEN ? ELSE app_id END,
                        app_code = CASE WHEN (app_code = '' OR app_code IS NULL) AND ? != '' THEN ? ELSE app_code END,
                        listing_status = ?,
                        status_group = ?,
                        online_version_name = ?,
                        online_version_code = CASE WHEN ? != '' THEN ? ELSE online_version_code END,
                        update_version_name = ?,
                        update_version_code = ?,
                        submit_time = CASE WHEN ? != '' THEN ? ELSE submit_time END,
                        reject_reason = CASE WHEN ? != '' THEN ? ELSE reject_reason END,
                        rectify_reason = CASE WHEN ? != '' THEN ? ELSE rectify_reason END,
                        extra_json = ?,
                        last_synced_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        app_id, app_id,
                        extracted_code, extracted_code,
                        new_listing_st, new_group,
                        next_online_ver,
                        next_online_code, next_online_code,
                        upd_ver_name, upd_ver_code,
                        snap.get("operation_time", ""), snap.get("operation_time", ""),
                        snap.get("reject_reason", ""), snap.get("reject_reason", ""),
                        combined_rect, combined_rect,
                        json.dumps(extra, ensure_ascii=False),
                        now, now, row["id"],
                    ),
                )
                listings_updated += 1
        elif auto_create_missing:
            extra = {
                "oppo_online_status": snap.get("online_status", ""),
                "oppo_online_version": ver_name or latest_ver_name,
                "oppo_online_time": snap.get("online_time", ""),
                "oppo_audit_status": snap.get("audit_status_name", ""),
                "oppo_latest_version": latest_ver_name,
                "oppo_operation_time": snap.get("operation_time", ""),
                "oppo_modify_advice": snap.get("modify_advice", ""),
                "oppo_privacy_report": snap.get("privacy_report_url", ""),
            }
            conn.execute(
                """
                INSERT INTO app_listings (
                    sheet_name, sheet_type, app_code, app_name, app_id, raw_company, entity_id,
                    package_name, channel, online_version_name, online_version_code,
                    listing_status, status_group, update_version_name, update_version_code,
                    submit_time, reject_reason, rectify_reason, extra_json,
                    source_row_key, last_synced_at, created_at, updated_at
                ) VALUES ('OPPO同步新增', '商店', ?, ?, ?, ?, ?, ?, 'oppo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    extracted_code,
                    snap.get("app_name", ""),
                    app_id,
                    ent["short_name"] or ent["full_name"],
                    entity_id,
                    pkg,
                    ver_name if snap.get("online_status") == "在架" else "",
                    ver_code if snap.get("online_status") == "在架" else "",
                    new_listing_st,
                    new_group,
                    latest_ver_name,
                    latest_ver_code,
                    snap.get("operation_time", ""),
                    snap.get("reject_reason", ""),
                    combined_rect,
                    json.dumps(extra, ensure_ascii=False),
                    f"oppo_openapi|{entity_id}|{app_id}|{uuid.uuid4().hex[:8]}",
                    now, now, now,
                ),
            )
            listings_created += 1

    # 基于快照表重算该主体完整统计（包含历史已同步快照）
    snap_rows = conn.execute(
        "SELECT online_status, audit_status_name, is_freeze FROM oppo_app_snapshots WHERE entity_id = ?",
        (entity_id,),
    ).fetchall()
    total_apps = len(snap_rows)
    online_apps = sum(1 for x in snap_rows if x["online_status"] == "在架")
    reviewing_apps = sum(1 for x in snap_rows if "审核中" in (x["audit_status_name"] or ""))
    rejected_apps = sum(1 for x in snap_rows if "不通过" in (x["audit_status_name"] or ""))
    frozen_apps = sum(1 for x in snap_rows if x["is_freeze"] or x["online_status"] == "已冻结")
    offline_apps = sum(1 for x in snap_rows if x["online_status"] == "已下架")
    checked_txt = f"检索 {checked_packages} 包 · " if checked_packages is not None else ""
    summary_txt = (
        f"{checked_txt}匹配 {total_apps} 款 · 在架 {online_apps} · 审核中 {reviewing_apps} · 驳回 {rejected_apps} · 冻结 {frozen_apps}"
    )

    conn.execute(
        """
        INSERT INTO oppo_sync_accounts (
            entity_id, dev_id, company_name, sync_mode, session_status,
            last_sync_at, last_sync_summary, last_error,
            total_apps, online_apps, reviewing_apps, rejected_apps, frozen_apps, offline_apps,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, '正常', ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(entity_id) DO UPDATE SET
            dev_id = CASE WHEN excluded.dev_id != '' THEN excluded.dev_id ELSE oppo_sync_accounts.dev_id END,
            company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE oppo_sync_accounts.company_name END,
            sync_mode = excluded.sync_mode,
            session_status = '正常',
            last_sync_at = excluded.last_sync_at,
            last_sync_summary = excluded.last_sync_summary,
            last_error = '',
            total_apps = excluded.total_apps,
            online_apps = excluded.online_apps,
            reviewing_apps = excluded.reviewing_apps,
            rejected_apps = excluded.rejected_apps,
            frozen_apps = excluded.frozen_apps,
            offline_apps = excluded.offline_apps,
            updated_at = excluded.updated_at
        """,
        (
            entity_id, str(dev_id or ""), ent["full_name"], sync_mode,
            now, summary_txt,
            total_apps, online_apps, reviewing_apps, rejected_apps, frozen_apps, offline_apps,
            now, now,
        ),
    )

    recompute_entity_status(conn, entity_id)
    write_audit_log(
        conn, actor, "oppo_sync", entity_id, ent["full_name"], "sync", {},
        {
            "sync_mode": sync_mode,
            "checked_packages": checked_packages if checked_packages is not None else len(snapshots),
            "found_apps": len(snapshots),
            "listings_updated": listings_updated,
            "listings_created": listings_created,
            "app_codes_filled": app_codes_filled,
            "summary": summary_txt,
        },
        now,
    )
    conn.execute(
        """
        INSERT INTO sync_events (
            source_type, source_config_id, external_id, raw_subject, raw_sender,
            raw_received_at, raw_snippet, detected_platform, detected_entity_id,
            target_type, target_id, proposed_status, proposed_status_group,
            proposed_reason, confidence, review_state, reviewed_by, reviewed_at, created_at
        ) VALUES (
            'oppo_openapi', ?, ?, ?, 'oop-openapi-cn.heytapmobi.com',
            ?, ?, 'oppo', ?,
            'entity', ?, ?, '已应用',
            ?, 'high', 'applied', ?, ?, ?
        )
        """,
        (
            entity_id,
            f"oppo_openapi:{entity_id}:{now}",
            f"OPPO OpenAPI 同步 · {ent['short_name'] or ent['full_name']}",
            now,
            summary_txt,
            entity_id,
            entity_id,
            summary_txt,
            f"匹配 {len(snapshots)} 款 · 更新台账 {listings_updated} 条 · 补全AppCode {app_codes_filled} 条",
            actor,
            now,
            now,
        ),
    )

    return {
        "entity_id": entity_id,
        "company_name": ent["full_name"],
        "checked_packages": checked_packages if checked_packages is not None else len(snapshots),
        "found_apps": len(snapshots),
        "total_apps": total_apps,
        "online_apps": online_apps,
        "reviewing_apps": reviewing_apps,
        "rejected_apps": rejected_apps,
        "frozen_apps": frozen_apps,
        "offline_apps": offline_apps,
        "listings_updated": listings_updated,
        "listings_created": listings_created,
        "app_codes_filled": app_codes_filled,
        "summary": summary_txt,
        "synced_at": now,
    }


def test_oppo_openapi_credentials(
    client_id: str,
    client_secret: str,
    sample_pkg: str = "",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """测试 OPPO OpenAPI 凭证是否可正常签发 token，并可选探查一个示例包名。"""
    close_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        tok = fetch_oppo_token(client_id, client_secret, http_client=client)
        res: Dict[str, Any] = {
            "ok": True,
            "expire_in": tok["expire_in"],
            "token_preview": tok["access_token"][:8] + "...",
        }
        if sample_pkg:
            payload = fetch_oppo_app_info(client_secret, tok["access_token"], sample_pkg, client)
            errno = payload.get("errno")
            data = payload.get("data")
            if errno == 0 and isinstance(data, dict) and data.get("pkg_name"):
                snap = parse_oppo_openapi_info(data)
                res["sample_pkg"] = sample_pkg
                res["sample_found"] = True
                res["sample_app_name"] = snap["app_name"]
                res["sample_status"] = f"{snap['online_status']} / {snap['audit_status_name']}"
            else:
                res["sample_pkg"] = sample_pkg
                res["sample_found"] = False
                res["sample_errno"] = errno
                res["sample_msg"] = str(payload.get("data") or payload.get("msg") or "")
        return res
    finally:
        if close_client:
            client.close()


def sync_oppo_entity_openapi(
    conn,
    entity_id: int,
    actor: str = "oppo_openapi_sync",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """使用该主体已保存的 OPPO OpenAPI client_id/client_secret 并发只读拉取全量包状态。"""
    acc = conn.execute(
        """
        SELECT o.*, e.full_name, e.short_name
        FROM oppo_sync_accounts o
        JOIN entities e ON o.entity_id = e.id
        WHERE o.entity_id = ?
        """,
        (entity_id,),
    ).fetchone()
    if not acc or not (acc["client_id"] or "").strip() or not (acc["client_secret_enc"] or "").strip():
        raise ValueError("该主体尚未配置 OPPO OpenAPI client_id / client_secret")

    client_id = acc["client_id"].strip()
    client_secret = decrypt_text(acc["client_secret_enc"])
    if not client_secret:
        raise ValueError("OPPO client_secret 解密失败，请重新保存凭证")

    pkg_rows = conn.execute(
        """
        SELECT DISTINCT package_name FROM (
            SELECT package_name FROM app_listings
            WHERE entity_id = ? AND channel = 'oppo' AND package_name != ''
            UNION
            SELECT package_name FROM oppo_app_snapshots
            WHERE entity_id = ? AND package_name != ''
            UNION
            SELECT package_name FROM channel_app_snapshots
            WHERE entity_id = ? AND package_name != ''
            UNION
            SELECT package_name FROM inbox_messages
            WHERE entity_id = ? AND package_name != ''
            UNION
            SELECT DISTINCT d.package_name FROM ad_spend_daily d
            JOIN entities e ON e.id = ?
            WHERE d.package_name != '' AND (d.entity_name = e.short_name OR d.entity_name = e.full_name OR d.company_name = e.full_name)
        )
        ORDER BY package_name ASC
        """,
        (entity_id, entity_id, entity_id, entity_id, entity_id),
    ).fetchall()
    packages = [r["package_name"].strip() for r in pkg_rows if (r["package_name"] or "").strip()]

    now = utcnow_iso()
    close_client = http_client is None
    client = http_client or httpx.Client(
        timeout=15.0,
        limits=httpx.Limits(max_connections=10, max_keepalive_connections=6),
    )

    try:
        tok = fetch_oppo_token(client_id, client_secret, http_client=client)
        access_token = tok["access_token"]

        snapshots: List[Dict[str, Any]] = []
        not_found_count = 0
        pkg_errors: List[str] = []

        def _query_one(pkg: str) -> Tuple[str, Dict[str, Any]]:
            return pkg, fetch_oppo_app_info(client_secret, access_token, pkg, client)

        if http_client is not None or len(packages) <= 1:
            results = []
            for p in packages:
                try:
                    results.append(_query_one(p))
                except Exception as exc:
                    pkg_errors.append(f"{p}: {exc}")
        else:
            results = []
            with ThreadPoolExecutor(max_workers=6) as pool:
                fut_map = {pool.submit(_query_one, p): p for p in packages}
                for fut in as_completed(fut_map):
                    p = fut_map[fut]
                    try:
                        results.append(fut.result())
                    except Exception as exc:
                        pkg_errors.append(f"{p}: {exc}")

        for pkg, payload in results:
            errno = payload.get("errno")
            data = payload.get("data")
            if errno in (0, "0") and isinstance(data, dict) and (data.get("pkg_name") or data.get("app_id")):
                snapshots.append(parse_oppo_openapi_info(data))
            elif str(errno) == "911023" or not data:
                not_found_count += 1
            else:
                msg = str(data if isinstance(data, str) else payload.get("msg") or payload)
                pkg_errors.append(f"{pkg}(errno={errno}): {msg[:80]}")

        res = ingest_oppo_snapshots(
            conn=conn,
            entity_id=entity_id,
            snapshots=snapshots,
            actor=actor,
            dev_id=acc["dev_id"] or client_id,
            checked_packages=len(packages),
            sync_mode="openapi",
            auto_create_missing=False,
        )
        res["not_found_count"] = not_found_count
        res["error_count"] = len(pkg_errors)
        if pkg_errors:
            conn.execute(
                "UPDATE oppo_sync_accounts SET last_error = ?, updated_at = ? WHERE entity_id = ?",
                ("；".join(pkg_errors[:5])[:500], now, entity_id),
            )
        conn.commit()
        return res
    except Exception as exc:
        err_msg = str(exc)[:500]
        conn.execute(
            """
            UPDATE oppo_sync_accounts
            SET session_status = '异常', last_error = ?, updated_at = ?
            WHERE entity_id = ?
            """,
            (err_msg, now, entity_id),
        )
        conn.execute(
            """
            INSERT INTO sync_events (
                source_type, source_config_id, external_id, raw_subject, raw_sender,
                raw_received_at, raw_snippet, detected_platform, detected_entity_id,
                target_type, target_id, proposed_status, proposed_reason,
                confidence, review_state, created_at
            ) VALUES (
                'oppo_openapi', ?, ?, ?, 'oop-openapi-cn.heytapmobi.com',
                ?, ?, 'oppo', ?,
                'entity', ?, '同步失败', ?,
                'high', 'ignored', ?
            )
            """,
            (
                entity_id,
                f"oppo_openapi_err:{entity_id}:{now}",
                f"OPPO OpenAPI 同步失败 · {acc['short_name'] or acc['full_name']}",
                now,
                err_msg,
                entity_id,
                entity_id,
                err_msg,
                now,
            ),
        )
        conn.commit()
        raise
    finally:
        if close_client:
            client.close()


def sync_all_configured_oppo_entities(
    conn,
    actor: str = "oppo_sync_all",
    only_enabled: bool = False,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """遍历全部已配置 OpenAPI 凭证的主体并执行同步。"""
    sql = """
        SELECT entity_id FROM oppo_sync_accounts
        WHERE client_id != '' AND client_secret_enc != ''
    """
    if only_enabled:
        sql += " AND enabled = 1"
    sql += " ORDER BY entity_id ASC"
    rows = conn.execute(sql).fetchall()

    results: List[Dict[str, Any]] = []
    success_count = 0
    failed_count = 0
    for r in rows:
        eid = r["entity_id"]
        if only_enabled and is_entity_channel_locked(conn, eid, "oppo"):
            results.append({"entity_id": eid, "ok": True, "skipped": True, "summary": "渠道状态已人工锁定保护，跳过自动同步"})
            continue
        try:
            res = sync_oppo_entity_openapi(conn, eid, actor=actor, http_client=http_client)
            success_count += 1
            results.append({"entity_id": eid, "ok": True, **res})
        except Exception as exc:
            failed_count += 1
            results.append({"entity_id": eid, "ok": False, "error": str(exc)})

    return {
        "total_entities": len(rows),
        "success_count": success_count,
        "failed_count": failed_count,
        "results": results,
    }
