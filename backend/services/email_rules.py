# -*- coding: utf-8 -*-
"""独立邮件自定义归类与判定规则引擎（与核心开放平台台账完全隔离）。"""

import re
from typing import Any, Dict, List, Optional, Tuple

from backend.security import utcnow_iso

CATEGORY_LABELS = {
    "verification_code": "验证码",
    "compliance_offline": "下架/冻结/整改",
    "review_result": "审核/上架结果",
    "account_notice": "账号/资质通知",
    "other": "其他通知",
}

DEFAULT_EMAIL_RULES: List[Dict[str, Any]] = [
    {
        "name": "验证码识别",
        "priority": 10,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "验证码|校验码|动态码|安全码|verification code|security code|OTP",
        "body_pattern": "验证码|校验码|动态码|verification code|security code|verify code",
        "exclude_pattern": "审核不通过|审核未通过|强制下架|被拉黑",
        "target_channel": "",
        "target_category": "verification_code",
        "target_category_label": "验证码",
        "target_judgment": "验证码通知",
        "notes": "提取各开放平台登录或安全校验验证码",
    },
    {
        "name": "权限合规审核可忽略通知",
        "priority": 20,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "权限审核|权限合规|ACL权限",
        "body_pattern": "权限审核已完成",
        "exclude_pattern": "",
        "target_channel": "",
        "target_category": "other",
        "target_category_label": "权限审核通知",
        "target_judgment": "可忽略通知",
        "notes": "权限审核类常规结果，不视为应用上下架异常",
    },
    {
        "name": "平台活动/积分/营销推广",
        "priority": 30,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "暖冬兑礼|暖冬礼遇|积分冲刺|积分好礼|活动通知|开发者福利",
        "body_pattern": "",
        "exclude_pattern": "",
        "target_channel": "",
        "target_category": "other",
        "target_category_label": "营销与活动",
        "target_judgment": "可忽略通知",
        "notes": "开发者运营活动、积分兑换等推广邮件",
    },
    {
        "name": "下架/冻结/拉黑/违规整改告警",
        "priority": 40,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "下架|冻结|拉黑|违规|违法|巡检|整改|处罚",
        "body_pattern": "被下架|强制下架|已冻结|拉黑|限期整改|违规行为|存在问题，请立即整改",
        "exclude_pattern": "已解冻",
        "target_channel": "",
        "target_category": "compliance_offline",
        "target_category_label": "下架/冻结/整改",
        "target_judgment": "高风险下架/冻结/整改",
        "notes": "识别应用被下架、冻结、拉黑及限期整改通知",
    },
    {
        "name": "审核驳回 / 不通过",
        "priority": 50,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "驳回|未通过|不通过|审核失败|拒绝",
        "body_pattern": "审核不通过|审核未通过|驳回原因|未通过审核",
        "exclude_pattern": "权限审核",
        "target_channel": "",
        "target_category": "review_result",
        "target_category_label": "审核/上架结果",
        "target_judgment": "审核驳回",
        "notes": "应用版本提交或更新被审核驳回",
    },
    {
        "name": "审核通过 / 发布上架 / 解冻",
        "priority": 60,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "审核通过|已上架|发布成功|上线成功|解冻",
        "body_pattern": "已审核通过|发布成功|已在vivo平台解冻",
        "exclude_pattern": "不通过|未通过|驳回|开发者账号|企业认证|实名认证|工单反馈",
        "target_channel": "",
        "target_category": "review_result",
        "target_category_label": "审核/上架结果",
        "target_judgment": "审核通过/上架",
        "notes": "应用审核通过、发布上架或解除冻结通知",
    },
    {
        "name": "账号 / 资质 / ICP备案 / 工单",
        "priority": 70,
        "enabled": 1,
        "match_mode": "any",
        "sender_pattern": "",
        "recipient_pattern": "",
        "subject_pattern": "备案|ICP|工单|开发者账号|实名认证|企业认证|营业执照|资质|联运|退款",
        "body_pattern": "主体备案|ICP备案|工单反馈|开发者账号企业认证",
        "exclude_pattern": "",
        "target_channel": "",
        "target_category": "account_notice",
        "target_category_label": "账号/资质通知",
        "target_judgment": "账号/资质/备案提醒",
        "notes": "账号安全、开发者资质、工单反馈及 ICP 备案通知",
    },
]


