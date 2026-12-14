# -*- coding: utf-8 -*-
"""全主体多渠道 OpenAPI 全自动只读同步引擎（支持 OPPO / 华为含鸿蒙 / 荣耀 / vivo / 小米）。"""

import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.db import is_entity_channel_locked, recompute_entity_status, write_audit_log
from backend.security import decrypt_text, utcnow_iso
from backend.services.oppo_sync import (
    _extract_app_code_from_url,
    sync_oppo_entity_openapi,
    test_oppo_openapi_credentials,
)
from backend.services.platform_api import HonorDevAdapter, HuaweiAGCAdapter, PLATFORM_ADAPTERS, VivoOpenAdapter
from backend.services.status_normalizer import merge_online_priority_state, normalize_listing_status_group

CHANNELS_ORDER = ("oppo", "huawei", "rongyao", "vivo", "xiaomi")
CHANNEL_LABELS = {
    "oppo": "OPPO",
    "huawei": "华为(含鸿蒙)",
    "rongyao": "荣耀",
    "vivo": "vivo",
    "xiaomi": "小米",
}


def _norm_ts(raw: Any) -> str:
    """将毫秒时间戳或 ISO 8601/日期字符串统一格式化为 YYYY-MM-DD HH:MM:SS。"""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
        try:
            num = int(str(raw).strip())
            if num > 10**12:
                num = num // 1000
            if num > 10**8:
                return datetime.fromtimestamp(num).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    s = str(raw).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return s[:32]


def _classify_snap_counts(snapshots: List[Dict[str, Any]]) -> Dict[str, int]:
    total = len(snapshots)
    online = 0
    reviewing = 0
    rejected = 0
    frozen = 0
    offline = 0
    for s in snapshots:
        st = s.get("listing_status") or ""
        grp = s.get("status_group") or normalize_listing_status_group(st)
        if st.startswith("已上架") or grp == "已上架":
            online += 1
        elif grp == "审核中" or "审核" in st or "发布" in st:
            reviewing += 1
        elif "冻结" in st or grp == "冻结拉黑":
            frozen += 1
        elif st in ("被下架", "主动下架", "已下架", "下架", "申请下架") or grp in ("已下架", "需整改"):
            if "驳回" in st:
                rejected += 1
            else:
                offline += 1
        elif "驳回" in st or grp == "驳回":
            rejected += 1
    return {
        "total_apps": total,
        "online_apps": online,
        "reviewing_apps": reviewing,
        "rejected_apps": rejected,
        "frozen_apps": frozen,
        "offline_apps": offline,
    }


