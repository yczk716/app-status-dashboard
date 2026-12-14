# -*- coding: utf-8 -*-
"""开发者平台通知邮件智能解析与同步事件应用引擎。"""

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from backend.config import PLATFORM_LABELS
from backend.db import is_entity_channel_locked, recompute_entity_status, write_audit_log
from backend.security import utcnow_iso
from backend.services.status_normalizer import (
    extract_freeze_until,
    merge_online_priority_state,
    normalize_listing_status_group,
)

# 平台识别规则
PLATFORM_DOMAIN_HINTS = {
    "xiaomi": ("xiaomi.com", "mi.com", "miui.com", "mipush"),
    "oppo": ("oppo.com", "heytap.com", "heytapmobi.com", "oppomobile.com", "coloros.com"),
    "vivo": ("vivo.com.cn", "vivo.com"),
    "rongyao": ("honor.com", "hihonor.com"),
    "huawei": ("huawei.com", "cloud.huawei.com", "hicloud.com", "hwcloudtest.cn"),
    "csj": ("bytedance.com", "oceanengine.com", "pangle.cn", "pangolin-sdk-toutiao.com", "csjplatform.com"),
    "icp": ("miit.gov.cn", "beian.miit.gov.cn", "aliyuncs.com", "mail.aliyun.com", "service.aliyun.com", "cloud.tencent.com"),
}

PLATFORM_TEXT_HINTS = {
    "xiaomi": ("小米", "小米应用商店", "小米开放平台", "小米开发者", "小米账号"),
    "oppo": ("oppo", "OPPO", "欢太", "欢太账号", "heytap", "OPPO开放平台"),
    "vivo": ("vivo", "vivo开放平台", "vivo开发者", "vivo账号"),
    "rongyao": ("荣耀", "HONOR", "荣耀开发者", "荣耀应用市场", "荣耀账号"),
    "huawei": ("华为", "AppGallery", "AGC", "华为应用市场", "华为开发者", "华为账号"),
    "csj": ("穿山甲", "巨量引擎", "OceanEngine", "GroMore", "广告变现", "穿山甲媒体平台"),
    "icp": ("ICP备案", "App备案", "APP备案", "工信部", "通信管理局", "备案审核", "备案核验", "阿里云备案", "腾讯云备案"),
}

OTP_CONTEXT_KEYWORDS = (
    "验证码", "校验码", "动态码", "安全码", "一次性密码", "动态密码",
    "verification code", "security code", "verify code", "passcode", "otp",
    "邮箱验证", "身份验证",
)

RELEVANT_KEYWORDS = (
    "审核", "审核通过", "上架", "上线", "驳回", "不通过", "未通过", "整改", "修改建议", "整改建议",
    "下架", "冻结", "拉黑", "开发者账号", "应用", "包名", "违规", "侵权", "投诉", "隐私",
    "AppGallery", "发布成功", "解冻", "L3", "L4",
)

POLICY_NOISE_TITLES = {
    "小米开发者生态政策", "OPPO开放平台应用审核规范", "vivo应用商店审核规范",
    "华为应用市场审核指南", "荣耀应用市场审核规范", "隐私政策", "用户协议",
}


def _detect_platform(subject: str, body: str, sender: str) -> str:
    low_sender = (sender or "").lower()
    for plat, domains in PLATFORM_DOMAIN_HINTS.items():
        if any(d in low_sender for d in domains):
            return plat
    text = f"{subject}\n{body}"
    for plat, hints in PLATFORM_TEXT_HINTS.items():
        if any(h in text for h in hints):
            return plat
    return ""


def _extract_package_names(text: str) -> List[str]:
    matches = re.findall(r"\b((?:com|cn|org|net|io)\.[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+){1,4})\b", text or "")
    filtered = []
    for pkg in matches:
        low = pkg.lower()
        if any(low.endswith(sfx) for sfx in (".com", ".cn", ".com.cn", ".net", ".org")):
            # 排除类似 dev.vivo.com.cn 或 open.oppomobile.com 等域名误匹配
            if low.startswith(("com.xiaomi", "com.mi", "com.oppo", "com.heytap", "com.vivo", "com.huawei", "com.honor")):
                pass
            elif any(d in low for d in ("vivo.com", "oppo.com", "oppomobile.com", "xiaomi.com", "huawei.com", "honor.com", "163.com")):
                continue
        if pkg not in filtered:
            filtered.append(pkg)
    return filtered


_NOISE_APP_SUBSTRINGS = (
    "生态政策", "审核规范", "管理规范", "系统通知", "开发者平台",
    "个人信息保护", "中华人民共和国", "管理办法", "若干规定", "暂行规定",
    "驳回原因", "修改建议", "安全声明", "隐私政策", "合规指南",
    "常见问题", "通知公告", "违法违规", "专项行动", "点击查看",
    "点击此处", "开放平台", "开发者服务", "服务协议", "使用条款",
    "审核标准", "监管通报", "温馨提示", "重要通知",
    "整改建议", "应用市场", "自动化检测报告", "开发者中心",
    "已解冻", "已发布", "审核未通过", "审核不通过", "审核通过",
)