def ensure_default_email_rules(conn) -> int:
    """若规则表为空，幂等预置默认分类与判定规则，返回当前规则总数。"""
    cnt = conn.execute("SELECT COUNT(*) FROM email_classification_rules").fetchone()[0]
    if cnt == 0:
        now = utcnow_iso()
        for r in DEFAULT_EMAIL_RULES:
            conn.execute(
                """
                INSERT INTO email_classification_rules (
                    name, priority, enabled, match_mode,
                    sender_pattern, recipient_pattern, subject_pattern, body_pattern, exclude_pattern,
                    target_channel, target_category, target_category_label, target_judgment,
                    notes, hit_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    r["name"],
                    r["priority"],
                    r["enabled"],
                    r["match_mode"],
                    r["sender_pattern"],
                    r["recipient_pattern"],
                    r["subject_pattern"],
                    r["body_pattern"],
                    r["exclude_pattern"],
                    r["target_channel"],
                    r["target_category"],
                    r["target_category_label"],
                    r["target_judgment"],
                    r["notes"],
                    now,
                    now,
                ),
            )
        conn.commit()
    return int(conn.execute("SELECT COUNT(*) FROM email_classification_rules").fetchone()[0])


def load_active_email_rules(conn) -> List[Dict[str, Any]]:
    """加载全部启用的自定义邮件规则（按 priority ASC, id ASC 排序）。"""
    ensure_default_email_rules(conn)
    rows = conn.execute(
        """
        SELECT * FROM email_classification_rules
        WHERE enabled = 1
        ORDER BY priority ASC, id ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _match_pattern(pattern: str, text: str) -> bool:
    pat = (pattern or "").strip()
    if not pat:
        return False
    hay = text or ""
    if pat.lower().startswith("regex:"):
        raw_re = pat[6:].strip()
        if not raw_re:
            return False
        try:
            return bool(re.search(raw_re, hay, re.IGNORECASE | re.DOTALL))
        except re.error:
            return False
    tokens = [t.strip().lower() for t in re.split(r"[|\n,，]+", pat) if t.strip()]
    if not tokens:
        return False
    hay_low = hay.lower()
    return any(tok in hay_low for tok in tokens)


def _derive_default_judgment(category: str, proposed_status: str, category_label: str) -> str:
    st = (proposed_status or "").strip()
    if category == "verification_code":
        return "验证码通知"
    if st == "权限审核可忽略":
        return "可忽略通知"
    if st:
        return st
    return category_label or CATEGORY_LABELS.get(category, "其他通知")


def evaluate_email_with_rules(
    rules: List[Dict[str, Any]],
    *,
    sender: str = "",
    recipient: str = "",
    subject: str = "",
    body: str = "",
    default_parsed: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按规则优先级依次匹配发件人、收件人、主题与邮件正文原文，返回归类与判定结果。"""
    full_text = "\n".join(p for p in (sender, recipient, subject, body) if p)
    subj_body = "\n".join(p for p in (subject, body) if p)
    base = default_parsed or {}

    for rule in rules:
        if not rule.get("enabled", 1):
            continue
        excl = (rule.get("exclude_pattern") or "").strip()
        if excl and _match_pattern(excl, full_text):
            continue

        field_checks: List[Tuple[str, str]] = [
            (rule.get("sender_pattern") or "", sender or ""),
            (rule.get("recipient_pattern") or "", recipient or ""),
            (rule.get("subject_pattern") or "", subject or ""),
            (rule.get("body_pattern") or "", subj_body),
        ]
        active_checks = [(pat.strip(), txt) for pat, txt in field_checks if pat.strip()]
        if not active_checks:
            continue

        mode = (rule.get("match_mode") or "any").strip().lower()
        results = [_match_pattern(pat, txt) for pat, txt in active_checks]
        matched = all(results) if mode == "all" else any(results)
        if not matched:
            continue

        category = (rule.get("target_category") or "").strip() or (base.get("category") or "other")
        cat_label = (rule.get("target_category_label") or "").strip() or CATEGORY_LABELS.get(category, "其他通知")
        channel = (rule.get("target_channel") or "").strip() or (base.get("channel") or base.get("detected_platform") or "other")
        judgment = (rule.get("target_judgment") or "").strip() or cat_label
        return {
            "matched_rule_id": int(rule["id"]) if rule.get("id") else None,
            "matched_rule_name": rule.get("name") or "",
            "channel": channel,
            "category": category,
            "category_label": cat_label,
            "judgment_label": judgment,
        }

    fb_cat = (base.get("category") or "other").strip() or "other"
    fb_label = (base.get("category_label") or "").strip() or CATEGORY_LABELS.get(fb_cat, "其他通知")
    fb_ch = (base.get("channel") or base.get("detected_platform") or "other").strip() or "other"
    return {
        "matched_rule_id": None,
        "matched_rule_name": "",
        "channel": fb_ch,
        "category": fb_cat,
        "category_label": fb_label,
        "judgment_label": _derive_default_judgment(fb_cat, base.get("proposed_status") or "", fb_label),
    }


def reapply_email_rules_to_inbox(conn, *, limit: int = 0) -> Dict[str, Any]:
    """按当前启用规则批量重算历史归档邮件的归类与判定，并刷新各规则命中数。"""
    rules = load_active_email_rules(conn)
    sql = """
        SELECT id, channel, category, category_label, proposed_status,
               subject, sender, original_recipients, body_text, snippet,
               matched_rule_id, matched_rule_name, judgment_label
        FROM inbox_messages
        ORDER BY id DESC
    """
    params: Tuple[Any, ...] = ()
    if limit and limit > 0:
        sql += " LIMIT ?"
        params = (int(limit),)

    rows = conn.execute(sql, params).fetchall()
    updates: List[Tuple[Any, ...]] = []
    hit_counts: Dict[int, int] = {int(r["id"]): 0 for r in rules if r.get("id")}
    matched_total = 0

    for m in rows:
        body = (m["body_text"] or "") or (m["snippet"] or "")
        ev = evaluate_email_with_rules(
            rules,
            sender=m["sender"] or "",
            recipient=m["original_recipients"] or "",
            subject=m["subject"] or "",
            body=body,
            default_parsed={
                "channel": m["channel"] or "other",
                "category": m["category"] or "other",
                "category_label": m["category_label"] or "",
                "proposed_status": m["proposed_status"] or "",
            },
        )
        rid = ev["matched_rule_id"]
        if rid and rid in hit_counts:
            hit_counts[rid] += 1
            matched_total += 1

        if (
            ev["channel"] != (m["channel"] or "")
            or ev["category"] != (m["category"] or "")
            or ev["category_label"] != (m["category_label"] or "")
            or ev["judgment_label"] != (m["judgment_label"] or "")
            or rid != m["matched_rule_id"]
            or ev["matched_rule_name"] != (m["matched_rule_name"] or "")
        ):
            updates.append(
                (
                    ev["channel"],
                    ev["category"],
                    ev["category_label"],
                    ev["judgment_label"],
                    rid,
                    ev["matched_rule_name"],
                    m["id"],
                )
            )

    if updates:
        conn.executemany(
            """
            UPDATE inbox_messages
            SET channel = ?, category = ?, category_label = ?,
                judgment_label = ?, matched_rule_id = ?, matched_rule_name = ?
            WHERE id = ?
            """,
            updates,
        )

    conn.execute("UPDATE email_classification_rules SET hit_count = 0")
    for rid, cnt in hit_counts.items():
        if cnt > 0:
            conn.execute("UPDATE email_classification_rules SET hit_count = ? WHERE id = ?", (cnt, rid))

    conn.commit()
    return {
        "scanned": len(rows),
        "matched": matched_total,
        "updated": len(updates),
        "rules_active": len(rules),
    }