def test_entity_channel_credentials(
    platform: str,
    client_id: str,
    client_secret: str,
    extra_config: Optional[Dict[str, Any]] = None,
    sample_pkg: str = "",
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """测试任意主体单渠道只读 API 凭证是否有效（不写入真实状态）。"""
    plat = (platform or "").strip().lower()
    if plat == "oppo":
        return test_oppo_openapi_credentials(client_id, client_secret, sample_pkg=sample_pkg, http_client=http_client)
    adapter = PLATFORM_ADAPTERS.get(plat)
    if not adapter:
        raise ValueError(f"不支持的同步渠道: {platform}")
    extra = dict(extra_config or {})
    close_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        ok, msg = adapter.test_connection(client_id.strip(), client_secret.strip(), extra, client)
        return {"ok": ok, "message": msg}
    finally:
        if close_client:
            client.close()


def _collect_huawei_snapshots(
    entity_id: int,
    conn,
    client_id: str,
    client_secret: str,
    extra: Dict[str, Any],
    http_client: httpx.Client,
) -> Tuple[List[Dict[str, Any]], int]:
    """华为 AGC 全自动发现（含 Android + 鸿蒙）并拉取每款应用最新上架与审核详情。"""
    adapter = HuaweiAGCAdapter()
    base_url = adapter._base_url(extra)
    token = adapter._get_token(client_id, client_secret, extra, http_client)
    headers = {"Authorization": f"Bearer {token}", "client_id": client_id}

    discovered: Dict[str, Dict[str, Any]] = {}
    page = 1
    while page <= 10:
        try:
            proj_resp = http_client.get(
                f"{base_url}/project-service/v1/projects",
                params={"fromPage": page, "pageSize": 100},
                headers=headers,
                timeout=15.0,
            )
            if proj_resp.status_code != 200:
                break
            proj_data = proj_resp.json()
            projects = proj_data.get("projectList") or proj_data.get("projects") or []
            if not isinstance(projects, list) or not projects:
                break
            def _fetch_proj_det(proj_item: Dict[str, Any]) -> List[Dict[str, Any]]:
                pid = proj_item.get("projectId")
                if not pid:
                    return []
                try:
                    det_resp = http_client.get(
                        f"{base_url}/project-service/v1/projects/{pid}",
                        params={"queryFlag": 1},
                        headers=headers,
                        timeout=15.0,
                    )
                    if det_resp.status_code != 200:
                        return []
                    det_json = det_resp.json()
                    project_obj = det_json.get("project") or det_json
                    return project_obj.get("appList") or []
                except Exception:
                    return []

            with ThreadPoolExecutor(max_workers=6) as pool:
                for app_list in pool.map(_fetch_proj_det, projects):
                    for app in app_list:
                        aid = str(app.get("appId") or "").strip()
                        if not aid:
                            continue
                        discovered[aid] = {
                            "app_id": aid,
                            "app_name": str(app.get("appName") or "").strip(),
                            "package_name": str(app.get("packageName") or "").strip(),
                            "app_type": "鸿蒙" if str(app.get("appType") or "") == "7" else "Android",
                        }
            total_cnt = int(proj_data.get("totalCount") or 0)
            if len(projects) < 100 or page * 100 >= total_cnt:
                break
            page += 1
        except Exception:
            break

    # 若项目发现为空（如单元测试 Mock 或特殊账号权限），退回查本地台账关联 app_id
    if not discovered:
        local_rows = conn.execute(
            """
            SELECT app_id, app_name, package_name, channel
            FROM app_listings
            WHERE entity_id = ? AND channel IN ('huawei', 'harmony')
              AND (app_id != '' OR package_name != '')
            """,
            (entity_id,),
        ).fetchall()
        app_id_map = extra.get("app_id_map") or {}
        for r in local_rows:
            aid = str(r["app_id"] or app_id_map.get(r["package_name"] or "", "")).strip()
            if not aid:
                continue
            discovered[aid] = {
                "app_id": aid,
                "app_name": str(r["app_name"] or "").strip(),
                "package_name": str(r["package_name"] or "").strip(),
                "app_type": "鸿蒙" if r["channel"] == "harmony" else "Android",
            }

    def _fetch_hw_app_info(pair: Tuple[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        aid, meta = pair
        try:
            info_resp = http_client.get(
                f"{base_url}/publish/v2/app-info",
                params={"appId": aid, "lang": "zh-CN"},
                headers=headers,
                timeout=15.0,
            )
            if info_resp.status_code != 200:
                return None
            payload = info_resp.json()
            app_info = payload.get("appInfo") or payload
            if not isinstance(app_info, dict):
                return None
            rstate = app_info.get("releaseState")
            if rstate is None:
                return None
            rstate_int = int(rstate)
            mapped_status = adapter.STATE_MAP.get(rstate_int, str(rstate))
            audit_info = payload.get("auditInfo") or app_info.get("auditInfo") or {}
            raw_opinion = (
                audit_info.get("auditOpinion")
                or app_info.get("auditOpinion")
                or app_info.get("rejectReason")
                or ""
            )
            reason = HuaweiAGCAdapter.parse_audit_opinion(raw_opinion)
            privacy_url = str(app_info.get("privacyPolicy") or app_info.get("privacyUrl") or "").strip()
            lang_name = ""
            for lang_item in payload.get("languages") or []:
                if isinstance(lang_item, dict) and lang_item.get("appName"):
                    if lang_item.get("lang") == "zh-CN" or not lang_name:
                        lang_name = str(lang_item.get("appName") or "").strip()
            on_shelf_ver = "" if rstate_int in (2, 6, 10) else str(app_info.get("onShelfVersionNumber") or "").strip()
            latest_ver = str(app_info.get("versionNumber") or "").strip()
            merged = merge_online_priority_state(mapped_status, on_shelf_ver, latest_ver)
            return {
                "app_id": aid,
                "app_name": str(app_info.get("appName") or meta.get("app_name") or lang_name or "").strip(),
                "package_name": str(app_info.get("packageName") or meta.get("package_name") or "").strip(),
                "app_type": meta.get("app_type") or "Android",
                "release_state": str(rstate),
                "listing_status": merged["listing_status"],
                "status_group": merged["status_group"],
                "latest_version_name": merged["update_version_name"],
                "online_version_name": merged["online_version_name"],
                "operation_time": _norm_ts(app_info.get("updateTime") or app_info.get("releaseTime")),
                "reject_reason": reason,
                "privacy_url": privacy_url,
                "extracted_app_code": _extract_app_code_from_url(privacy_url),
                "raw_json": json.dumps(payload, ensure_ascii=False),
            }
        except Exception:
            return None

    snapshots: List[Dict[str, Any]] = []
    if discovered:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for item_res in pool.map(_fetch_hw_app_info, list(discovered.items())):
                if item_res:
                    snapshots.append(item_res)

    return snapshots, len(discovered)


def _gather_candidate_packages(conn, entity_id: int, platform: str) -> List[Dict[str, str]]:
    """收集主体名下候选包名列表（本渠道台账 + 全渠道台账 + OPPO 已抓包名）。"""
    seen: Dict[str, Dict[str, str]] = {}
    rows_main = conn.execute(
        """
        SELECT package_name, app_name, app_id, CASE WHEN channel = ? THEN 0 ELSE 1 END AS prio
        FROM app_listings
        WHERE entity_id = ? AND package_name != ''
        ORDER BY prio ASC, id ASC
        """,
        (platform, entity_id),
    ).fetchall()
    for r in rows_main:
        pkg = (r["package_name"] or "").strip()
        if not pkg:
            continue
        cur = seen.get(pkg)
        if not cur:
            seen[pkg] = {
                "package_name": pkg,
                "app_name": str(r["app_name"] or "").strip(),
                "app_id": str(r["app_id"] or "").strip() if r["prio"] == 0 else "",
            }
        elif r["prio"] == 0 and r["app_id"] and not cur["app_id"]:
            cur["app_id"] = str(r["app_id"]).strip()

    rows_oppo = conn.execute(
        "SELECT DISTINCT package_name, app_name FROM oppo_app_snapshots WHERE entity_id = ? AND package_name != ''",
        (entity_id,),
    ).fetchall()
    for r in rows_oppo:
        pkg = (r["package_name"] or "").strip()
        if pkg and pkg not in seen:
            seen[pkg] = {"package_name": pkg, "app_name": str(r["app_name"] or "").strip(), "app_id": ""}

    rows_ch = conn.execute(
        "SELECT DISTINCT package_name, app_name, app_id, platform FROM channel_app_snapshots WHERE entity_id = ? AND package_name != ''",
        (entity_id,),
    ).fetchall()
    for r in rows_ch:
        pkg = (r["package_name"] or "").strip()
        if not pkg:
            continue
        cur = seen.get(pkg)
        if not cur:
            seen[pkg] = {
                "package_name": pkg,
                "app_name": str(r["app_name"] or "").strip(),
                "app_id": str(r["app_id"] or "").strip() if r["platform"] == platform else "",
            }
        elif r["platform"] == platform and r["app_id"] and not cur["app_id"]:
            cur["app_id"] = str(r["app_id"]).strip()

    rows_extra = conn.execute(
        """
        SELECT package_name, app_name FROM inbox_messages WHERE entity_id = ? AND package_name != ''
        UNION
        SELECT DISTINCT d.package_name, d.matched_app_name AS app_name
        FROM ad_spend_daily d JOIN entities e ON e.id = ?
        WHERE d.package_name != '' AND (d.entity_name = e.short_name OR d.entity_name = e.full_name OR d.company_name = e.full_name)
        """,
        (entity_id, entity_id),
    ).fetchall()
    for r in rows_extra:
        pkg = (r["package_name"] or "").strip()
        if pkg and pkg not in seen:
            seen[pkg] = {"package_name": pkg, "app_name": str(r["app_name"] or "").strip(), "app_id": ""}

    return list(seen.values())


def _collect_rongyao_snapshots(
    entity_id: int,
    conn,
    client_id: str,
    client_secret: str,
    extra: Dict[str, Any],
    http_client: httpx.Client,
) -> Tuple[List[Dict[str, Any]], int]:
    """荣耀 Publishing API：按包名换取 appId -> 拉取 get-app-detail（支持嵌套/扁平结构）+ self-update-version。"""
    adapter = HonorDevAdapter()
    base_url = adapter._base_url(extra)
    token = adapter._get_token(client_id, client_secret, extra, http_client)
    headers = {"Authorization": f"Bearer {token}"}

    candidates = _gather_candidate_packages(conn, entity_id, "rongyao")
    app_id_map = extra.get("app_id_map") or {}

    def _fetch_one(item: Dict[str, str]) -> Optional[Dict[str, Any]]:
        pkg = item["package_name"]
        aid = item["app_id"] or str(app_id_map.get(pkg) or "").strip()
        if not aid:
            try:
                id_resp = http_client.get(
                    f"{base_url}/openapi/v1/publish/get-app-id",
                    params={"pkgName": pkg},
                    headers=headers,
                    timeout=12.0,
                )
                if id_resp.status_code == 200:
                    id_json = id_resp.json()
                    data_obj = id_json.get("data")
                    if isinstance(data_obj, list) and data_obj:
                        aid = str(data_obj[0].get("appId") or "").strip()
                    elif isinstance(data_obj, dict):
                        aid = str(data_obj.get("appId") or "").strip()
            except Exception:
                aid = ""

        if not aid:
            return None

        try:
            det_resp = http_client.get(
                f"{base_url}/openapi/v1/publish/get-app-detail",
                params={"appId": aid},
                headers=headers,
                timeout=12.0,
            )
            if det_resp.status_code != 200:
                return None
            det_json = det_resp.json()
            info = det_json.get("data") or det_json
            if not isinstance(info, dict):
                return None

            sv_json: Dict[str, Any] = {}
            try:
                sv_resp = http_client.get(
                    f"{base_url}/openapi/v1/publish/self-update-version",
                    params={"appId": aid},
                    headers=headers,
                    timeout=10.0,
                )
                if sv_resp.status_code == 200:
                    parsed_sv = sv_resp.json()
                    if isinstance(parsed_sv, dict):
                        sv_json = parsed_sv
            except Exception:
                pass

            if info.get("releaseState") is not None:
                # 兼容扁平返回结构
                rstate = info.get("releaseState")
                mapped_status = adapter.STATE_MAP.get(int(rstate), str(rstate))
                reason = str(info.get("auditReason") or info.get("auditOpinion") or "").strip()
                privacy_url = str(info.get("privacyPolicy") or info.get("privacyUrl") or "").strip()
                latest_ver = str(info.get("versionName") or info.get("latestVersionName") or "").strip()
                online_ver = latest_ver if mapped_status == "已上架" else ""
                if sv_json.get("code") in (0, "0") and isinstance(sv_json.get("data"), dict):
                    online_ver = str(sv_json["data"].get("versionName") or online_ver).strip()
                op_time = _norm_ts(info.get("updateTime") or info.get("releaseTime"))
                app_name = str(info.get("appName") or item.get("app_name") or "").strip()
            else:
                # 荣耀官方真实嵌套结构：basicInfo / languageInfo / publishInfo / releaseInfo
                basic = info.get("basicInfo") if isinstance(info.get("basicInfo"), dict) else {}
                pub = info.get("publishInfo") if isinstance(info.get("publishInfo"), dict) else {}
                rel = info.get("releaseInfo") if isinstance(info.get("releaseInfo"), dict) else {}
                langs = info.get("languageInfo") if isinstance(info.get("languageInfo"), list) else []

                app_name = ""
                for lang_it in langs:
                    if isinstance(lang_it, dict) and lang_it.get("appName"):
                        if lang_it.get("languageId") == "zh-CN" or not app_name:
                            app_name = str(lang_it.get("appName") or "").strip()
                app_name = app_name or str(item.get("app_name") or "").strip()

                privacy_url = str(basic.get("privacyPolicyUrl") or basic.get("privacyUrl") or "").strip()
                rel_ver = str(rel.get("versionName") or "").strip()
                sv_data = sv_json.get("data") if isinstance(sv_json.get("data"), dict) else {}
                sv_ver = str(sv_data.get("versionName") or "").strip() if sv_json.get("code") in (0, "0") else ""
                sv_code = sv_json.get("code")

                rel_time = pub.get("releaseTime") or ""
                op_time = _norm_ts(rel_time or basic.get("createTime"))

                if sv_code in (0, "0") or rel_ver or sv_ver:
                    mapped_status = "已上架"
                    rstate = "0"
                    online_ver = sv_ver or rel_ver
                    latest_ver = sv_ver or rel_ver
                elif rel_time:
                    mapped_status = "已下架"
                    rstate = "20149_offline"
                    online_ver = ""
                    latest_ver = ""
                else:
                    mapped_status = "未上架"
                    rstate = "20149_undeployed"
                    online_ver = ""
                    latest_ver = ""
                reason = ""

            merged = merge_online_priority_state(mapped_status, online_ver, latest_ver)
            return {
                "app_id": aid,
                "app_name": app_name,
                "package_name": pkg,
                "app_type": "Android",
                "release_state": str(rstate),
                "listing_status": merged["listing_status"],
                "status_group": merged["status_group"],
                "latest_version_name": merged["update_version_name"],
                "online_version_name": merged["online_version_name"],
                "operation_time": op_time,
                "reject_reason": reason,
                "privacy_url": privacy_url,
                "extracted_app_code": _extract_app_code_from_url(privacy_url),
                "raw_json": json.dumps({"detail": det_json, "self_update": sv_json}, ensure_ascii=False),
            }
        except Exception:
            return None

    snapshots: List[Dict[str, Any]] = []
    if candidates:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(_fetch_one, item) for item in candidates]
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    snapshots.append(res)

    return snapshots, len(candidates)


def _collect_vivo_snapshots(
    entity_id: int,
    conn,
    client_id: str,
    client_secret: str,
    extra: Dict[str, Any],
    http_client: httpx.Client,
) -> Tuple[List[Dict[str, Any]], int]:
    """vivo 开放平台 API：按候选包名查询 app.query.details，自动识别 code=29005 账号风控受限。"""
    import time as _time

    adapter = VivoOpenAdapter()
    base_url = adapter._base_url(extra)
    candidates = _gather_candidate_packages(conn, entity_id, "vivo")
    if not candidates:
        return [], 0

    def _query_one(item: Dict[str, str]) -> Tuple[str, Any]:
        pkg = item["package_name"]
        ts = str(int(_time.time() * 1000))
        params = {
            "method": "app.query.details",
            "access_key": client_id,
            "timestamp": ts,
            "format": "json",
            "v": "1.0",
            "sign_method": "hmac-sha256",
            "target_app_key": "developer",
            "packageName": pkg,
        }
        params["sign"] = VivoOpenAdapter._sign_params(client_secret, params)
        resp = http_client.post(base_url, data=params, timeout=15.0)
        resp.raise_for_status()
        payload = resp.json()
        code = payload.get("code")
        if code == 29005:
            return "RISK_29005", payload.get("msg") or "当前账号经系统识别存在风险，暂不支持API调用"
        if code in (10004, 10005, 10018, 25, "25"):
            return "AUTH_ERR", f"code={code} {payload.get('msg', '')}"
        info = payload.get("data")
        if code not in (0, "0") or not isinstance(info, dict):
            return "SKIP", None
        mapped = VivoOpenAdapter.map_detail_status(info)
        if not mapped:
            return "SKIP", None
        reason = str(
            info.get("unPassReason")
            or info.get("unpassReason")
            or info.get("reason")
            or info.get("rejectReason")
            or info.get("remark")
            or ""
        ).strip()
        ver_name = str(info.get("versionName") or "").strip()
        online_ver = ver_name if "已上架" in mapped else ""
        privacy_url = str(info.get("privacyUrl") or info.get("privacyPolicy") or "").strip()
        return "OK", {
            "app_id": str(info.get("id") or info.get("appId") or item.get("app_id") or "").strip(),
            "app_name": str(info.get("cnName") or info.get("mainTitle") or item.get("app_name") or "").strip(),
            "package_name": str(info.get("packageName") or pkg).strip(),
            "app_type": "Android",
            "release_state": f"sale={info.get('saleStatus', '')},st={info.get('status', '')}",
            "listing_status": mapped,
            "status_group": normalize_listing_status_group(mapped),
            "latest_version_name": ver_name,
            "online_version_name": online_ver,
            "operation_time": _norm_ts(info.get("updateTime") or info.get("onlineTime")) or utcnow_iso(),
            "reject_reason": reason,
            "privacy_url": privacy_url,
            "extracted_app_code": _extract_app_code_from_url(privacy_url),
            "raw_json": json.dumps(payload, ensure_ascii=False),
        }

    # 先探测首个包名，若账号风控/鉴权失败则立即中止，避免无意义重试
    st0, res0 = _query_one(candidates[0])
    if st0 == "RISK_29005":
        raise RuntimeError(f"vivo 账号风控受限 (code=29005): {res0}")
    if st0 == "AUTH_ERR":
        raise RuntimeError(f"vivo 鉴权异常: {res0}")

    snapshots: List[Dict[str, Any]] = []
    if st0 == "OK" and isinstance(res0, dict):
        snapshots.append(res0)

    if len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=5) as pool:
            for st_i, res_i in pool.map(_query_one, candidates[1:]):
                if st_i == "OK" and isinstance(res_i, dict):
                    snapshots.append(res_i)

    return snapshots, len(candidates)


def _collect_generic_adapter_snapshots(
    entity_id: int,
    platform: str,
    conn,
    client_id: str,
    client_secret: str,
    extra: Dict[str, Any],
    http_client: httpx.Client,
) -> Tuple[List[Dict[str, Any]], int]:
    """通过标准适配器检查主体旗下 vivo / xiaomi 应用列表。"""
    adapter = PLATFORM_ADAPTERS[platform]
    candidates = _gather_candidate_packages(conn, entity_id, platform)
    token_cache: Dict[str, str] = {}
    snapshots: List[Dict[str, Any]] = []
    for item in candidates[:80]:
        try:
            res = adapter.fetch_app_status(
                client_id,
                client_secret,
                extra,
                {"package_name": item["package_name"], "app_id": item["app_id"]},
                http_client,
                token_cache,
            )
            if not res or not res.get("status"):
                continue
            mapped_status = str(res["status"]).strip()
            snapshots.append({
                "app_id": item["app_id"],
                "app_name": item["app_name"],
                "package_name": item["package_name"],
                "app_type": "Android",
                "release_state": mapped_status,
                "listing_status": mapped_status,
                "status_group": normalize_listing_status_group(mapped_status),
                "latest_version_name": "",
                "online_version_name": "",
                "operation_time": utcnow_iso(),
                "reject_reason": str(res.get("reason") or "").strip(),
                "privacy_url": "",
                "extracted_app_code": "",
                "raw_json": json.dumps(res, ensure_ascii=False),
            })
        except Exception:
            continue
    return snapshots, len(candidates)


def _has_active_vivo_online_evidence(conn, package_name: str) -> bool:
    """vivo 辅证：近 7 天有 vivo 真实消耗，且消耗日及之后未收到 vivo 下架/冻结通知，说明应用仍在架。"""
    pkg = (package_name or "").strip()
    if not pkg:
        return False
    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('ad_spend_daily', 'inbox_messages')"
        ).fetchall()
    }
    if "ad_spend_daily" not in tables:
        return False
    since_day = (datetime.now(timezone(timedelta(hours=8))).date() - timedelta(days=7)).strftime("%Y-%m-%d")
    row = conn.execute(
        """
        SELECT MAX(stat_date) AS last_spend_date
        FROM ad_spend_daily
        WHERE channel = 'vivo' AND package_name = ? AND cost_fen > 0 AND stat_date >= ?
        """,
        (pkg, since_day),
    ).fetchone()
    last_spend_date = (row["last_spend_date"] or "").strip() if row else ""
    if not last_spend_date:
        return False
    if "inbox_messages" in tables:
        off_row = conn.execute(
            """
            SELECT 1 FROM inbox_messages
            WHERE channel = 'vivo' AND package_name = ?
              AND substr(received_at, 1, 10) >= ?
              AND (
                subject LIKE '%下架%' OR subject LIKE '%冻结%'
                OR proposed_status IN ('被下架', '已下架', '被下架冻结')
              )
            LIMIT 1
            """,
            (pkg, last_spend_date),
        ).fetchone()
        if off_row:
            return False
    return True