def _is_noise_app_name(val: str) -> bool:
    v = (val or "").strip().strip("“”\"'《》【】[]")
    if not v or len(v) < 2 or len(v) > 32:
        return True
    low = v.lower()
    if low.startswith(("http://", "https://", "www.")) or "://" in low:
        return True
    if "/" in v or "?" in v or "=" in v or "@" in v:
        return True
    if v in POLICY_NOISE_TITLES or v in {"原因", "应用", "软件", "通知"} or any(k in v for k in _NOISE_APP_SUBSTRINGS):
        return True
    if re.fullmatch(r"[a-zA-Z0-9._-]+", v) and "." in v:
        return True
    if re.fullmatch(r"[\d\s._:-]+", v):
        return True
    return False


def _extract_app_name_candidates(subject: str, body: str) -> List[str]:
    text = f"{subject}\n{body}"
    candidates: List[str] = []

    def add(val: str):
        v = (val or "").strip().strip("“”\"'《》【】[]")
        if _is_noise_app_name(v):
            return
        if v not in candidates:
            candidates.append(v)

    # 高优先级规则：先按平台通知常见句式提取真实应用名，避免把状态词/建议词当成 App 名
    for m in re.findall(
        r"提交的(?:APP|应用)\s*[：:\s]*([^\s,，。；;()\n（!！]+?)(?=(?:已?审核(?:不)?通过|已被下架|\s*[,，]\s*\d+\.\d+|\s*$))",
        text,
    ):
        add(m)
    for m in re.findall(r"您提交的([^\s（(]+?)[（(]版本号", text):
        add(m)
    for m in re.findall(r"应用信息\s*[：:]\s*([^\s,，]+)", text):
        add(m)
    for m in re.findall(r"(?:您的)?(?:应用|软件)\s*[“\"]([^”\"\s]+?)(?:\s+包名|[”\"])", text):
        add(m)

    for m in re.findall(r"(?:应用名称|产品名称|App名称|应用)\s*[：:]\s*([^\s,，。；;()\n]{2,30})", text):
        add(m)
    for m in re.findall(r"(?:提交的应用|的应用)\s*['\"“《【]?\s*([^'\"”》】\s,，。；;()（）\n]{2,30}?)\s*['\"”》】]?\s*(?:已审核通过|已审核不通过|审核通过|审核不通过|审核驳回|已驳回|已上架|已下架|被下架)", text):
        add(m)
    for m in re.findall(r"[【《]([^】》]{2,30})[】》]", subject + "\n" + body[:400]):
        add(m)
    for m in re.findall(r"[“\"]([^”\"]{2,25})[”\"]", subject + "\n" + body[:400]):
        add(m)
    return candidates


def _extract_reason_snippet(body: str) -> str:
    if not body:
        return ""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    picked = []
    for ln in lines:
        if any(k in ln for k in ("原因", "驳回", "下架", "冻结", "违规", "整改", "侵权", "不符合", "投诉", "建议", "问题", "隐私", "修正", "未通过")):
            picked.append(ln)
    if picked:
        return "\n".join(picked[:5])[:500]
    return "\n".join(lines[:4])[:350]


def extract_verification_code(subject: str, body: str) -> str:
    """从主题与正文中识别并提取 4~8 位登录/安全验证码，兼顾数字码与 vivo 纯大写字母码。"""
    text = f"{subject or ''}\n{body or ''}".replace("\xa0", " ").replace("\u200b", "")
    low = text.lower()
    if not any(k in low for k in OTP_CONTEXT_KEYWORDS):
        return ""

    alpha_stop_words = {
        "CODE", "VERIFY", "EMAIL", "LOGIN", "OPPO", "VIVO", "HUAWEI", "XIAOMI",
        "HONOR", "HTTPS", "HTTP", "HTML", "TEXT", "MAIL", "PASS", "USER", "SAFE",
    }

    def _is_valid_code(cand: str, full: str, start_idx: int, end_idx: int, allow_pure_alpha: bool = False) -> bool:
        if not cand or len(cand) < 4 or len(cand) > 8:
            return False
        if cand in {"0000", "000000", "123456"} or cand.upper() in alpha_stop_words:
            return False
        # 排除紧邻日期/年份（如 2026年、2026-11、2026/11）
        after = full[end_idx:end_idx + 2]
        before = full[max(0, start_idx - 2):start_idx]
        if cand.isdigit() and 1990 <= int(cand) <= 2099:
            if after.startswith(("年", "-", "/")) or before.endswith(("-", "/")):
                return False
        has_digit = any(ch.isdigit() for ch in cand)
        if not has_digit:
            # 仅在带明确验证码标签的场景下，允许 4~8 位纯大写字母码（如 vivo 的 UHXGEQ）
            if allow_pure_alpha and cand.isalpha() and cand.isupper() and 4 <= len(cand) <= 8:
                return True
            return False
        # 混合字母数字至少含 2 个数字
        if any(ch.isalpha() for ch in cand) and sum(ch.isdigit() for ch in cand) < 2:
            return False
        return True

    tagged_patterns = [
        r"(?:验证码|校验码|动态码|安全码|一次性密码|动态密码|verification\s*code|security\s*code|verify\s*code|passcode|otp)\s*(?:为|是|：|:|is)?\s*[【\[]?\s*([A-Za-z0-9]{4,8})\s*[】\]]?",
        r"(?:code\s*(?:is|:)|您的码为|本次代码)\s*[【\[]?\s*([A-Za-z0-9]{4,8})\s*[】\]]?",
    ]
    for pat in tagged_patterns:
        for m in re.finditer(pat, text, flags=re.I):
            code = m.group(1).strip()
            if _is_valid_code(code, text, m.start(1), m.end(1), allow_pure_alpha=True):
                return code

    # 兜底：存在明确验证码语境时提取独立 6 位数字或 4 位数字
    for num_len in (6, 4):
        for m in re.finditer(rf"(?<![A-Za-z0-9.\-])(\d{{{num_len}}})(?![A-Za-z0-9.\-])", text):
            code = m.group(1)
            if _is_valid_code(code, text, m.start(1), m.end(1), allow_pure_alpha=False):
                return code
    return ""


