# -*- coding: utf-8 -*-
"""五大开发者平台开放 API 适配器（华为 AGC / 小米 / OPPO / vivo / 荣耀）。"""

import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx

from backend.security import decrypt_text, utcnow_iso
from backend.services.email_parser import apply_sync_event
from backend.services.status_normalizer import merge_online_priority_state, normalize_listing_status_group


class BasePlatformAdapter:
    """开发者平台 API 统一适配器基类。"""

    platform = ""
    default_base_url = ""

    def _base_url(self, extra: Dict[str, Any]) -> str:
        return (extra.get("api_base_url") or self.default_base_url).rstrip("/")

    def test_connection(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> Tuple[bool, str]:
        raise NotImplementedError

    def fetch_app_status(
        self, client_id: str, client_secret: str, extra: Dict[str, Any], app_record: Dict[str, Any], http_client: httpx.Client, token_cache: Dict[str, str]
    ) -> Optional[Dict[str, str]]:
        """查询单个 App 状态，返回 `{status, reason, remote_id}` 或 None。"""
        raise NotImplementedError


class HuaweiAGCAdapter(BasePlatformAdapter):
    """华为 AppGallery Connect Publishing API v2 适配器。"""

    platform = "huawei"
    default_base_url = "https://connect-api.cloud.huawei.com/api"

    # 官方 releaseState 状态码：0=已上架, 1=驳回, 2=被下架, 3=待上架, 4=审核中, 5=正在发布(审核中), 6=申请下架, 7=草稿, 8=已上架（更新驳回）, 9=下架驳回, 10=主动下架
    STATE_MAP = {
        0: "已上架",
        1: "驳回",
        2: "被下架",
        3: "待上架",
        4: "审核中",
        5: "审核中",
        6: "申请下架",
        7: "草稿",
        8: "已上架（更新驳回）",
        9: "下架驳回",
        10: "主动下架",
    }

    @staticmethod
    def parse_audit_opinion(raw: Any) -> str:
        if not raw:
            return ""
        text = str(raw).strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return str(parsed.get("zh_CN") or next(iter(parsed.values()), "")).strip()
            except Exception:
                pass
        return text

    def _get_token(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> str:
        url = f"{self._base_url(extra)}/oauth2/v1/token"
        resp = http_client.post(url, json={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token")
        if not token:
            raise RuntimeError(f"未获取到华为 access_token: {data}")
        return token

    def test_connection(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> Tuple[bool, str]:
        try:
            self._get_token(client_id, client_secret, extra, http_client)
            return True, "华为 AGC OAuth2 凭证验证成功"
        except Exception as exc:
            return False, f"华为 AGC 鉴权失败: {exc}"

    def fetch_app_status(self, client_id: str, client_secret: str, extra: Dict[str, Any], app_record: Dict[str, Any], http_client: httpx.Client, token_cache: Dict[str, str]) -> Optional[Dict[str, str]]:
        app_id = app_record.get("app_id") or (extra.get("app_id_map") or {}).get(app_record.get("package_name", ""), "")
        if not app_id:
            return None
        token = token_cache.get("huawei")
        if not token:
            token = self._get_token(client_id, client_secret, extra, http_client)
            token_cache["huawei"] = token
        url = f"{self._base_url(extra)}/publish/v2/app-info"
        resp = http_client.get(
            url,
            params={"appId": app_id},
            headers={"Authorization": f"Bearer {token}", "client_id": client_id},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        app_info = data.get("appInfo") or data
        state = app_info.get("releaseState")
        if state is None:
            return None
        state_int = int(state)
        mapped = self.STATE_MAP.get(state_int, str(state))
        on_shelf_ver = "" if state_int in (2, 6, 10) else str(app_info.get("onShelfVersionNumber") or "").strip()
        latest_ver = str(app_info.get("versionNumber") or "").strip()
        if on_shelf_ver:
            mapped = merge_online_priority_state(mapped, on_shelf_ver, latest_ver)["listing_status"]
        reason = app_info.get("auditOpinion") or app_info.get("rejectReason") or ""
        return {"status": mapped, "reason": str(reason)}


class XiaomiDevAdapter(BasePlatformAdapter):
    """小米应用商店开放平台查询适配器。"""

    platform = "xiaomi"
    default_base_url = "https://api.developer.xiaomi.com"

    STATE_MAP = {
        "1": "审核中",
        "2": "已上架",
        "3": "驳回",
        "4": "被下架",
        "5": "被下架冻结",
        "6": "需整改",
        "ONLINE": "已上架",
        "AUDITING": "审核中",
        "REJECT": "驳回",
        "OFFLINE": "被下架",
        "FROZEN": "被下架冻结",
    }

    def _sign_request(self, client_id: str, client_secret: str, pkg: str) -> Dict[str, Any]:
        payload = {"userName": client_id, "packageName": pkg}
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        sig = hmac.new(client_secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        return {"RequestData": raw, "SIG": sig}

    def test_connection(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> Tuple[bool, str]:
        try:
            url = f"{self._base_url(extra)}/devupload/dev/query"
            test_pkg = extra.get("test_package_name") or "com.example.ping"
            resp = http_client.post(url, data=self._sign_request(client_id, client_secret, test_pkg), timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if str(data.get("result", "")) in ("0", "1", "200") or "packageInfo" in data or "result" in data:
                return True, f"小米接口连通正常（返回 result={data.get('result', data.get('code', 'ok'))}）"
            return False, f"小米接口返回异常: {data}"
        except Exception as exc:
            return False, f"小米开放平台请求失败: {exc}"

    def fetch_app_status(self, client_id: str, client_secret: str, extra: Dict[str, Any], app_record: Dict[str, Any], http_client: httpx.Client, token_cache: Dict[str, str]) -> Optional[Dict[str, str]]:
        pkg = app_record.get("package_name")
        if not pkg:
            return None
        url = f"{self._base_url(extra)}/devupload/dev/query"
        resp = http_client.post(url, data=self._sign_request(client_id, client_secret, pkg), timeout=15)
        resp.raise_for_status()
        data = resp.json()
        info = data.get("packageInfo") or data.get("data") or data
        raw_st = info.get("status") if isinstance(info, dict) else None
        if raw_st is None:
            return None
        mapped = self.STATE_MAP.get(str(raw_st).upper(), self.STATE_MAP.get(str(raw_st), str(raw_st)))
        reason = info.get("reason") or info.get("auditMsg") or ""
        return {"status": mapped, "reason": str(reason)}


class OppoOpenAdapter(BasePlatformAdapter):
    """OPPO 开放平台 API 适配器。"""

    platform = "oppo"
    default_base_url = "https://oop-openapi-cn.heytapmobi.com"

    STATE_MAP = {
        "1": "审核中",
        "2": "已上架",
        "3": "驳回",
        "4": "被下架",
        "5": "被下架冻结",
        "6": "需整改",
        "PUBLISHED": "已上架",
        "UNDER_REVIEW": "审核中",
        "REJECTED": "驳回",
        "OFFLINE": "被下架",
    }

    def _get_token(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> str:
        url = f"{self._base_url(extra)}/developer/v1/token"
        resp = http_client.get(url, params={"client_id": client_id, "client_secret": client_secret}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        token = (data.get("data") or {}).get("access_token") or data.get("access_token")
        if not token:
            raise RuntimeError(f"未获取到 OPPO access_token: {data}")
        return token

    @staticmethod
    def _api_sign(client_secret: str, params: Dict[str, Any]) -> str:
        canonical = "&".join(f"{k}={params[k]}" for k in sorted(params))
        return hmac.new(client_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

    def test_connection(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> Tuple[bool, str]:
        try:
            self._get_token(client_id, client_secret, extra, http_client)
            return True, "OPPO 开放平台 Token 鉴权成功"
        except Exception as exc:
            return False, f"OPPO 开放平台鉴权失败: {exc}"

    def fetch_app_status(self, client_id: str, client_secret: str, extra: Dict[str, Any], app_record: Dict[str, Any], http_client: httpx.Client, token_cache: Dict[str, str]) -> Optional[Dict[str, str]]:
        pkg = app_record.get("package_name")
        if not pkg:
            return None
        token = token_cache.get("oppo")
        if not token:
            token = self._get_token(client_id, client_secret, extra, http_client)
            token_cache["oppo"] = token
        ts = str(int(time.time()))
        params = {"access_token": token, "pkg_name": pkg, "timestamp": ts}
        params["api_sign"] = self._api_sign(client_secret, params)
        url = f"{self._base_url(extra)}/resource/v1/app/info"
        resp = http_client.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if str(data.get("errno") or "") == "911023":
            return None
        info = data.get("data") or data
        if isinstance(info, dict) and (
            "audit_status_name" in info
            or "online_info_offline_apply" in info
            or "is_freeze" in info
        ):
            from backend.services.oppo_sync import map_snapshot_to_listing_status, parse_oppo_openapi_info

            snap = parse_oppo_openapi_info(info)
            reason = snap.get("reject_reason") or snap.get("modify_advice") or ""
            return {"status": map_snapshot_to_listing_status(snap), "reason": str(reason)}

        raw_st = info.get("app_status") if info.get("app_status") is not None else info.get("audit_status")
        if raw_st is None:
            return None
        mapped = self.STATE_MAP.get(str(raw_st).upper(), self.STATE_MAP.get(str(raw_st), str(raw_st)))
        reason = info.get("reason") or info.get("audit_opinion") or ""
        return {"status": mapped, "reason": str(reason)}


class VivoOpenAdapter(BasePlatformAdapter):
    """vivo 开放平台 REST API 适配器。"""

    platform = "vivo"
    default_base_url = "https://developer-api.vivo.com.cn/router/rest"

    STATE_MAP = {
        "1": "审核中",
        "2": "已上架",
        "3": "驳回",
        "4": "被下架",
        "5": "被下架冻结",
        "6": "需整改",
        "ONLINE": "已上架",
        "AUDIT": "审核中",
        "REJECT": "驳回",
        "OFFLINE": "被下架",
    }

    @staticmethod
    def _sign_params(client_secret: str, params: Dict[str, Any]) -> str:
        canonical = "&".join(f"{k}={params[k]}" for k in sorted(params))
        return hmac.new(client_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

    def test_connection(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> Tuple[bool, str]:
        try:
            ts = str(int(time.time() * 1000))
            params = {
                "method": "app.query.details",
                "access_key": client_id,
                "timestamp": ts,
                "format": "json",
                "v": "1.0",
                "sign_method": "hmac-sha256",
                "target_app_key": "developer",
                "packageName": extra.get("test_package_name") or "com.example.ping",
            }
            params["sign"] = self._sign_params(client_secret, params)
            resp = http_client.post(self._base_url(extra), data=params, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") == 29005:
                return False, f"vivo 账号风控受限 (code=29005): {data.get('msg', '')}"
            if "code" in data or "data" in data:
                return True, f"vivo API 签名连通成功（code={data.get('code', '0')}）"
            return False, f"vivo API 返回格式未识别: {data}"
        except Exception as exc:
            return False, f"vivo API 测试失败: {exc}"

    @classmethod
    def map_detail_status(cls, info: Dict[str, Any]) -> Optional[str]:
        sale_st = info.get("saleStatus")
        raw_st = info.get("status") if info.get("status") is not None else info.get("auditStatus")
        if sale_st is not None and raw_st is not None and str(raw_st).isdigit():
            s_val = int(sale_st)
            a_val = int(raw_st)
            if s_val == 1:
                if a_val == 2:
                    return "已上架（更新审核中）"
                if a_val == 4:
                    return "已上架（更新驳回）"
                return "已上架"
            if a_val == 1:
                return "草稿"
            if a_val == 2:
                return "审核中"
            if a_val == 3:
                return "已下架"
            if a_val == 4:
                return "驳回"
            if a_val == 5:
                return "被下架"
            return "未上架"
        if raw_st is None:
            return None
        return cls.STATE_MAP.get(str(raw_st).upper(), cls.STATE_MAP.get(str(raw_st), str(raw_st)))

    def fetch_app_status(self, client_id: str, client_secret: str, extra: Dict[str, Any], app_record: Dict[str, Any], http_client: httpx.Client, token_cache: Dict[str, str]) -> Optional[Dict[str, str]]:
        pkg = app_record.get("package_name")
        if not pkg:
            return None
        ts = str(int(time.time() * 1000))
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
        params["sign"] = self._sign_params(client_secret, params)
        resp = http_client.post(self._base_url(extra), data=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") == 29005:
            raise RuntimeError(f"vivo 账号风控受限 (code=29005): {data.get('msg', '')}")
        info = data.get("data")
        if not isinstance(info, dict):
            return None
        mapped = self.map_detail_status(info)
        if not mapped:
            return None
        reason = (
            info.get("unPassReason")
            or info.get("unpassReason")
            or info.get("reason")
            or info.get("rejectReason")
            or info.get("remark")
            or ""
        )
        return {"status": mapped, "reason": str(reason)}


class HonorDevAdapter(BasePlatformAdapter):
    """荣耀开发者服务平台 Publishing API 适配器。"""

    platform = "rongyao"
    default_base_url = "https://appmarket-openapi-drcn.cloud.honor.com"
    default_token_url = "https://iam.developer.honor.com/auth/token"

    STATE_MAP = HuaweiAGCAdapter.STATE_MAP

    def _get_token(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> str:
        url = extra.get("token_url") or self.default_token_url
        resp = http_client.post(
            url,
            data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token")
        if not token:
            raise RuntimeError(f"未获取到荣耀 access_token: {data}")
        return token

    def test_connection(self, client_id: str, client_secret: str, extra: Dict[str, Any], http_client: httpx.Client) -> Tuple[bool, str]:
        try:
            self._get_token(client_id, client_secret, extra, http_client)
            return True, "荣耀开发者 API OAuth2 鉴权成功"
        except Exception as exc:
            return False, f"荣耀开发者 API 鉴权失败: {exc}"

    def fetch_app_status(self, client_id: str, client_secret: str, extra: Dict[str, Any], app_record: Dict[str, Any], http_client: httpx.Client, token_cache: Dict[str, str]) -> Optional[Dict[str, str]]:
        app_id = app_record.get("app_id") or (extra.get("app_id_map") or {}).get(app_record.get("package_name", ""), "")
        if not app_id and not app_record.get("package_name"):
            return None
        token = token_cache.get("rongyao")
        if not token:
            token = self._get_token(client_id, client_secret, extra, http_client)
            token_cache["rongyao"] = token
        url = f"{self._base_url(extra)}/openapi/v1/publish/get-app-detail"
        params = {"appId": app_id} if app_id else {"packageName": app_record["package_name"]}
        resp = http_client.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        info = data.get("data") or data
        state = info.get("releaseState")
        if state is None:
            return None
        mapped = self.STATE_MAP.get(int(state), str(state))
        reason = info.get("auditReason") or info.get("reason") or ""
        return {"status": mapped, "reason": str(reason)}


PLATFORM_ADAPTERS: Dict[str, BasePlatformAdapter] = {
    "huawei": HuaweiAGCAdapter(),
    "xiaomi": XiaomiDevAdapter(),
    "oppo": OppoOpenAdapter(),
    "vivo": VivoOpenAdapter(),
    "rongyao": HonorDevAdapter(),
}


def test_platform_api(cfg: Dict[str, Any], http_client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """测试平台开放 API 凭证连通性。"""
    platform = (cfg.get("platform") or "").lower()
    adapter = PLATFORM_ADAPTERS.get(platform)
    if not adapter:
        return {"ok": False, "message": f"不支持的平台类型: {platform}"}
    client_id = (cfg.get("client_id") or "").strip()
    secret = cfg.get("client_secret") or ""
    if not secret and cfg.get("client_secret_enc"):
        secret = decrypt_text(cfg["client_secret_enc"])
    extra = json.loads(cfg.get("extra_config_json") or "{}") if isinstance(cfg.get("extra_config_json"), str) else (cfg.get("extra_config_json") or {})
    if not client_id or not secret:
        return {"ok": False, "message": "缺少 Client ID / App Key 或 Secret"}

    if http_client is not None:
        ok, msg = adapter.test_connection(client_id, secret, extra, http_client)
        return {"ok": ok, "message": msg}
    with httpx.Client() as cli:
        ok, msg = adapter.test_connection(client_id, secret, extra, cli)
        return {"ok": ok, "message": msg}


def sync_platform_api_config(conn, config_id: int, http_client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """执行一次开发者平台 API 状态同步，发现变化写入 sync_events（或自动更新）。"""
    row = conn.execute("SELECT * FROM platform_api_configs WHERE id = ?", (config_id,)).fetchone()
    if not row:
        raise ValueError(f"平台 API 配置 {config_id} 不存在")
    cfg = dict(row)
    adapter = PLATFORM_ADAPTERS.get(cfg["platform"])
    if not adapter:
        raise ValueError(f"未实现的平台适配器: {cfg['platform']}")

    now = utcnow_iso()
    secret = decrypt_text(cfg["client_secret_enc"])
    extra = json.loads(cfg.get("extra_config_json") or "{}")
    max_items = int(extra.get("max_items", 50))

    sql = "SELECT * FROM app_listings WHERE channel = ?"
    params: List[Any] = [cfg["platform"]]
    if cfg.get("entity_id"):
        sql += " AND entity_id = ?"
        params.append(cfg["entity_id"])
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(max_items)
    apps = conn.execute(sql, params).fetchall()

    token_cache: Dict[str, str] = {}
    checked = 0
    changed_events = 0
    auto_applied = 0
    errors: List[str] = []

    def _run(cli: httpx.Client):
        nonlocal checked, changed_events, auto_applied
        for app in apps:
            app_dict = dict(app)
            if not app_dict.get("package_name") and not app_dict.get("app_id"):
                continue
            checked += 1
            try:
                remote = adapter.fetch_app_status(cfg["client_id"], secret, extra, app_dict, cli, token_cache)
            except Exception as exc:
                errors.append(f"{app_dict.get('package_name')}: {exc}")
                continue
            if not remote or not remote.get("status"):
                continue

            new_status = remote["status"]
            new_group = normalize_listing_status_group(new_status)
            if new_status == app_dict["listing_status"]:
                continue

            ext_id = f"api:{config_id}:{app_dict['id']}:{new_status}:{now[:13]}"
            exists = conn.execute(
                "SELECT id FROM sync_events WHERE source_type = 'platform_api' AND external_id = ?",
                (ext_id,),
            ).fetchone()
            if exists:
                continue

            cur = conn.execute(
                """
                INSERT INTO sync_events (
                    source_type, source_config_id, external_id, raw_subject, raw_sender,
                    raw_received_at, raw_snippet, detected_platform, detected_entity_id,
                    detected_app_name, detected_package_name, target_type, target_id,
                    proposed_status, proposed_status_group, proposed_reason,
                    proposed_freeze_until, confidence, review_state, created_at
                ) VALUES ('platform_api', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'app_listing', ?, ?, ?, ?, '', 'high', 'pending', ?)
                """,
                (
                    config_id, ext_id,
                    f"{cfg['platform']} API 状态变更：{app_dict['app_name']}",
                    f"{cfg['platform']}_open_api", now,
                    f"远端状态={new_status}（本地原状态={app_dict['listing_status'] or '空'}） {remote.get('reason', '')}",
                    cfg["platform"], app_dict["entity_id"], app_dict["app_name"],
                    app_dict["package_name"], app_dict["id"], new_status, new_group,
                    remote.get("reason", ""), now,
                ),
            )
            ev_id = cur.lastrowid
            changed_events += 1

            if cfg["auto_apply"]:
                apply_sync_event(conn, ev_id, actor=f"api_auto:{cfg['name']}", auto_mode=True)
                auto_applied += 1

    try:
        if http_client is not None:
            _run(http_client)
        else:
            with httpx.Client() as cli:
                _run(cli)

        last_status = "部分失败" if errors and checked == len(errors) else "成功"
        conn.execute(
            """
            UPDATE platform_api_configs
            SET last_sync_at = ?, last_status = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, last_status, "; ".join(errors[:3])[:400], now, config_id),
        )
        conn.commit()
        return {
            "ok": True,
            "checked": checked,
            "changed_events": changed_events,
            "auto_applied": auto_applied,
            "errors": errors[:5],
        }
    except Exception as exc:
        conn.execute(
            """
            UPDATE platform_api_configs
            SET last_sync_at = ?, last_status = '失败', last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, str(exc)[:400], now, config_id),
        )
        conn.commit()
        return {"ok": False, "error": str(exc)}