def sync_entity_channel(
    conn,
    entity_id: int,
    platform: str,
    *,
    actor: str = "entity_sync",
    auto_create_missing: bool = True,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """对指定主体的指定渠道执行一次只读全自动 API 同步并更新快照与台账。"""
    plat = (platform or "").strip().lower()
    if plat == "oppo":
        return sync_oppo_entity_openapi(conn, entity_id, actor=actor, auto_create_missing=auto_create_missing, http_client=http_client)
    if plat not in ("huawei", "rongyao", "vivo", "xiaomi"):
        raise ValueError(f"不支持的同步渠道: {platform}")

    ent = conn.execute("SELECT id, full_name, short_name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not ent:
        raise ValueError("主体不存在")

    cfg = conn.execute(
        "SELECT * FROM entity_channel_apis WHERE entity_id = ? AND platform = ?",
        (entity_id, plat),
    ).fetchone()
    if not cfg or not (cfg["client_id"] or "").strip() or not (cfg["client_secret_enc"] or "").strip():
        raise ValueError(f"该主体尚未配置 {CHANNEL_LABELS.get(plat, plat)} API 凭证")

    client_id = cfg["client_id"].strip()
    client_secret = decrypt_text(cfg["client_secret_enc"])
    if not client_secret:
        raise ValueError("API 密钥解密失败，请重新保存")
    try:
        extra = json.loads(cfg["extra_config_json"] or "{}")
    except Exception:
        extra = {}

    close_client = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    now = utcnow_iso()
    try:
        if plat == "huawei":
            snapshots, checked_cnt = _collect_huawei_snapshots(entity_id, conn, client_id, client_secret, extra, client)
        elif plat == "rongyao":
            snapshots, checked_cnt = _collect_rongyao_snapshots(entity_id, conn, client_id, client_secret, extra, client)
        elif plat == "vivo":
            snapshots, checked_cnt = _collect_vivo_snapshots(entity_id, conn, client_id, client_secret, extra, client)
        else:
            snapshots, checked_cnt = _collect_generic_adapter_snapshots(entity_id, plat, conn, client_id, client_secret, extra, client)
    except Exception as exc:
        err_msg = str(exc)[:300]
        err_status = "账号风控受限" if ("风控受限" in err_msg or "29005" in err_msg) else "异常"
        conn.execute(
            "UPDATE entity_channel_apis SET session_status = ?, last_error = ?, updated_at = ? WHERE entity_id = ? AND platform = ?",
            (err_status, err_msg, now, entity_id, plat),
        )
        conn.commit()
        raise
    finally:
        if close_client:
            client.close()

    listings_updated = 0
    listings_created = 0
    app_codes_filled = 0

    for snap in snapshots:
        pkg = snap["package_name"]
        aid = snap["app_id"]
        conn.execute(
            """
            INSERT INTO channel_app_snapshots (
                entity_id, platform, app_id, app_name, package_name, app_type,
                release_state, listing_status, status_group, latest_version_name, online_version_name,
                operation_time, reject_reason, privacy_url, extracted_app_code, raw_json,
                synced_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_id, platform, app_id, package_name) DO UPDATE SET
                app_name = excluded.app_name,
                app_type = excluded.app_type,
                release_state = excluded.release_state,
                listing_status = excluded.listing_status,
                status_group = excluded.status_group,
                latest_version_name = excluded.latest_version_name,
                online_version_name = excluded.online_version_name,
                operation_time = CASE WHEN excluded.operation_time != '' THEN excluded.operation_time ELSE channel_app_snapshots.operation_time END,
                reject_reason = excluded.reject_reason,
                privacy_url = excluded.privacy_url,
                extracted_app_code = CASE WHEN excluded.extracted_app_code != '' THEN excluded.extracted_app_code ELSE channel_app_snapshots.extracted_app_code END,
                raw_json = excluded.raw_json,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                entity_id, plat, aid, snap["app_name"], pkg, snap["app_type"],
                snap["release_state"], snap["listing_status"], snap["status_group"],
                snap["latest_version_name"], snap["online_version_name"], snap["operation_time"],
                snap["reject_reason"], snap["privacy_url"], snap["extracted_app_code"], snap["raw_json"],
                now, now, now,
            ),
        )

        # 同步写入 app_listings（华为同时匹配 huawei / harmony，优先更新既有记录）
        target_channels = ("huawei", "harmony") if plat == "huawei" else (plat,)
        placeholders = ",".join("?" for _ in target_channels)
        existing = None
        if pkg:
            existing = conn.execute(
                f"SELECT * FROM app_listings WHERE entity_id = ? AND package_name = ? AND channel IN ({placeholders}) ORDER BY id ASC LIMIT 1",
                (entity_id, pkg, *target_channels),
            ).fetchone()
        if not existing and aid:
            existing = conn.execute(
                f"SELECT * FROM app_listings WHERE entity_id = ? AND app_id = ? AND channel IN ({placeholders}) ORDER BY id ASC LIMIT 1",
                (entity_id, aid, *target_channels),
            ).fetchone()

        vivo_hint = False
        if (
            plat == "vivo"
            and snap["status_group"] in ("审核中", "驳回")
            and not (existing["online_version_name"] if existing else "").strip()
            and (not existing or existing["status_group"] != "已上架")
        ):
            vivo_hint = _has_active_vivo_online_evidence(conn, pkg)

        if existing:
            merged = merge_online_priority_state(
                snap["listing_status"],
                snap["online_version_name"],
                snap["latest_version_name"],
                existing["listing_status"],
                existing["status_group"],
                existing["online_version_name"] or "",
                existing["update_version_name"] or "",
                force_online_hint=vivo_hint,
            )
            try:
                extra_json = json.loads(existing["extra_json"] or "{}")
            except Exception:
                extra_json = {}
            if plat == "huawei":
                extra_json["huawei_app_type"] = snap["app_type"]
            if snap["privacy_url"]:
                extra_json["privacy_url"] = snap["privacy_url"]
            new_app_code = existing["app_code"] or snap["extracted_app_code"]
            if not existing["app_code"] and snap["extracted_app_code"]:
                app_codes_filled += 1
            conn.execute(
                """
                UPDATE app_listings SET
                    app_name = CASE WHEN ? != '' THEN ? ELSE app_name END,
                    app_id = CASE WHEN app_id = '' AND ? != '' THEN ? ELSE app_id END,
                    app_code = ?,
                    listing_status = ?,
                    status_group = ?,
                    online_version_name = ?,
                    update_version_name = CASE WHEN ? != '' THEN ? ELSE update_version_name END,
                    reject_reason = ?,
                    submit_time = CASE WHEN ? != '' THEN ? ELSE submit_time END,
                    extra_json = ?,
                    last_synced_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    snap["app_name"], snap["app_name"],
                    aid, aid,
                    new_app_code,
                    merged["listing_status"],
                    merged["status_group"],
                    merged["online_version_name"],
                    merged["update_version_name"], merged["update_version_name"],
                    snap["reject_reason"],
                    snap["operation_time"], snap["operation_time"],
                    json.dumps(extra_json, ensure_ascii=False),
                    now, now,
                    existing["id"],
                ),
            )
            listings_updated += 1
        elif auto_create_missing and (pkg or aid):
            merged_new = merge_online_priority_state(
                snap["listing_status"],
                snap["online_version_name"],
                snap["latest_version_name"],
                force_online_hint=vivo_hint,
            )
            target_ch = "harmony" if (plat == "huawei" and snap.get("app_type") == "鸿蒙") else plat
            sheet_lbl = "鸿蒙" if target_ch == "harmony" else CHANNEL_LABELS.get(plat, plat)
            extra_json = {"huawei_app_type": snap["app_type"]} if plat == "huawei" else {}
            if snap["privacy_url"]:
                extra_json["privacy_url"] = snap["privacy_url"]
            if snap["extracted_app_code"]:
                app_codes_filled += 1
            conn.execute(
                """
                INSERT INTO app_listings (
                    sheet_name, sheet_type, app_code, app_name, app_id, raw_company, entity_id,
                    package_name, channel, online_version_name, listing_status, status_group,
                    update_version_name, submit_time, reject_reason, extra_json,
                    source_row_key, last_synced_at, created_at, updated_at
                ) VALUES (?, '商店', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"{sheet_lbl}开放平台",
                    snap["extracted_app_code"],
                    snap["app_name"],
                    aid,
                    ent["short_name"] or ent["full_name"],
                    entity_id,
                    pkg,
                    target_ch,
                    merged_new["online_version_name"],
                    merged_new["listing_status"],
                    merged_new["status_group"],
                    merged_new["update_version_name"],
                    snap["operation_time"],
                    snap["reject_reason"],
                    json.dumps(extra_json, ensure_ascii=False),
                    f"{target_ch}_api|{entity_id}|{aid or pkg}|{uuid.uuid4().hex[:8]}",
                    now, now, now,
                ),
            )
            listings_created += 1

    # 基于完整快照表统计该主体该渠道状态
    all_snaps = [
        dict(r)
        for r in conn.execute(
            "SELECT listing_status, status_group FROM channel_app_snapshots WHERE entity_id = ? AND platform = ?",
            (entity_id, plat),
        ).fetchall()
    ]
    counts = _classify_snap_counts(all_snaps)
    summary_txt = (
        f"检索 {checked_cnt} 项 · 匹配 {counts['total_apps']} 款 · 在架 {counts['online_apps']} · "
        f"审核中 {counts['reviewing_apps']} · 驳回 {counts['rejected_apps']} · 冻结/下架 {counts['frozen_apps'] + counts['offline_apps']}"
    )
    conn.execute(
        """
        UPDATE entity_channel_apis SET
            session_status = '正常',
            last_sync_at = ?,
            last_sync_summary = ?,
            last_error = '',
            total_apps = ?,
            online_apps = ?,
            reviewing_apps = ?,
            rejected_apps = ?,
            frozen_apps = ?,
            offline_apps = ?,
            updated_at = ?
        WHERE entity_id = ? AND platform = ?
        """,
        (
            now, summary_txt,
            counts["total_apps"], counts["online_apps"], counts["reviewing_apps"],
            counts["rejected_apps"], counts["frozen_apps"], counts["offline_apps"],
            now, entity_id, plat,
        ),
    )

    recompute_entity_status(conn, entity_id)
    write_audit_log(
        conn, actor, f"{plat}_sync", entity_id, ent["full_name"], "sync", {},
        {
            "platform": plat,
            "checked": checked_cnt,
            "matched": len(snapshots),
            "listings_updated": listings_updated,
            "listings_created": listings_created,
            "app_codes_filled": app_codes_filled,
            "summary": summary_txt,
        },
        now,
    )
    conn.commit()
    return {
        "ok": True,
        "entity_id": entity_id,
        "platform": plat,
        "entity_name": ent["short_name"] or ent["full_name"],
        "checked": checked_cnt,
        "matched": len(snapshots),
        "listings_updated": listings_updated,
        "listings_created": listings_created,
        "app_codes_filled": app_codes_filled,
        "summary": summary_txt,
        **counts,
    }


def sync_all_configured_channels(conn, *, platform: str = "", actor: str = "entity_run_all", only_enabled: bool = False) -> Dict[str, Any]:
    """一键串行/有序同步全部已配置主体的指定渠道（或全部 5 大渠道）。"""
    plat = (platform or "").strip().lower()
    results: List[Dict[str, Any]] = []
    ok_cnt = 0
    err_cnt = 0

    if not plat or plat == "oppo":
        q_oppo = "SELECT entity_id FROM oppo_sync_accounts WHERE client_id != '' AND client_secret_enc != ''"
        if only_enabled:
            q_oppo += " AND enabled = 1"
        for r in conn.execute(q_oppo).fetchall():
            if only_enabled and is_entity_channel_locked(conn, r["entity_id"], "oppo"):
                results.append({"entity_id": r["entity_id"], "platform": "oppo", "ok": True, "skipped": True, "summary": "渠道状态已人工锁定保护，跳过自动同步"})
                continue
            try:
                res = sync_oppo_entity_openapi(conn, r["entity_id"], actor=actor)
                ok_cnt += 1
                results.append({"entity_id": r["entity_id"], "platform": "oppo", "ok": True, "summary": res.get("summary", "")})
            except Exception as exc:
                err_cnt += 1
                results.append({"entity_id": r["entity_id"], "platform": "oppo", "ok": False, "error": str(exc)})

    q_other = "SELECT entity_id, platform FROM entity_channel_apis WHERE client_id != '' AND client_secret_enc != ''"
    params: List[Any] = []
    if plat and plat != "oppo":
        q_other += " AND platform = ?"
        params.append(plat)
    elif plat == "oppo":
        q_other += " AND 1 = 0"
    if only_enabled:
        q_other += " AND enabled = 1"
    for r in conn.execute(q_other, params).fetchall():
        if only_enabled and is_entity_channel_locked(conn, r["entity_id"], r["platform"]):
            results.append({"entity_id": r["entity_id"], "platform": r["platform"], "ok": True, "skipped": True, "summary": "渠道状态已人工锁定保护，跳过自动同步"})
            continue
        try:
            res = sync_entity_channel(conn, r["entity_id"], r["platform"], actor=actor)
            ok_cnt += 1
            results.append({"entity_id": r["entity_id"], "platform": r["platform"], "ok": True, "summary": res.get("summary", "")})
        except Exception as exc:
            err_cnt += 1
            results.append({"entity_id": r["entity_id"], "platform": r["platform"], "ok": False, "error": str(exc)})

    return {
        "total_jobs": len(results),
        "succeeded": ok_cnt,
        "failed": err_cnt,
        "results": results,
    }