def classify_email_message(
    subject: str,
    body: str,
    sender: str,
    parsed: Dict[str, Any],
) -> Dict[str, str]:
    """按优先级将通知邮件归类：验证码 -> 下架/冻结/整改 -> 账号/资质 -> 审核/上架结果 -> 其他。"""
    text = f"{subject or ''}\n{body or ''}"
    low_sub = (subject or "").lower()
    channel = (parsed.get("detected_platform") or "").strip() or "other"
    otp_code = extract_verification_code(subject or "", body or "")

    if otp_code or any(k in low_sub for k in ("验证码", "校验码", "动态码", "安全码", "邮箱有效性验证", "邮箱验证", "verification code", "security code", "verify code")):
        return {
            "category": "verification_code",
            "category_label": "验证码",
            "verification_code": otp_code,
            "channel": channel,
        }

    status_group = parsed.get("proposed_status_group") or ""
    if status_group in ("冻结拉黑", "已下架", "需整改") or any(
        k in text for k in ("下架", "冻结", "限期整改", "整改通知", "合规整改", "违规", "侵权", "投诉", "拉黑", "L3", "L4")
    ):
        return {
            "category": "compliance_offline",
            "category_label": "下架/冻结/整改",
            "verification_code": "",
            "channel": channel,
        }

    if (parsed.get("target_type") == "developer_account"):
        return {
            "category": "account_notice",
            "category_label": "账号/资质通知",
            "verification_code": "",
            "channel": channel,
        }

    if status_group in ("驳回", "已上架") or any(
        k in text for k in ("审核通过", "审核不通过", "审核驳回", "未通过审核", "上架", "上线", "发布成功", "版本审核")
    ):
        return {
            "category": "review_result",
            "category_label": "审核/上架结果",
            "verification_code": "",
            "channel": channel,
        }

    if any(
        k in text for k in ("开发者账号", "企业认证", "实名认证", "主体", "密码", "授权", "API", "协议", "资质")
    ):
        return {
            "category": "account_notice",
            "category_label": "账号/资质通知",
            "verification_code": "",
            "channel": channel,
        }

    return {
        "category": "other",
        "category_label": "其他通知",
        "verification_code": "",
        "channel": channel,
    }


def _detect_status(subject: str, body: str) -> Dict[str, str]:
    text = f"{subject}\n{body}"
    # 判断是否属于账号级事件（账号级判断优先于 App 状态规则，
    # 避免「开发者账号认证已审核通过」等账号邮件被误分为 App 事件）
    account_markers = ("开发者账号", "账号被冻结", "账号冻结", "账号已被冻结", "账号封禁", "账号解冻", "企业认证", "主体认证", "实名认证", "主体审核")
    has_app_marker = any(k in text for k in ("应用", "包名", "版本", "App", "上架", "驳回"))
    is_account_event = any(k in text for k in account_markers) and (
        "账号" in subject or not any(k in text for k in ("应用下架", "应用被用户投诉", "现对您的应用", "版本审核", "提交的应用"))
    )
    if any(k in text for k in ("开发者账号被冻结", "您的开发者账号已冻结", "账号冻结通知", "开发者资质未通过")):
        is_account_event = True

    if is_account_event:
        if any(k in text for k in ("冻结", "封禁", "停用", "封号", "限制登录")):
            return {"target_type": "developer_account", "status": "已冻结", "status_group": "已冻结"}
        if any(k in text for k in ("解冻", "恢复正常", "认证通过", "审核通过")):
            return {"target_type": "developer_account", "status": "正常", "status_group": "正常"}
        if any(k in text for k in ("不通过", "驳回", "未通过", "异常")):
            return {"target_type": "developer_account", "status": "异常", "status_group": "异常"}
        if not has_app_marker:
            return {"target_type": "developer_account", "status": "待核实", "status_group": "待核实"}

    # 5 条严格优先级新规则（覆盖平台最新通知文案）
    if "权限审核已完成，审核结果为未通过" in text or "已完成OPPO隐私安全智护体系审核" in text:
        return {"target_type": "app_listing", "status": "权限审核可忽略", "status_group": "权限审核可忽略"}
    if "已在vivo平台解冻" in text:
        return {"target_type": "app_listing", "status": "已解冻", "status_group": "已解冻"}
    if "审核不通过" in text:
        return {"target_type": "app_listing", "status": "审核不通过", "status_group": "驳回"}
    if "已审核通过" in text:
        return {"target_type": "app_listing", "status": "已上架", "status_group": "已上架"}

    # App 上架级事件
    if "下架" in text and (
        any(k in text for k in ("冻结", "L3", "L4", "永久下架", "封禁"))
        or re.search(r"下架\s*\d{1,3}\s*天", text)
    ):
        return {"target_type": "app_listing", "status": "被下架冻结", "status_group": "冻结拉黑"}
    if any(k in text for k in ("限期整改", "需整改", "整改通知", "合规整改", "请及时整改", "完成整改")):
        return {"target_type": "app_listing", "status": "需整改", "status_group": "需整改"}
    if any(k in text for k in ("审核不通过", "审核驳回", "未通过审核", "已被驳回", "审核未通过", "驳回通知", "驳回原因")):
        return {"target_type": "app_listing", "status": "驳回", "status_group": "驳回"}
    if any(k in text for k in ("下架处理", "已下架", "下架通知", "做下架", "侵权下架", "强制下架")):
        return {"target_type": "app_listing", "status": "被下架", "status_group": "已下架"}
    if any(k in text for k in ("审核通过", "审核已通过", "已通过审核", "已上架", "上架成功", "发布成功", "已发布")):
        return {"target_type": "app_listing", "status": "已上架", "status_group": "已上架"}
    if any(k in text for k in ("冻结至", "违规等级已达L3", "违规等级已达L4")):
        return {"target_type": "app_listing", "status": "被下架冻结", "status_group": "冻结拉黑"}
    return {"target_type": "app_listing", "status": "", "status_group": ""}


