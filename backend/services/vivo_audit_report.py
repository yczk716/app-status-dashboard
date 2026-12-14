# -*- coding: utf-8 -*-
"""vivo 免登录移动端审核报告（/wap/auditReport?code=...）提取、免登录 API 抓取与持久化缓存服务。"""

import email
import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.db import ensure_vivo_mobile_reports_table
from backend.security import decrypt_text, utcnow_iso

CN_TZ = timezone(timedelta(hours=8))

VIVO_MOBILE_REPORT_DETAIL_API = "https://dev.vivo.com.cn/webapi/h5/audit-report/detail"
_MOBILE_REPORT_URL_RE = re.compile(
    r"https?://dev\.vivo\.com\.cn/wap/auditReport\?[^\s\"'<>）)】]+",
    re.I,
)
_MOBILE_REPORT_CODE_RE = re.compile(r"[?&]code=([a-fA-F0-9]{16,64})", re.I)
_MOBILE_REPORT_ANCHOR_RE = re.compile(
    r'<a[^>]+href=["\'](https?://dev\.vivo\.com\.cn/wap/auditReport[^"\']+)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)


def _clean_html_inline(s: str) -> str:
    if not s:
        return ""
    txt = re.sub(r"<[^>]+>", " ", str(s))
    txt = unescape(txt)
    return " ".join(txt.replace("\r", " ").replace("\n", " ").split()).strip()


def _ms_to_cn_str(ms: Any) -> str:
    try:
        val = int(ms)
        if val <= 0:
            return ""
        dt = datetime.fromtimestamp(val / 1000.0, tz=CN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def preserve_vivo_report_links_in_html(html_text: str) -> str:
    """在剥离邮件 HTML 标签前，保留 vivo 免登录移动端审核报告原始 URL 到纯文本正文中。"""
    if not html_text or "wap/auditReport" not in html_text:
        return html_text

    def _repl(m: re.Match) -> str:
        href = unescape(m.group(1)).strip()
        label = _clean_html_inline(m.group(2)) or "免登录移动端审核报告"
        return f" {label}：{href} "

    return _MOBILE_REPORT_ANCHOR_RE.sub(_repl, html_text)


def extract_vivo_mobile_report_urls(text_or_html: str) -> List[Tuple[str, str]]:
    """从原始邮件 HTML 或纯文本中提取去重后的 (token, mobile_url) 列表。"""
    if not text_or_html or "wap/auditReport" not in text_or_html:
        return []
    raw = unescape(text_or_html)
    out: List[Tuple[str, str]] = []
    seen: set = set()
    for m in _MOBILE_REPORT_URL_RE.finditer(raw):
        url = m.group(0).rstrip(".,;)>】」'\"")
        cm = _MOBILE_REPORT_CODE_RE.search(url)
        if not cm:
            continue
        token = cm.group(1).strip()
        if not token or token in seen:
            continue
        seen.add(token)
        if "audit_source=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}audit_source=1"
        out.append((token, url))
    return out


def parse_vivo_audit_report_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """解析 vivo 免登录移动端审核报告接口 (/webapi/h5/audit-report/detail) 返回 JSON。"""
    code = payload.get("code")
    if code == 22401:
        return {
            "fetch_status": "expired",
            "package_name": "",
            "app_name": "",
            "version_name": "",
            "developer_name": "",
            "expire_at": "",
            "reject_summary": "免登录移动端审核报告已超过 14 天有效期",
            "reject_details": [],
            "evidence_urls": [],
        }
    if code != 0:
        return {
            "fetch_status": "error",
            "package_name": "",
            "app_name": "",
            "version_name": "",
            "developer_name": "",
            "expire_at": "",
            "reject_summary": "",
            "reject_details": [],
            "evidence_urls": [],
        }

    data = payload.get("data") or {}
    expire_at = _ms_to_cn_str(data.get("expireTime"))
    vos: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(data.get("auditReportDetailVo"), dict) and data["auditReportDetailVo"]:
        vos.append(("64位", data["auditReportDetailVo"]))
    if isinstance(data.get("auditReportDetailVo32"), dict) and data["auditReportDetailVo32"]:
        vos.append(("32位", data["auditReportDetailVo32"]))
    if not vos:
        return {
            "fetch_status": "empty",
            "package_name": "",
            "app_name": "",
            "version_name": "",
            "developer_name": "",
            "expire_at": expire_at,
            "reject_summary": "",
            "reject_details": [],
            "evidence_urls": [],
        }

    base = (vos[0][1].get("baseAppInfo") or {})
    pkg = str(base.get("packageName") or "").strip()
    app_name = str(base.get("appName") or "").strip()
    version_name = str(base.get("versionName") or "").strip()
    dev_name = str(base.get("developerName") or "").strip()

    reject_details: List[Dict[str, str]] = []
    evidence_urls: List[Dict[str, str]] = []
    seen_remarks: set = set()
    seen_ev: set = set()
    compat_notes: List[str] = []

    for arch, vo in vos:
        audit_info = vo.get("auditInfo") or {}
        for item in audit_info.get("rejectDetails") or []:
            if not isinstance(item, dict):
                continue
            field_desc = _clean_html_inline(item.get("auditFieldDesc") or "")
            remark = _clean_html_inline(item.get("auditRemark") or "")
            if not remark and not field_desc:
                continue
            key = (field_desc, remark)
            if key in seen_remarks:
                continue
            seen_remarks.add(key)
            reject_details.append({"arch": arch, "field": field_desc, "remark": remark})

        for ev in audit_info.get("evidenceInfos") or []:
            if not isinstance(ev, dict):
                continue
            lurl = str(ev.get("logUrl") or ev.get("url") or "").strip()
            if lurl and lurl not in seen_ev:
                seen_ev.add(lurl)
                evidence_urls.append({"name": str(ev.get("name") or "测试证据").strip(), "url": lurl})

        # 兼容解析 privacyInfo（隐私检测不通过明细，如有）
        priv_info = vo.get("privacyInfo") or {}
        if isinstance(priv_info, dict):
            for p_key in ("rejectDetails", "privacyList", "issueList", "problems", "detailList"):
                for p_item in priv_info.get(p_key) or []:
                    if isinstance(p_item, dict):
                        p_title = _clean_html_inline(p_item.get("title") or p_item.get("itemName") or p_item.get("auditFieldDesc") or "隐私合规")
                        p_desc = _clean_html_inline(p_item.get("desc") or p_item.get("problemDesc") or p_item.get("auditRemark") or p_item.get("content") or "")
                        if p_desc and (p_title, p_desc) not in seen_remarks:
                            seen_remarks.add((p_title, p_desc))
                            reject_details.append({"arch": arch, "field": p_title, "remark": p_desc})
            priv_pdf = str(priv_info.get("pdfUrl") or priv_info.get("reportUrl") or "").strip()
            if priv_pdf and priv_pdf not in seen_ev:
                seen_ev.add(priv_pdf)
                full_pdf = priv_pdf if priv_pdf.startswith("http") else f"https://dev.vivo.com.cn{priv_pdf}"
                evidence_urls.append({"name": "隐私检测报告", "url": full_pdf})

        # 兼容解析机测兼容性异常（如有闪退/启动失败等）
        compat = vo.get("compatibleInfo") or {}
        pr = ((compat.get("overview") or {}).get("passRate") or {}) if isinstance(compat, dict) else {}
        if isinstance(pr, dict) and int(pr.get("phoneNums") or 0) > 0:
            total_p = int(pr.get("phoneNums") or 0)
            pass_p = int(pr.get("passNums") or 0)
            if pass_p < total_p:
                issues = []
                for k, lbl in (
                    ("flashBackNums", "闪退"),
                    ("installFailNums", "安装失败"),
                    ("startFailNums", "启动失败"),
                    ("executeFailNums", "运行异常"),
                    ("stuckNums", "卡死"),
                    ("uiException", "UI异常"),
                ):
                    n = int(pr.get(k) or 0)
                    if n > 0:
                        issues.append(f"{lbl}{n}台")
                if issues:
                    compat_notes.append(f"机测兼容({pass_p}/{total_p}通过：{'、'.join(issues)})")

    parts: List[str] = []
    for d in reject_details:
        if d["field"] and d["remark"]:
            parts.append(f"【{d['field']}】{d['remark']}")
        elif d["remark"]:
            parts.append(d["remark"])
        elif d["field"]:
            parts.append(f"【{d['field']}】")
    if compat_notes:
        parts.append("；".join(dict.fromkeys(compat_notes)))

    summary = "；".join(parts).strip()
    return {
        "fetch_status": "ok" if (summary or pkg) else "empty",
        "package_name": pkg,
        "app_name": app_name,
        "version_name": version_name,
        "developer_name": dev_name,
        "expire_at": expire_at,
        "reject_summary": summary,
        "reject_details": reject_details,
        "evidence_urls": evidence_urls,
    }


def fetch_vivo_mobile_report_remote(token: str, timeout: int = 12) -> Dict[str, Any]:
    """免登录调用 vivo 移动端审核报告详情接口。"""
    url = f"{VIVO_MOBILE_REPORT_DETAIL_API}?token={token}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36",
            "Referer": f"https://dev.vivo.com.cn/wap/auditReport?code={token}&audit_source=1",
            "Accept": "application/json, text/plain, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body)


def record_vivo_mobile_report_url(
    conn,
    mobile_url: str,
    *,
    fallback_pkg: str = "",
    fallback_app: str = "",
    email_received_at: str = "",
) -> Optional[str]:
    """纯本地 DB 登记 vivo 移动端免登录审核报告 token（不发网络请求，幂等不覆盖已抓成功的正文）。"""
    pairs = extract_vivo_mobile_report_urls(mobile_url)
    if not pairs:
        return None
    token, clean_url = pairs[0]
    ensure_vivo_mobile_reports_table(conn)
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO vivo_mobile_audit_reports (
            token, mobile_url, package_name, app_name, email_received_at,
            fetch_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
        ON CONFLICT(token) DO UPDATE SET
            mobile_url = excluded.mobile_url,
            package_name = CASE WHEN vivo_mobile_audit_reports.package_name = '' THEN excluded.package_name ELSE vivo_mobile_audit_reports.package_name END,
            app_name = CASE WHEN vivo_mobile_audit_reports.app_name = '' THEN excluded.app_name ELSE vivo_mobile_audit_reports.app_name END,
            email_received_at = CASE WHEN excluded.email_received_at > vivo_mobile_audit_reports.email_received_at THEN excluded.email_received_at ELSE vivo_mobile_audit_reports.email_received_at END,
            updated_at = excluded.updated_at
        """,
        (token, clean_url, (fallback_pkg or "").strip(), (fallback_app or "").strip(), (email_received_at or "").strip(), now, now),
    )
    return token


def cache_vivo_mobile_report(
    conn,
    mobile_url: str,
    *,
    fallback_pkg: str = "",
    fallback_app: str = "",
    email_received_at: str = "",
    force: bool = False,
    fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """免登录抓取并永久缓存单条 vivo 移动端审核报告（已缓存成功或过期时跳过远端请求）。"""
    token = record_vivo_mobile_report_url(
        conn,
        mobile_url,
        fallback_pkg=fallback_pkg,
        fallback_app=fallback_app,
        email_received_at=email_received_at,
    )
    if not token:
        return {"ok": False, "status": "invalid_url"}

    existing = conn.execute("SELECT * FROM vivo_mobile_audit_reports WHERE token = ?", (token,)).fetchone()
    if existing and not force and existing["fetch_status"] in ("ok", "expired"):
        return {
            "ok": existing["fetch_status"] == "ok",
            "status": existing["fetch_status"],
            "cached": True,
            "token": token,
            "reject_summary": existing["reject_summary"],
        }

    fn = fetcher or fetch_vivo_mobile_report_remote
    now = utcnow_iso()
    try:
        raw_payload = fn(token)
        parsed = parse_vivo_audit_report_payload(raw_payload)
        pkg = parsed["package_name"] or (existing["package_name"] if existing else "") or (fallback_pkg or "").strip()
        app_name = parsed["app_name"] or (existing["app_name"] if existing else "") or (fallback_app or "").strip()
        conn.execute(
            """
            UPDATE vivo_mobile_audit_reports
            SET package_name = ?,
                app_name = ?,
                version_name = ?,
                developer_name = ?,
                expire_at = ?,
                fetch_status = ?,
                reject_summary = ?,
                reject_details_json = ?,
                evidence_urls_json = ?,
                raw_json = ?,
                fetched_at = ?,
                updated_at = ?
            WHERE token = ?
            """,
            (
                pkg,
                app_name,
                parsed["version_name"],
                parsed["developer_name"],
                parsed["expire_at"],
                parsed["fetch_status"],
                parsed["reject_summary"],
                json.dumps(parsed["reject_details"], ensure_ascii=False),
                json.dumps(parsed["evidence_urls"], ensure_ascii=False),
                json.dumps(raw_payload, ensure_ascii=False)[:16000],
                now,
                now,
                token,
            ),
        )
        conn.commit()
        return {
            "ok": parsed["fetch_status"] == "ok",
            "status": parsed["fetch_status"],
            "cached": False,
            "token": token,
            "package_name": pkg,
            "app_name": app_name,
            "reject_summary": parsed["reject_summary"],
        }
    except Exception as exc:
        conn.execute(
            "UPDATE vivo_mobile_audit_reports SET fetch_status = 'error', updated_at = ? WHERE token = ? AND fetch_status = 'pending'",
            (now, token),
        )
        conn.commit()
        return {"ok": False, "status": "error", "token": token, "error": str(exc)[:200]}


def fetch_pending_vivo_mobile_reports(
    conn,
    *,
    limit: int = 20,
    delay_sec: float = 0.2,
    fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, int]:
    """抓取所有处于 pending 状态的 vivo 移动端审核报告并永久落库。"""
    ensure_vivo_mobile_reports_table(conn)
    rows = conn.execute(
        """
        SELECT token, mobile_url, package_name, app_name, email_received_at
        FROM vivo_mobile_audit_reports
        WHERE fetch_status = 'pending'
        ORDER BY email_received_at DESC, created_at DESC
        LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()
    stats = {"processed": 0, "ok": 0, "expired": 0, "error": 0}
    for idx, r in enumerate(rows):
        if idx > 0 and delay_sec > 0 and fetcher is None:
            time.sleep(delay_sec)
        res = cache_vivo_mobile_report(
            conn,
            r["mobile_url"],
            fallback_pkg=r["package_name"],
            fallback_app=r["app_name"],
            email_received_at=r["email_received_at"],
            fetcher=fetcher,
        )
        stats["processed"] += 1
        st = res.get("status")
        if st == "ok":
            stats["ok"] += 1
        elif st == "expired":
            stats["expired"] += 1
        else:
            stats["error"] += 1
    return stats


def backfill_vivo_mobile_reports_from_imap(
    conn,
    *,
    days: int = 16,
    delay_sec: float = 0.25,
    fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """从已启用的 QQ 邮箱低频扫描近 N 天 vivo 审核未通过邮件原始 HTML，提取并缓存免登录移动端报告。"""
    from backend.services.email_sync import _decode_mime_words, _open_qq_imap, _to_cn_time_str

    ensure_vivo_mobile_reports_table(conn)
    cfgs = conn.execute("SELECT * FROM email_sync_configs WHERE enabled = 1 ORDER BY id ASC").fetchall()
    since_str = (datetime.now(CN_TZ) - timedelta(days=max(1, int(days)))).strftime("%d-%b-%Y")

    scanned_boxes = 0
    matched_emails = 0
    discovered_tokens: Dict[str, Dict[str, str]] = {}
    errors: List[str] = []

    for cfg in cfgs:
        scanned_boxes += 1
        imap = None
        try:
            pwd = decrypt_text(cfg["password_enc"] or "")
            if not pwd:
                continue
            imap = _open_qq_imap(cfg["username"], pwd, cfg["host"], cfg["port"])
            st_sel, _ = imap.select(cfg["folder"] or "INBOX", readonly=True)
            if st_sel != "OK":
                continue
            st_s, sdata = imap.uid("search", None, "SINCE", since_str, "FROM", "vivo")
            if st_s != "OK" or not sdata or not sdata[0]:
                continue
            uids = sdata[0].decode("ascii", errors="ignore").split()
            if not uids:
                continue

            # 第 1 步：批量只拉邮件头，精准筛出「审核未通过 / 审核不通过」UID
            reject_uids: List[str] = []
            for i in range(0, len(uids), 120):
                batch = uids[i : i + 120]
                st_h, hdata = imap.uid("fetch", ",".join(batch), "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])")
                if st_h != "OK":
                    continue
                for item in hdata:
                    if not (isinstance(item, tuple) and len(item) >= 2):
                        continue
                    meta_line = item[0].decode("ascii", errors="ignore")
                    um = re.search(r"UID\s+(\d+)", meta_line, re.I)
                    if not um:
                        continue
                    hdr_msg = email.message_from_bytes(item[1])
                    subj = _decode_mime_words(hdr_msg.get("Subject"))
                    if "审核未通过" in subj or "审核不通过" in subj:
                        reject_uids.append(um.group(1))

            matched_emails += len(reject_uids)
            # 第 2 步：倒序按小批次拉取驳回邮件正文提取移动端报告 URL
            for i in range(0, len(reject_uids), 25):
                batch = reject_uids[::-1][i : i + 25]
                st_f, fdata = imap.uid("fetch", ",".join(batch), "(RFC822)")
                if st_f != "OK":
                    continue
                for item in fdata:
                    if not (isinstance(item, tuple) and len(item) >= 2):
                        continue
                    msg = email.message_from_bytes(item[1])
                    recv_at = _to_cn_time_str(msg.get("Date") or "")
                    html_chunks: List[str] = []
                    for part in msg.walk():
                        ctype = (part.get_content_type() or "").lower()
                        if ctype in ("text/html", "text/plain"):
                            pl = part.get_payload(decode=True)
                            if pl:
                                html_chunks.append(pl.decode(part.get_content_charset() or "utf-8", errors="replace"))
                    full_txt = "\n".join(html_chunks)
                    pairs = extract_vivo_mobile_report_urls(full_txt)
                    if not pairs:
                        continue
                    pm = re.search(r"\b(com\.[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+)\b", full_txt)
                    fb_pkg = pm.group(1) if pm else ""
                    subj = _decode_mime_words(msg.get("Subject"))
                    am = re.search(r"[“\"]([^”\"\n]{2,40})[”\"]", subj)
                    fb_app = am.group(1).strip() if am else ""
                    for tk, murl in pairs:
                        prev = discovered_tokens.get(tk)
                        if not prev or recv_at > prev["received_at"]:
                            discovered_tokens[tk] = {
                                "url": murl,
                                "pkg": fb_pkg,
                                "app": fb_app,
                                "received_at": recv_at,
                            }
        except Exception as exc:
            errors.append(f"{cfg['username']}: {exc}")
        finally:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    pass

    fetched_new = 0
    cached_hit = 0
    expired_cnt = 0
    error_cnt = 0
    ordered = sorted(discovered_tokens.items(), key=lambda x: x[1]["received_at"], reverse=True)
    for idx, (_tk, info) in enumerate(ordered):
        res = cache_vivo_mobile_report(
            conn,
            info["url"],
            fallback_pkg=info["pkg"],
            fallback_app=info["app"],
            email_received_at=info["received_at"],
            fetcher=fetcher,
        )
        if res.get("cached"):
            cached_hit += 1
        else:
            if res.get("status") == "ok":
                fetched_new += 1
            elif res.get("status") == "expired":
                expired_cnt += 1
            else:
                error_cnt += 1
            if delay_sec > 0 and fetcher is None and idx + 1 < len(ordered):
                time.sleep(delay_sec)

    return {
        "ok": len(errors) == 0,
        "scanned_boxes": scanned_boxes,
        "matched_reject_emails": matched_emails,
        "unique_tokens": len(discovered_tokens),
        "fetched_new": fetched_new,
        "cached_hit": cached_hit,
        "expired": expired_cnt,
        "fetch_errors": error_cnt,
        "errors": errors,
    }