def parse_notification_email(
    subject: str,
    body: str,
    sender: str = "",
    recipient: str = "",
    received_at: str = "",
    conn=None,
) -> Dict[str, Any]:
    """智能解析开发者平台通知邮件并返回结构化结果及数据库候选匹配。"""
    full_text = f"{subject or ''}\n{body or ''}"
    is_relevant = any(k in full_text for k in RELEVANT_KEYWORDS) or any(
        d in (sender or "").lower()
        for domains in PLATFORM_DOMAIN_HINTS.values()
        for d in domains
    )

    platform = _detect_platform(subject or "", body or "", sender or "")
    pkgs = _extract_package_names(full_text)
    app_names = _extract_app_name_candidates(subject or "", body or "")
    status_info = _detect_status(subject or "", body or "")
    freeze_until = extract_freeze_until(full_text, received_at)
    reason_snippet = _extract_reason_snippet(body or subject or "")

    detected_entity_id: Optional[int] = None
    detected_entity_name = ""
    target_id: Optional[int] = None
    target_label = ""
    matched_candidates: List[Dict[str, Any]] = []
    confidence = "low"

    if conn is not None:
        # 1. 尝试根据收件邮箱定位主体（兼容统一转发箱的多收件人/原收件人列表）
        if recipient:
            rcpt_list = [r.strip().lower() for r in re.split(r"[,;\s]+", recipient) if "@" in r]
            if rcpt_list:
                placeholders = ",".join("?" for _ in rcpt_list)
                acc = conn.execute(
                    f"""
                    SELECT d.entity_id, e.full_name, e.short_name
                    FROM developer_accounts d JOIN entities e ON d.entity_id = e.id
                    WHERE LOWER(d.email) IN ({placeholders})
                    LIMIT 1
                    """,
                    tuple(rcpt_list),
                ).fetchone()
                if acc:
                    detected_entity_id = acc["entity_id"]
                    detected_entity_name = acc["full_name"]

        # 2. 尝试根据正文提及公司全称/简称定位主体
        if not detected_entity_id:
            entities = conn.execute("SELECT id, full_name, short_name FROM entities").fetchall()
            for ent in entities:
                if ent["full_name"] in full_text or (ent["short_name"] and len(ent["short_name"]) >= 2 and ent["short_name"] in full_text):
                    detected_entity_id = ent["id"]
                    detected_entity_name = ent["full_name"]
                    break

        # 3. 匹配数据库目标记录
        if status_info["target_type"] == "developer_account":
            if detected_entity_id and platform:
                row = conn.execute(
                    """
                    SELECT d.id, e.full_name, d.platform, d.account_status
                    FROM developer_accounts d JOIN entities e ON d.entity_id = e.id
                    WHERE d.entity_id = ? AND d.platform = ?
                    """,
                    (detected_entity_id, platform),
                ).fetchone()
                if row:
                    target_id = row["id"]
                    target_label = f"{row['full_name']} / {row['platform']}"
                    matched_candidates.append(dict(row))
                    confidence = "high" if status_info["status"] else "medium"
        else:
            # 优先包名精确匹配
            if pkgs:
                placeholders = ",".join("?" for _ in pkgs)
                sql = f"""
                    SELECT a.id, a.sheet_name, a.app_name, a.package_name, a.channel,
                           a.listing_status, a.entity_id, COALESCE(e.full_name, a.raw_company) AS entity_name
                    FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                    WHERE a.package_name IN ({placeholders})
                """
                params: List[Any] = list(pkgs)
                if platform:
                    sql += " AND a.channel = ?"
                    params.append(platform)
                rows = conn.execute(sql, params).fetchall()
                if not rows and platform:
                    # 退一步不限渠道查包名
                    rows = conn.execute(
                        f"""
                        SELECT a.id, a.sheet_name, a.app_name, a.package_name, a.channel,
                               a.listing_status, a.entity_id, COALESCE(e.full_name, a.raw_company) AS entity_name
                        FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                        WHERE a.package_name IN ({placeholders})
                        """,
                        pkgs,
                    ).fetchall()
                matched_candidates = [dict(r) for r in rows[:10]]
                if len(rows) == 1:
                    target_id = rows[0]["id"]
                    target_label = f"[{rows[0]['sheet_name']}] {rows[0]['app_name']} ({rows[0]['channel']})"
                    if not detected_entity_id and rows[0]["entity_id"]:
                        detected_entity_id = rows[0]["entity_id"]
                        detected_entity_name = rows[0]["entity_name"]
                    confidence = "high" if status_info["status"] else "medium"
                elif len(rows) > 1:
                    # 若已知 entity_id 则尝试消歧
                    ent_rows = [r for r in rows if detected_entity_id and r["entity_id"] == detected_entity_id]
                    picked = ent_rows[0] if len(ent_rows) == 1 else rows[0]
                    target_id = picked["id"]
                    target_label = f"[{picked['sheet_name']}] {picked['app_name']} ({picked['channel']})"
                    confidence = "high" if (len(ent_rows) == 1 and status_info["status"]) else "medium"

            # 其次按 App 名称匹配
            if not target_id and app_names:
                for aname in app_names:
                    sql = """
                        SELECT a.id, a.sheet_name, a.app_name, a.package_name, a.channel,
                               a.listing_status, a.entity_id, COALESCE(e.full_name, a.raw_company) AS entity_name
                        FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                        WHERE a.app_name = ?
                    """
                    params = [aname]
                    if platform:
                        sql += " AND a.channel = ?"
                        params.append(platform)
                    if detected_entity_id:
                        sql += " AND a.entity_id = ?"
                        params.append(detected_entity_id)
                    rows = conn.execute(sql, params).fetchall()
                    if not rows and detected_entity_id:
                        # 放宽主体限制重试
                        sql2 = """
                            SELECT a.id, a.sheet_name, a.app_name, a.package_name, a.channel,
                                   a.listing_status, a.entity_id, COALESCE(e.full_name, a.raw_company) AS entity_name
                            FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                            WHERE a.app_name = ?
                        """
                        p2 = [aname]
                        if platform:
                            sql2 += " AND a.channel = ?"
                            p2.append(platform)
                        rows = conn.execute(sql2, p2).fetchall()
                    if rows:
                        matched_candidates = [dict(r) for r in rows[:10]]
                        target_id = rows[0]["id"]
                        target_label = f"[{rows[0]['sheet_name']}] {rows[0]['app_name']} ({rows[0]['channel']})"
                        if not detected_entity_id and rows[0]["entity_id"]:
                            detected_entity_id = rows[0]["entity_id"]
                            detected_entity_name = rows[0]["entity_name"]
                        confidence = "high" if (len(rows) == 1 and status_info["status"] and platform) else "medium"
                        break

    result = {
        "is_relevant": is_relevant,
        "detected_platform": platform,
        "detected_entity_id": detected_entity_id,
        "detected_entity_name": detected_entity_name,
        "detected_package_name": pkgs[0] if pkgs else "",
        "detected_app_name": app_names[0] if app_names else "",
        "target_type": status_info["target_type"],
        "target_id": target_id,
        "target_label": target_label,
        "proposed_status": status_info["status"],
        "proposed_status_group": status_info["status_group"],
        "proposed_freeze_until": freeze_until,
        "proposed_reason": reason_snippet,
        "confidence": confidence,
        "candidates": matched_candidates,
    }
    cls_info = classify_email_message(subject or "", body or "", sender or "", result)
    result.update(cls_info)
    if cls_info["category"] == "verification_code":
        result["is_relevant"] = False
    return result


def resolve_live_event_target(conn, ev: Dict[str, Any]) -> Tuple[Optional[int], str, bool]:
    """校验 sync_events 当前 target_id 是否仍有效；若失效或为空，则按包名/App名/主体在当前库中自动重匹配。"""
    target_type = (ev.get("target_type") or "app_listing").strip()
    orig_tid = ev.get("target_id")
    plat = (ev.get("detected_platform") or "").strip().lower()
    eid = ev.get("detected_entity_id")
    pkg = (ev.get("detected_package_name") or "").strip()
    aname = (ev.get("detected_app_name") or "").strip()

    if target_type == "developer_account":
        if orig_tid:
            row = conn.execute(
                """
                SELECT d.id, d.platform, d.account_status,
                       COALESCE(e.short_name, e.full_name, '') AS entity_short
                FROM developer_accounts d LEFT JOIN entities e ON d.entity_id = e.id
                WHERE d.id = ?
                """,
                (orig_tid,),
            ).fetchone()
            if row:
                plbl = PLATFORM_LABELS.get(row["platform"], row["platform"])
                lbl = f"{row['entity_short'] or '未知主体'} · {plbl} 开发者账号 (当前:{row['account_status'] or '未填写'})"
                return int(row["id"]), lbl, True
        if eid and plat:
            row = conn.execute(
                """
                SELECT d.id, d.platform, d.account_status,
                       COALESCE(e.short_name, e.full_name, '') AS entity_short
                FROM developer_accounts d LEFT JOIN entities e ON d.entity_id = e.id
                WHERE d.entity_id = ? AND d.platform = ?
                ORDER BY d.updated_at DESC, d.id DESC LIMIT 1
                """,
                (eid, plat),
            ).fetchone()
            if row:
                plbl = PLATFORM_LABELS.get(row["platform"], row["platform"])
                lbl = f"{row['entity_short'] or '未知主体'} · {plbl} 开发者账号 (当前:{row['account_status'] or '未填写'})"
                return int(row["id"]), lbl, True
        return None, "", False

    def _fmt_app_lbl(r) -> str:
        ch_lbl = PLATFORM_LABELS.get(r["channel"], r["channel"])
        ent_lbl = (r["entity_short"] or "").strip() or "未知主体"
        pkg_lbl = (r["package_name"] or "").strip() or "-"
        st_lbl = (r["listing_status"] or "").strip() or "未填写"
        return f"{r['app_name']} · {pkg_lbl} · {ch_lbl} · {ent_lbl} (当前:{st_lbl})"

    if orig_tid:
        row = conn.execute(
            """
            SELECT a.id, a.app_name, a.package_name, a.channel, a.listing_status,
                   COALESCE(e.short_name, e.full_name, a.raw_company, '') AS entity_short
            FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
            WHERE a.id = ?
            """,
            (orig_tid,),
        ).fetchone()
        if row:
            return int(row["id"]), _fmt_app_lbl(row), True

    check_chs = (
        ("huawei", "harmony")
        if plat == "huawei"
        else ((plat,) if plat in ("vivo", "oppo", "rongyao", "xiaomi", "harmony") else ())
    )
    if not check_chs:
        return None, "", False
    ph = ",".join("?" for _ in check_chs)

    if pkg:
        row = conn.execute(
            f"""
            SELECT a.id, a.app_name, a.package_name, a.channel, a.listing_status,
                   COALESCE(e.short_name, e.full_name, a.raw_company, '') AS entity_short
            FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
            WHERE a.channel IN ({ph}) AND a.package_name = ?
            ORDER BY CASE WHEN a.entity_id = ? THEN 0 ELSE 1 END, a.id DESC LIMIT 1
            """,
            (*check_chs, pkg, eid or -1),
        ).fetchone()
        if row:
            return int(row["id"]), _fmt_app_lbl(row), True

    if aname and len(aname) >= 2 and not _is_noise_app_name(aname):
        if eid:
            row = conn.execute(
                f"""
                SELECT a.id, a.app_name, a.package_name, a.channel, a.listing_status,
                       COALESCE(e.short_name, e.full_name, a.raw_company, '') AS entity_short
                FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
                WHERE a.channel IN ({ph}) AND a.entity_id = ? AND a.app_name = ?
                ORDER BY a.id DESC LIMIT 1
                """,
                (*check_chs, eid, aname),
            ).fetchone()
            if row:
                return int(row["id"]), _fmt_app_lbl(row), True
        row = conn.execute(
            f"""
            SELECT a.id, a.app_name, a.package_name, a.channel, a.listing_status,
                   COALESCE(e.short_name, e.full_name, a.raw_company, '') AS entity_short
            FROM app_listings a LEFT JOIN entities e ON a.entity_id = e.id
            WHERE a.channel IN ({ph}) AND a.app_name = ?
            ORDER BY a.id DESC LIMIT 1
            """,
            (*check_chs, aname),
        ).fetchone()
        if row:
            return int(row["id"]), _fmt_app_lbl(row), True

    return None, "", False


def apply_sync_event(
    conn,
    event_id: int,
    actor: str,
    override_target_id: Optional[int] = None,
    override_status: Optional[str] = None,
    override_freeze_until: Optional[str] = None,
    auto_mode: bool = False,
    override_target_type: Optional[str] = None,
) -> Dict[str, Any]:
    """将 sync_events 中的变更正式应用到业务表并写审计日志。"""
    ev = conn.execute("SELECT * FROM sync_events WHERE id = ?", (event_id,)).fetchone()
    if not ev:
        raise ValueError(f"同步事件 {event_id} 不存在")

    target_id = override_target_id if override_target_id is not None else ev["target_id"]
    new_status = (override_status if override_status is not None else ev["proposed_status"]) or ""
    freeze_until = (override_freeze_until if override_freeze_until is not None else ev["proposed_freeze_until"]) or ""
    if not target_id or not new_status:
        raise ValueError("缺少目标记录 ID 或目标状态，无法应用变更")

    now = utcnow_iso()
    target_type = (override_target_type or ev["target_type"] or "app_listing").strip() or "app_listing"

    if target_type == "developer_account":
        acc = conn.execute(
            """
            SELECT d.*, e.full_name
            FROM developer_accounts d JOIN entities e ON d.entity_id = e.id
            WHERE d.id = ?
            """,
            (target_id,),
        ).fetchone()
        if not acc:
            raise ValueError(f"开发者账号 {target_id} 不存在")
        if is_entity_channel_locked(conn, acc["entity_id"], acc["platform"]):
            if auto_mode:
                conn.execute(
                    "UPDATE sync_events SET review_state = 'ignored', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                    (actor, now, event_id),
                )
                write_audit_log(
                    conn,
                    actor,
                    "developer_account",
                    target_id,
                    f"{acc['full_name']} / {acc['platform']}",
                    "sync_skip_locked",
                    {"account_status": acc["account_status"]},
                    {"proposed_status": new_status, "skipped": True},
                    summary=f"[{ev['source_type']}] 渠道已开启人工锁定保护，跳过自动变更 -> {new_status}",
                )
                conn.commit()
                return {"ok": False, "skipped_locked": True, "event_id": event_id, "reason": "渠道状态已开启人工锁定保护"}
            raise ValueError("该主体在此渠道已开启人工锁定保护，请先在「主体与账号」解除锁定后再应用")
        before = {"account_status": acc["account_status"], "freeze_until": acc["freeze_until"], "complaint_reason": acc["complaint_reason"]}
        new_reason = ev["proposed_reason"] or acc["complaint_reason"]
        new_freeze = freeze_until or acc["freeze_until"]
        conn.execute(
            """
            UPDATE developer_accounts
            SET account_status = ?, raw_status = ?, complaint_reason = ?, freeze_until = ?, last_synced_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_status, new_status, new_reason, new_freeze, now, now, target_id),
        )
        recompute_entity_status(conn, acc["entity_id"])
        after = {"account_status": new_status, "freeze_until": new_freeze, "complaint_reason": new_reason}
        label = f"{acc['full_name']} / {acc['platform']}"
        write_audit_log(
            conn, actor, "developer_account", target_id, label,
            "sync_apply", before, after,
            summary=f"[{ev['source_type']}] 账号状态 {before['account_status']} -> {new_status}",
        )
    else:
        app = conn.execute("SELECT * FROM app_listings WHERE id = ?", (target_id,)).fetchone()
        if not app:
            raise ValueError(f"App 记录 {target_id} 不存在")
        merged = merge_online_priority_state(
            new_status,
            "",
            "",
            app["listing_status"] or "",
            app["status_group"] or "",
            app["online_version_name"] or "",
            app["update_version_name"] or "",
        )
        final_status = merged["listing_status"] or new_status
        new_group = merged["status_group"] or normalize_listing_status_group(final_status)
        final_online_ver = merged["online_version_name"]
        before = {
            "listing_status": app["listing_status"],
            "status_group": app["status_group"],
            "freeze_until": app["freeze_until"],
        }
        is_reject_like = new_group == "驳回" or "驳回" in final_status or "不通过" in final_status
        new_reject = ev["proposed_reason"] if is_reject_like and ev["proposed_reason"] else app["reject_reason"]
        new_rectify = ev["proposed_reason"] if new_group in ("需整改", "已下架", "冻结拉黑") and ev["proposed_reason"] else app["rectify_reason"]
        new_freeze = freeze_until or app["freeze_until"]

        conn.execute(
            """
            UPDATE app_listings
            SET listing_status = ?, status_group = ?, online_version_name = ?, reject_reason = ?, rectify_reason = ?,
                freeze_until = ?, last_synced_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (final_status, new_group, final_online_ver, new_reject, new_rectify, new_freeze, now, now, target_id),
        )
        after = {"listing_status": final_status, "status_group": new_group, "freeze_until": new_freeze}
        label = f"[{app['sheet_name']}] {app['app_name']} ({app['channel']})"
        write_audit_log(
            conn, actor, "app_listing", target_id, label,
            "sync_apply", before, after,
            summary=f"[{ev['source_type']}] 上架状态 {before['listing_status'] or '(空)'} -> {final_status}",
        )

        # 如果是整改/下架/冻结，追加一条整改记录以便在整改台账追踪
        if new_group in ("需整改", "已下架", "冻结拉黑"):
            dedup_raw = f"sync|{ev['id']}|{app['package_name'] or app['app_name']}|{app['channel']}|{new_status}"
            dedup_key = hashlib.sha1(dedup_raw.encode("utf-8")).hexdigest()[:24]
            conn.execute(
                """
                INSERT OR IGNORE INTO rectification_records (
                    source_sheet, app_code, app_name, raw_company, entity_id,
                    package_name, channel, version_name, version_code,
                    rectify_status, reason, event_time, freeze_until, notes,
                    dedup_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"自动同步({ev['source_type']})", app["app_code"], app["app_name"],
                    app["raw_company"], app["entity_id"], app["package_name"],
                    app["channel"], app["online_version_name"], app["online_version_code"],
                    new_status, ev["proposed_reason"], (ev["raw_received_at"] or now)[:10],
                    new_freeze, f"来自同步事件 #{ev['id']}", dedup_key, now, now,
                ),
            )

    review_state = "auto_applied" if auto_mode else "applied"
    conn.execute(
        """
        UPDATE sync_events
        SET target_type = ?, target_id = ?, proposed_status = ?, proposed_freeze_until = ?,
            review_state = ?, reviewed_by = ?, reviewed_at = ?
        WHERE id = ?
        """,
        (target_type, target_id, new_status, freeze_until, review_state, actor, now, event_id),
    )
    conn.commit()
    return {"event_id": event_id, "target_type": target_type, "target_id": target_id, "review_state": review_state}


# 需要按最新规则重解析的 5 条关键字（与 _detect_status 顶部规则一一对应）
_REPARSE_STATUS_KEYWORDS = (
    "审核不通过",
    "权限审核已完成，审核结果为未通过",
    "已在vivo平台解冻",
    "已审核通过",
    "已完成OPPO隐私安全智护体系审核",
)


def _refresh_app_name(subject: str, body: str, current: str) -> str:
    """当前 App 名为空或属于噪声词时，尝试用最新提取规则刷新。"""
    cur = (current or "").strip()
    if cur and not _is_noise_app_name(cur):
        return cur
    cands = _extract_app_name_candidates(subject or "", body or "")
    return cands[0] if cands else cur


def reparse_pending_sync_events(conn) -> Dict[str, int]:
    """按最新 5 条状态解析规则，重刷数据库中既有 pending sync_events 与 inbox_messages，并修复失效目标关联。"""
    events_updated = 0
    inbox_updated = 0
    targets_repaired = 0

    # 1. 重解析全部 pending sync_events，并关联 inbox_messages 取完整正文
    ev_rows = conn.execute(
        """
        SELECT s.*, m.id AS _mid, m.subject AS _msubj, m.snippet AS _msnip, m.body_text AS _mbody
        FROM sync_events s
        LEFT JOIN inbox_messages m
          ON m.linked_sync_event_id = s.id
          OR (s.external_id != '' AND m.external_id = s.external_id)
        WHERE s.review_state = 'pending'
        """
    ).fetchall()

    best: Dict[int, Dict[str, Any]] = {}
    for r in ev_rows:
        eid = r["id"]
        body = (r["_mbody"] or "") or (r["_msnip"] or "")
        score = len(body)
        cur = best.get(eid)
        if cur is None or score > cur["_score"]:
            best[eid] = {"row": r, "body": body, "_score": score}

    for eid, pack in best.items():
        s = pack["row"]
        subject = s["raw_subject"] or (pack["row"]["_msubj"] or "")
        body = pack["body"] or s["raw_snippet"] or ""
        st = _detect_status(subject, body)
        new_status = st["status"] or ""
        new_group = st["status_group"] or ""
        new_target = st["target_type"] or ""
        if not new_status:
            # 检测不到状态时保留原值，避免把 developer_account 事件误改写为空 app_listing
            new_status = s["proposed_status"] or ""
            new_group = s["proposed_status_group"] or ""
            new_target = s["target_type"] or ""
        new_app = _refresh_app_name(subject, body, s["detected_app_name"] or "")
        ev_dict = dict(s)
        ev_dict["target_type"] = new_target
        ev_dict["detected_app_name"] = new_app
        resolved_tid, _, _ = resolve_live_event_target(conn, ev_dict)
        old_tid = s["target_id"]
        tid_changed = resolved_tid != old_tid

        if (
            new_status != (s["proposed_status"] or "")
            or new_group != (s["proposed_status_group"] or "")
            or new_target != (s["target_type"] or "")
            or new_app != (s["detected_app_name"] or "")
            or tid_changed
        ):
            conn.execute(
                """
                UPDATE sync_events
                SET proposed_status = ?, proposed_status_group = ?, target_type = ?, detected_app_name = ?, target_id = ?
                WHERE id = ?
                """,
                (new_status, new_group, new_target, new_app, resolved_tid, eid),
            )
            events_updated += 1
            if tid_changed:
                targets_repaired += 1

        # 同步修正与该事件关联的 inbox_messages
        linked = conn.execute(
            """
            SELECT id, proposed_status, app_name, subject, snippet, body_text FROM inbox_messages
            WHERE linked_sync_event_id = ? OR (? != '' AND external_id = ?)
            """,
            (eid, s["external_id"] or "", s["external_id"] or ""),
        ).fetchall()
        for im in linked:
            upd: Dict[str, str] = {}
            if new_status and new_status != (im["proposed_status"] or ""):
                upd["proposed_status"] = new_status
            im_body = "\n".join(p for p in (im["body_text"], im["snippet"]) if p) or body
            refreshed = _refresh_app_name(im["subject"] or subject, im_body, im["app_name"] or "")
            if refreshed != (im["app_name"] or ""):
                upd["app_name"] = refreshed
            if upd:
                sets = ", ".join(f"{k} = ?" for k in upd)
                conn.execute(f"UPDATE inbox_messages SET {sets} WHERE id = ?", list(upd.values()) + [im["id"]])
                inbox_updated += 1

    # 2. 扫描 inbox_messages：命中 5 关键词或 app_name 为噪声词的记录
    like_clauses = " OR ".join(
        "(m.subject LIKE ? OR m.snippet LIKE ? OR m.body_text LIKE ?)" for _ in _REPARSE_STATUS_KEYWORDS
    )
    like_params: List[Any] = []
    for kw in _REPARSE_STATUS_KEYWORDS:
        like_params.extend([f"%{kw}%"] * 3)
    kw_rows = conn.execute(
        f"""
        SELECT * FROM inbox_messages m
        WHERE m.category != 'verification_code' AND ({like_clauses})
        """,
        like_params,
    ).fetchall()
    full_map: Dict[int, Any] = {r["id"]: r for r in kw_rows}

    # 轻量扫描噪声 app_name（不取正文），仅对命中行补取完整记录
    noise_ids = {
        r["id"]
        for r in conn.execute(
            "SELECT id, app_name FROM inbox_messages WHERE category != 'verification_code' AND app_name != ''"
        ).fetchall()
        if _is_noise_app_name(r["app_name"] or "")
    }
    missing = noise_ids - set(full_map.keys())
    if missing:
        ph = ",".join("?" for _ in missing)
        for r in conn.execute(
            f"SELECT * FROM inbox_messages WHERE id IN ({ph})", tuple(missing)
        ).fetchall():
            full_map[r["id"]] = r

    for mid, m in full_map.items():
        subject = m["subject"] or ""
        body = "\n".join(p for p in (m["body_text"], m["snippet"]) if p)
        st = _detect_status(subject, body)
        upd = {}
        new_status = st["status"] or ""
        if new_status and new_status != (m["proposed_status"] or ""):
            upd["proposed_status"] = new_status
        # 账号级邮件被重判为 developer_account 时，同步修正分类避免渠道汇总失真
        if st["target_type"] == "developer_account" and (m["category"] or "") not in ("verification_code", "account_notice"):
            upd["category"] = "account_notice"
        refreshed = _refresh_app_name(subject, body, m["app_name"] or "")
        if refreshed != (m["app_name"] or ""):
            upd["app_name"] = refreshed
        if upd:
            sets = ", ".join(f"{k} = ?" for k in upd)
            conn.execute(f"UPDATE inbox_messages SET {sets} WHERE id = ?", list(upd.values()) + [mid])
            inbox_updated += 1

    conn.commit()
    return {"events_updated": events_updated, "inbox_updated": inbox_updated, "targets_repaired": targets_repaired}
