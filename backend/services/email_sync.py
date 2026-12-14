# -*- coding: utf-8 -*-
"""QQ 邮箱纯 IMAP 实时监听与全量归档服务（长连接常驻，无时间间隔）。"""

import asyncio
import email
import imaplib
import queue
import re
import select
import threading
import time
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any, Dict, List, Optional, Tuple

from backend.db import get_connection
from backend.security import decrypt_text, utcnow_iso
from backend.services.email_parser import apply_sync_event, parse_notification_email
from backend.services.vivo_audit_report import (
    extract_vivo_mobile_report_urls,
    fetch_pending_vivo_mobile_reports,
    preserve_vivo_report_links_in_html,
    record_vivo_mobile_report_url,
)

CN_TZ = timezone(timedelta(hours=8))

QQ_IMAP_HOST = "imap.qq.com"
QQ_IMAP_PORT = 993

EMAIL_PROVIDER_PRESETS = {
    "qq.com": {"protocol": "IMAP", "host": QQ_IMAP_HOST, "port": QQ_IMAP_PORT, "use_ssl": 1},
    "foxmail.com": {"protocol": "IMAP", "host": QQ_IMAP_HOST, "port": QQ_IMAP_PORT, "use_ssl": 1},
}

_WATCHER_STATUS_LOCK = threading.Lock()
_WATCHER_STATUS: Dict[int, Dict[str, Any]] = {}
_WATCHER_RELOAD_EVENT = threading.Event()
_EVENT_SUBS_LOCK = threading.Lock()
_EVENT_SUBS: List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []


def subscribe_inbox_events(loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
    """订阅独立邮箱与验证码实时推送事件（SSE 消费者使用）。"""
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    with _EVENT_SUBS_LOCK:
        _EVENT_SUBS.append((loop, q))
    return q


def unsubscribe_inbox_events(loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
    """注销 SSE 事件订阅，防止断开连接后内存泄漏。"""
    with _EVENT_SUBS_LOCK:
        _EVENT_SUBS[:] = [(lp, qq) for lp, qq in _EVENT_SUBS if not (lp is loop and qq is q)]


def publish_inbox_event(event_type: str, payload: Dict[str, Any]) -> None:
    """跨线程向所有在线 SSE 客户端广播新验证码/新邮件/监听状态事件。"""
    with _EVENT_SUBS_LOCK:
        subs = list(_EVENT_SUBS)
    if not subs:
        return
    msg = {"event": event_type, "data": {**payload, "ts": _now_cn_str()}}

    def _enqueue(target_q: asyncio.Queue) -> None:
        if target_q.full():
            try:
                target_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            target_q.put_nowait(msg)
        except asyncio.QueueFull:
            pass

    stale: List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
    for lp, qq in subs:
        try:
            if lp.is_closed():
                stale.append((lp, qq))
                continue
            lp.call_soon_threadsafe(_enqueue, qq)
        except Exception:
            stale.append((lp, qq))

    if stale:
        stale_set = {(id(lp), id(qq)) for lp, qq in stale}
        with _EVENT_SUBS_LOCK:
            _EVENT_SUBS[:] = [
                (lp, qq) for lp, qq in _EVENT_SUBS if (id(lp), id(qq)) not in stale_set
            ]


def _now_cn_str() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _to_cn_time_str(date_hdr: str) -> str:
    if not date_hdr:
        return _now_cn_str()
    try:
        dt = parsedate_to_datetime(date_hdr)
        if dt is None:
            return _now_cn_str()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        else:
            dt = dt.astimezone(CN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return _now_cn_str()


def is_qq_email(address: str) -> bool:
    """校验是否为 QQ / Foxmail 邮箱地址。"""
    low = (address or "").strip().lower()
    return "@" in low and low.endswith(("@qq.com", "@foxmail.com"))


def suggest_email_server(address: str = "") -> Dict[str, Any]:
    """统一返回 QQ 邮箱 IMAP SSL 服务器参数。"""
    return {"protocol": "IMAP", "host": QQ_IMAP_HOST, "port": QQ_IMAP_PORT, "use_ssl": 1}


def _update_watcher_status(config_id: int, **fields: Any) -> None:
    with _WATCHER_STATUS_LOCK:
        cur = _WATCHER_STATUS.get(config_id, {"config_id": config_id, "total_received": 0})
        cur.update(fields)
        _WATCHER_STATUS[config_id] = cur


def _remove_watcher_status(config_id: int) -> None:
    with _WATCHER_STATUS_LOCK:
        _WATCHER_STATUS.pop(config_id, None)


def get_realtime_listener_status() -> Dict[int, Dict[str, Any]]:
    """返回各 QQ 监听邮箱长连接的实时状态快照。"""
    with _WATCHER_STATUS_LOCK:
        return {k: dict(v) for k, v in _WATCHER_STATUS.items()}


def notify_email_watcher_reload() -> None:
    """当 QQ 邮箱配置变更时立即唤醒后台监听协调器。"""
    _WATCHER_RELOAD_EVENT.set()


def _decode_mime_words(raw: Optional[str]) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            for enc in (charset, "utf-8", "gb18030", "gbk", "latin1"):
                if not enc:
                    continue
                try:
                    parts.append(chunk.decode(enc, errors="replace"))
                    break
                except Exception:
                    continue
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _strip_html(html_text: str) -> str:
    txt = preserve_vivo_report_links_in_html(html_text)
    txt = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", txt)
    txt = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = unescape(txt)
    lines = [re.sub(r"[ \t\r]+", " ", ln).strip() for ln in txt.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _extract_body_text(msg: Message) -> str:
    plain_parts: List[str] = []
    html_parts: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except Exception:
                text = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except Exception:
                text = payload.decode("utf-8", errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        return _strip_html("\n".join(html_parts)).strip()
    return ""


def _open_qq_imap(username: str, password: str, host: str = QQ_IMAP_HOST, port: int = QQ_IMAP_PORT) -> imaplib.IMAP4_SSL:
    client = imaplib.IMAP4_SSL(host or QQ_IMAP_HOST, int(port or QQ_IMAP_PORT), timeout=20)
    client.login(username, password)
    return client


def test_email_connection(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """测试 QQ 邮箱 IMAP (imap.qq.com:993) 授权码登录是否正常。"""
    username = (cfg.get("username") or "").strip()
    if not is_qq_email(username):
        return {"ok": False, "message": "仅支持接入 QQ 邮箱（@qq.com / @foxmail.com）"}

    password = cfg.get("password") or ""
    if not password and cfg.get("password_enc"):
        password = decrypt_text(cfg["password_enc"])
    folder = (cfg.get("folder") or "INBOX").strip() or "INBOX"
    host = (cfg.get("host") or QQ_IMAP_HOST).strip() or QQ_IMAP_HOST
    port = int(cfg.get("port") or QQ_IMAP_PORT)

    if not password:
        return {"ok": False, "message": "缺少 QQ 邮箱 16 位 IMAP 授权码"}

    try:
        imap = _open_qq_imap(username, password, host=host, port=port)
        try:
            status, data = imap.select(folder, readonly=True)
            if status != "OK":
                return {"ok": False, "message": f"选择文件夹 {folder} 失败: {data}"}
            msg_count = int(data[0].decode("ascii")) if data and data[0] else 0
            return {"ok": True, "message": f"QQ IMAP 登录成功，{folder} 共 {msg_count} 封邮件"}
        finally:
            try:
                imap.logout()
            except Exception:
                pass
    except Exception as exc:
        return {"ok": False, "message": f"QQ 邮箱连接或授权码认证失败: {exc}"}


def _fetch_uids_from_imap(
    imap: imaplib.IMAP4_SSL,
    last_uid: str,
    max_messages: int = 30,
) -> Tuple[List[Dict[str, Any]], str]:
    newest_uid = last_uid
    if last_uid.isdigit():
        st, data = imap.uid("search", None, f"UID {int(last_uid) + 1}:*")
    else:
        st, data = imap.uid("search", None, "ALL")
    if st != "OK":
        raise RuntimeError("QQ IMAP UID 搜索失败")

    uids = [u.decode("ascii") for u in (data[0] or b"").split() if u]
    if last_uid.isdigit():
        uids = [u for u in uids if int(u) > int(last_uid)]
    uids = uids[-max_messages:]

    results: List[Dict[str, Any]] = []
    for uid in uids:
        st, msg_data = imap.uid("fetch", uid, "(RFC822)")
        if st != "OK" or not msg_data or not msg_data[0]:
            continue
        raw_bytes = msg_data[0][1] if isinstance(msg_data[0], tuple) else None
        if not raw_bytes:
            continue
        msg = email.message_from_bytes(raw_bytes)
        msg_id = (msg.get("Message-ID") or f"imap-{uid}").strip()
        results.append({"ext_id": msg_id, "raw_msg": msg})
        newest_uid = uid
    return results, newest_uid


def _fetch_raw_messages(cfg: Dict[str, Any], max_messages: int = 50) -> Tuple[List[Dict[str, Any]], str]:
    username = cfg["username"]
    password = decrypt_text(cfg["password_enc"])
    folder = cfg.get("folder") or "INBOX"
    last_uid = (cfg.get("last_uid") or "").strip()
    host = (cfg.get("host") or QQ_IMAP_HOST).strip() or QQ_IMAP_HOST
    port = int(cfg.get("port") or QQ_IMAP_PORT)

    imap = _open_qq_imap(username, password, host=host, port=port)
    try:
        status, _ = imap.select(folder, readonly=True)
        if status != "OK":
            raise RuntimeError(f"无法打开 QQ 邮箱目录 {folder}")
        return _fetch_uids_from_imap(imap, last_uid, max_messages=max_messages)
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _extract_original_recipients(msg: Message, body: str, fallback_username: str) -> str:
    """提取原始收件地址（兼容统一转发箱场景：识别 X-Forwarded-To / Delivered-To / X-Original-To / 正文转发头）。"""
    seen = set()
    addrs: List[str] = []

    def _add_addr(raw: str) -> None:
        if not raw:
            return
        for found in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", raw):
            low = found.lower()
            if low not in seen:
                seen.add(low)
                addrs.append(found)

    for hdr in ("X-Forwarded-To", "X-Original-To", "Delivered-To", "To", "Cc"):
        for val in msg.get_all(hdr) or []:
            _add_addr(_decode_mime_words(val))

    if body:
        for line in body[:1800].splitlines()[:25]:
            if any(k in line.lower() for k in ("to:", "收件人", "原收件", "forward", "转发")):
                _add_addr(line)

    if fallback_username:
        _add_addr(fallback_username)
    return ", ".join(addrs)


def ingest_raw_email_messages(
    conn,
    cfg: Dict[str, Any],
    fetched: List[Dict[str, Any]],
    newest_uid: str,
) -> Dict[str, Any]:
    """将拉取到的 QQ 邮件列表去重解析并写入 inbox_messages 与 sync_events。"""
    config_id = cfg["id"]
    now = utcnow_iso()
    created_events = 0
    auto_applied = 0
    skipped_irrelevant = 0
    archived_messages = 0
    otp_count = 0

    from backend.services.email_rules import evaluate_email_with_rules, load_active_email_rules
    active_rules = load_active_email_rules(conn)
    rule_hits: Dict[int, int] = {}

    for item in fetched:
        ext_id = f"{config_id}:{item['ext_id']}"
        archived_exists = conn.execute(
            "SELECT id FROM inbox_messages WHERE external_id = ?",
            (ext_id,),
        ).fetchone()
        if archived_exists:
            continue

        msg = item["raw_msg"]
        subject = _decode_mime_words(msg.get("Subject"))
        sender = _decode_mime_words(msg.get("From"))
        body = _extract_body_text(msg)
        recipient = _extract_original_recipients(msg, body, cfg["username"])
        received_at = _to_cn_time_str(msg.get("Date") or "")

        parsed = parse_notification_email(
            subject=subject,
            body=body,
            sender=sender,
            recipient=recipient,
            received_at=received_at,
            conn=conn,
        )

        entity_id = parsed["detected_entity_id"] or cfg.get("linked_entity_id")
        entity_name = parsed["detected_entity_name"] or ""
        if entity_id and not entity_name:
            ent_row = conn.execute(
                "SELECT COALESCE(NULLIF(short_name, ''), full_name) AS name FROM entities WHERE id = ?",
                (entity_id,),
            ).fetchone()
            if ent_row:
                entity_name = ent_row["name"]

        # 邮箱完全隔离：只做独立归类与自定义规则判定，不再写入 sync_events 或触发交叉验证/变更核心台账
        rule_res = evaluate_email_with_rules(
            active_rules,
            sender=sender,
            recipient=recipient,
            subject=subject,
            body=body,
            default_parsed=parsed,
        )
        category = rule_res["category"] or "other"
        category_label = rule_res["category_label"] or "其他通知"
        channel = rule_res["channel"] or "other"
        judgment_label = rule_res["judgment_label"] or category_label
        matched_rule_id = rule_res["matched_rule_id"]
        matched_rule_name = rule_res["matched_rule_name"] or ""
        if matched_rule_id:
            rule_hits[matched_rule_id] = rule_hits.get(matched_rule_id, 0) + 1
        if category == "verification_code" or not parsed["is_relevant"]:
            skipped_irrelevant += 1

        conn.execute(
            """
            INSERT INTO inbox_messages (
                source_config_id, external_id, channel, category, category_label,
                verification_code, entity_id, entity_name, app_name, package_name,
                proposed_status, subject, sender, original_recipients, received_at,
                snippet, body_text, linked_sync_event_id,
                matched_rule_id, matched_rule_name, judgment_label, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                config_id,
                ext_id,
                channel,
                category,
                category_label,
                parsed.get("verification_code") or "",
                entity_id,
                entity_name,
                parsed.get("detected_app_name") or "",
                parsed.get("detected_package_name") or "",
                parsed.get("proposed_status") or "",
                subject[:300],
                sender[:200],
                recipient[:500],
                received_at,
                (body or subject or "")[:300],
                (body or "")[:8000],
                matched_rule_id,
                matched_rule_name,
                judgment_label,
                now,
            ),
        )
        archived_messages += 1
        if category == "verification_code":
            otp_count += 1
        if channel == "vivo" and "wap/auditReport" in (body or ""):
            try:
                for _tk, murl in extract_vivo_mobile_report_urls(body or ""):
                    record_vivo_mobile_report_url(
                        conn,
                        murl,
                        fallback_pkg=parsed.get("detected_package_name") or "",
                        fallback_app=parsed.get("detected_app_name") or "",
                        email_received_at=received_at,
                    )
            except Exception:
                pass

    for rid, cnt in rule_hits.items():
        conn.execute(
            "UPDATE email_classification_rules SET hit_count = hit_count + ? WHERE id = ?",
            (cnt, rid),
        )

    conn.execute(
        """
        UPDATE email_sync_configs
        SET last_uid = ?, last_sync_at = ?, last_status = '成功', last_error = '', updated_at = ?
        WHERE id = ?
        """,
        (newest_uid or cfg["last_uid"], now, now, config_id),
    )
    conn.commit()
    if otp_count > 0:
        publish_inbox_event("new_otp", {"config_id": config_id, "otp_count": otp_count, "archived_messages": archived_messages})
    if archived_messages > 0:
        publish_inbox_event("new_mail", {"config_id": config_id, "archived_messages": archived_messages, "otp_count": otp_count})
    return {
        "ok": True,
        "fetched": len(fetched),
        "created_events": created_events,
        "auto_applied": auto_applied,
        "skipped_irrelevant": skipped_irrelevant,
        "archived_messages": archived_messages,
        "otp_count": otp_count,
    }


def sync_email_config(conn, config_id: int, max_messages: int = 50) -> Dict[str, Any]:
    """执行一次指定 QQ 邮箱配置的按需拉取与全量归档。"""
    cfg_row = conn.execute("SELECT * FROM email_sync_configs WHERE id = ?", (config_id,)).fetchone()
    if not cfg_row:
        raise ValueError(f"邮箱同步配置 {config_id} 不存在")
    cfg = dict(cfg_row)
    if not is_qq_email(cfg.get("username") or ""):
        raise ValueError("仅支持 QQ 邮箱（@qq.com / @foxmail.com）")
    now = utcnow_iso()

    try:
        fetched, newest_uid = _fetch_raw_messages(cfg, max_messages=max_messages)
        res = ingest_raw_email_messages(conn, cfg, fetched, newest_uid)
        try:
            fetch_pending_vivo_mobile_reports(conn, limit=15, delay_sec=0.15)
        except Exception:
            pass
        return res
    except Exception as exc:
        conn.execute(
            """
            UPDATE email_sync_configs
            SET last_sync_at = ?, last_status = '失败', last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, str(exc)[:400], now, config_id),
        )
        conn.commit()
        return {"ok": False, "error": str(exc)}


def sync_all_enabled_emails(
    conn,
    max_messages: int = 25,
    config_id: Optional[int] = None,
) -> Dict[str, Any]:
    """立即拉取全部已启用的 QQ 监听邮箱（或指定 config_id），汇总归档与验证码计数。"""
    if config_id is not None:
        rows = conn.execute("SELECT id, name FROM email_sync_configs WHERE id = ?", (config_id,)).fetchall()
    else:
        rows = conn.execute("SELECT id, name FROM email_sync_configs WHERE enabled = 1 ORDER BY id ASC").fetchall()

    synced_configs = 0
    total_fetched = 0
    archived_messages = 0
    otp_count = 0
    created_events = 0
    errors: List[Dict[str, Any]] = []

    for row in rows:
        res = sync_email_config(conn, row["id"], max_messages=max_messages)
        if res.get("ok"):
            synced_configs += 1
            total_fetched += int(res.get("fetched") or 0)
            archived_messages += int(res.get("archived_messages") or 0)
            otp_count += int(res.get("otp_count") or 0)
            created_events += int(res.get("created_events") or 0)
        else:
            errors.append({"config_id": row["id"], "name": row["name"], "error": res.get("error") or "未知错误"})

    return {
        "ok": len(errors) == 0,
        "synced_configs": synced_configs,
        "fetched": total_fetched,
        "archived_messages": archived_messages,
        "otp_count": otp_count,
        "created_events": created_events,
        "errors": errors,
    }


def _parse_imap_uidnext(stat_data: Any) -> Optional[int]:
    """从 IMAP STATUS 响应（如 b'"INBOX" (MESSAGES 28966 UIDNEXT 28969)'）中解析 UIDNEXT。"""
    if not stat_data:
        return None
    for item in stat_data:
        txt = item.decode("ascii", errors="ignore") if isinstance(item, bytes) else str(item)
        m = re.search(r"UIDNEXT\s+(\d+)", txt, flags=re.I)
        if m:
            return int(m.group(1))
    return None


def _idle_wait_once(imap: imaplib.IMAP4_SSL, stop_flag: threading.Event, max_seconds: int = 180) -> bool:
    """在已建立的 IMAP4_SSL 长连接上执行一轮 RFC 2177 IDLE 等待。

    返回值 True 表示本轮收到服务端新邮件/变化通知或完成心跳周期，False 表示服务端明确不支持 IDLE 需改用 NOOP 长连接保活。
    """
    tag = imap._new_tag()
    raw_sock = getattr(imap, "sock", None)
    if raw_sock is None:
        raise RuntimeError("IMAP socket 未初始化")

    imap.send(tag + b" IDLE\r\n")
    # 等待服务端返回 '+ idling' 续行确认
    deadline = time.monotonic() + 8.0
    idle_entered = False
    while time.monotonic() < deadline and not stop_flag.is_set():
        line = imap.readline()
        if not line:
            raise EOFError("IMAP 连接在进入 IDLE 时断开")
        if line.startswith(b"+"):
            idle_entered = True
            break
        if line.startswith(tag):
            # 服务端直接拒绝了 IDLE（NO/BAD）
            return False
    if not idle_entered:
        return True

    got_push = False
    end_at = time.monotonic() + max_seconds
    while time.monotonic() < end_at and not stop_flag.is_set():
        # 检查 SSLSocket 缓冲是否已有未读字节（避免仅看底层 fd 阻塞）
        pending_fn = getattr(raw_sock, "pending", None)
        has_buffered = bool(pending_fn and pending_fn() > 0)
        if not has_buffered:
            rlist, _, _ = select.select([raw_sock], [], [], 1.0)
            if not rlist:
                continue
        line = imap.readline()
        if not line:
            raise EOFError("IMAP IDLE 长连接被服务端关闭")
        upper = line.upper()
        if b"EXISTS" in upper or b"RECENT" in upper:
            got_push = True
            break

    # 发送 DONE 结束本轮 IDLE 并消费 tagged 响应
    imap.send(b"DONE\r\n")
    done_deadline = time.monotonic() + 8.0
    while time.monotonic() < done_deadline:
        line = imap.readline()
        if not line or line.startswith(tag):
            break
    return True


def _watch_single_qq_mailbox(config_id: int, stop_flag: threading.Event) -> None:
    """单 QQ 邮箱 7×24 IMAP IDLE 实时长连接监听线程（新邮件秒级推送 + 断线自动重连）。"""
    backoff = 3
    while not stop_flag.is_set():
        imap = None
        try:
            conn = get_connection()
            try:
                row = conn.execute(
                    "SELECT * FROM email_sync_configs WHERE id = ? AND enabled = 1",
                    (config_id,),
                ).fetchone()
                if not row:
                    break
                cfg = dict(row)
            finally:
                conn.close()

            username = (cfg.get("username") or "").strip()
            if not is_qq_email(username) or not (cfg.get("password_enc") or ""):
                _update_watcher_status(
                    config_id,
                    state="异常",
                    mode="配置异常",
                    username=username,
                    last_error="非 QQ 邮箱或缺少 IMAP 授权码",
                )
                break

            password = decrypt_text(cfg["password_enc"])
            if not password:
                _update_watcher_status(
                    config_id,
                    state="异常",
                    mode="解密失败",
                    username=username,
                    last_error="IMAP 授权码解密失败，请重新保存",
                )
                break

            folder = cfg.get("folder") or "INBOX"
            host = cfg.get("host") or QQ_IMAP_HOST
            port = int(cfg.get("port") or QQ_IMAP_PORT)
            _update_watcher_status(config_id, state="连接中", mode="IMAP IDLE 7×24 长连接", username=username, last_error="")

            imap = _open_qq_imap(username, password, host=host, port=port)
            status, _ = imap.select(folder, readonly=True)
            if status != "OK":
                raise RuntimeError(f"无法打开 QQ 邮箱目录 {folder}")

            connected_since = _now_cn_str()
            idle_supported = True
            last_db_status = ""

            while not stop_flag.is_set():
                conn = get_connection()
                try:
                    fresh_row = conn.execute("SELECT * FROM email_sync_configs WHERE id = ? AND enabled = 1", (config_id,)).fetchone()
                    if not fresh_row:
                        return
                    fresh_cfg = dict(fresh_row)
                    last_uid = (fresh_cfg.get("last_uid") or "").strip()

                    if not last_uid.isdigit():
                        fetched, newest_uid = _fetch_uids_from_imap(imap, "", max_messages=30)
                    else:
                        fetched, newest_uid = _fetch_uids_from_imap(imap, last_uid, max_messages=50)

                    now_cn = _now_cn_str()
                    has_changes = bool(fetched) or (bool(newest_uid) and newest_uid != last_uid)
                    if has_changes:
                        res = ingest_raw_email_messages(conn, fresh_cfg, fetched, newest_uid)
                        try:
                            fetch_pending_vivo_mobile_reports(conn, limit=15, delay_sec=0.15)
                        except Exception:
                            pass
                        with _WATCHER_STATUS_LOCK:
                            prev_total = int((_WATCHER_STATUS.get(config_id) or {}).get("total_received") or 0)
                        _update_watcher_status(
                            config_id,
                            total_received=prev_total + int(res.get("archived_messages") or 0),
                            last_event_at=now_cn,
                        )
                        last_db_status = "监听中"
                    elif last_db_status != "监听中":
                        conn.execute(
                            "UPDATE email_sync_configs SET last_status = '监听中', last_error = '', updated_at = ? WHERE id = ?",
                            (utcnow_iso(), config_id),
                        )
                        conn.commit()
                        last_db_status = "监听中"
                finally:
                    conn.close()

                mode_label = "IMAP IDLE 7×24 长连接" if idle_supported else "IMAP 7×24 长连接保活"
                _update_watcher_status(
                    config_id,
                    state="监听中",
                    mode=mode_label,
                    username=username,
                    connected_since=connected_since,
                    last_heartbeat_at=_now_cn_str(),
                    last_error="",
                )
                publish_inbox_event(
                    "watcher_status",
                    {
                        "config_id": config_id,
                        "state": "监听中",
                        "mode": mode_label,
                        "last_heartbeat_at": _now_cn_str(),
                    },
                )
                backoff = 3

                if idle_supported:
                    ok_idle = _idle_wait_once(imap, stop_flag, max_seconds=180)
                    if not ok_idle:
                        idle_supported = False
                else:
                    if stop_flag.wait(5.0):
                        break

                if stop_flag.is_set():
                    break
                # 刷新目录状态（绕过部分服务端目录视图缓存）
                st_noop, _ = imap.noop()
                if st_noop != "OK":
                    raise RuntimeError(f"IMAP NOOP 异常: {st_noop}")
                st_sel, _ = imap.select(folder, readonly=True)
                if st_sel != "OK":
                    raise RuntimeError(f"IMAP SELECT 刷新异常: {st_sel}")

        except Exception as exc:
            err_msg = str(exc)[:220]
            _update_watcher_status(
                config_id,
                state="重连中",
                mode="长连接重连中",
                last_error=err_msg,
                last_heartbeat_at=_now_cn_str(),
            )
            publish_inbox_event(
                "watcher_status",
                {"config_id": config_id, "state": "重连中", "last_error": err_msg, "last_heartbeat_at": _now_cn_str()},
            )
            try:
                conn = get_connection()
                try:
                    conn.execute(
                        "UPDATE email_sync_configs SET last_status = '重连中', last_error = ?, updated_at = ? WHERE id = ?",
                        (err_msg, utcnow_iso(), config_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
            except Exception:
                pass
        finally:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    pass
        if stop_flag.wait(float(backoff)):
            break
        backoff = min(backoff * 2, 20)


async def email_realtime_loop(stop_event: asyncio.Event) -> None:
    """后台 QQ 邮箱实时长连接协调器：监控启用配置并管理守护监听线程。"""
    active: Dict[int, Tuple[str, threading.Event, threading.Thread]] = {}
    ticks = 0

    try:
        while not stop_event.is_set():
            need_sync = ticks == 0 or _WATCHER_RELOAD_EVENT.is_set() or (ticks % 15 == 0)
            if need_sync:
                _WATCHER_RELOAD_EVENT.clear()
                try:
                    conn = get_connection()
                    try:
                        rows = conn.execute(
                            """
                            SELECT id, username, password_enc, updated_at
                            FROM email_sync_configs
                            WHERE enabled = 1 AND LOWER(username) LIKE '%@qq.com'
                               OR (enabled = 1 AND LOWER(username) LIKE '%@foxmail.com')
                            """
                        ).fetchall()
                        desired = {
                            r["id"]: f"{r['username']}|{r['password_enc']}"
                            for r in rows
                            if is_qq_email(r["username"]) and r["password_enc"]
                        }
                    finally:
                        conn.close()

                    # 停止已禁用、已删除或密码已修改的旧监听线程
                    for cid in list(active.keys()):
                        sig, flag, th = active[cid]
                        if cid not in desired or desired[cid] != sig or not th.is_alive():
                            flag.set()
                            active.pop(cid, None)
                            if cid not in desired:
                                _remove_watcher_status(cid)

                    # 为新增或重建的 QQ 邮箱启动常驻长连接监听线程
                    for cid, sig in desired.items():
                        if cid not in active:
                            flag = threading.Event()
                            th = threading.Thread(
                                target=_watch_single_qq_mailbox,
                                args=(cid, flag),
                                name=f"qq-imap-watch-{cid}",
                                daemon=True,
                            )
                            th.start()
                            active[cid] = (sig, flag, th)
                except Exception:
                    pass

            ticks += 1
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
    finally:
        for _, (_, flag, _) in active.items():
            flag.set()
        for _, (_, _, th) in active.items():
            th.join(timeout=1.5)


def _fetch_batch_uids_from_imap(imap: imaplib.IMAP4_SSL, uids_chunk: List[str]) -> List[Tuple[str, Message]]:
    """在单次 UID FETCH 中批量获取一批邮件的 UID 与解析后 Message 对象。"""
    if not uids_chunk:
        return []
    uid_arg = ",".join(uids_chunk)
    st, msg_data = imap.uid("fetch", uid_arg, "(RFC822)")
    if st != "OK":
        raise RuntimeError(f"QQ IMAP 批量 FETCH 失败: {st}")
    parsed_msgs: List[Tuple[str, Message]] = []
    for item in msg_data or []:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta_bytes = item[0] if isinstance(item[0], bytes) else b""
        raw_bytes = item[1]
        if not isinstance(raw_bytes, bytes) or not raw_bytes:
            continue
        m_uid = re.search(rb"UID\s+(\d+)", meta_bytes)
        uid_str = m_uid.group(1).decode("ascii") if m_uid else ""
        msg = email.message_from_bytes(raw_bytes)
        msg_id = (msg.get("Message-ID") or (f"imap-{uid_str}" if uid_str else "")).strip()
        if not msg_id:
            continue
        parsed_msgs.append((msg_id, msg))
    return parsed_msgs


def backfill_qq_mailbox_history(
    config_id: int,
    batch_size: int = 100,
    workers: int = 2,
    max_body_len: int = 4000,
    progress_cb=None,
) -> Dict[str, Any]:
    """断点续传全量回溯归档指定 QQ 邮箱历史邮件（仅写 inbox_messages，绝不覆盖 sync_events/last_uid）。"""
    t_start = time.time()
    conn = get_connection()
    try:
        cfg_row = conn.execute("SELECT * FROM email_sync_configs WHERE id = ?", (config_id,)).fetchone()
        if not cfg_row:
            raise ValueError(f"邮箱配置 {config_id} 不存在")
        cfg = dict(cfg_row)
        username = (cfg.get("username") or "").strip()
        if not is_qq_email(username):
            raise ValueError("仅支持 QQ 邮箱历史全量回溯")
        password = decrypt_text(cfg["password_enc"])
        if not password:
            raise ValueError("QQ 邮箱授权码解密失败")
        host = (cfg.get("host") or QQ_IMAP_HOST).strip() or QQ_IMAP_HOST
        port = int(cfg.get("port") or QQ_IMAP_PORT)
        folder = (cfg.get("folder") or "INBOX").strip() or "INBOX"

        # 一次性预加载内存映射表与已归档 external_id，避免逐封查 SQLite
        email_map: Dict[str, Tuple[int, str]] = {}
        for r in conn.execute(
            """
            SELECT LOWER(d.email) AS em, d.entity_id, COALESCE(NULLIF(e.short_name, ''), e.full_name) AS ename
            FROM developer_accounts d JOIN entities e ON d.entity_id = e.id
            WHERE d.email LIKE '%@%'
            ORDER BY d.id ASC
            """
        ).fetchall():
            if r["em"] and r["em"] not in email_map:
                email_map[r["em"]] = (r["entity_id"], r["ename"])

        entities_list = [
            (r["id"], r["full_name"], r["short_name"] or r["full_name"])
            for r in conn.execute("SELECT id, full_name, short_name FROM entities").fetchall()
        ]

        pkg_map: Dict[str, Tuple[int, str, str]] = {}
        for r in conn.execute(
            """
            SELECT a.package_name, a.entity_id, COALESCE(NULLIF(e.short_name, ''), e.full_name) AS ename, a.app_name
            FROM app_listings a JOIN entities e ON a.entity_id = e.id
            WHERE a.package_name != ''
            """
        ).fetchall():
            if r["package_name"] not in pkg_map:
                pkg_map[r["package_name"]] = (r["entity_id"], r["ename"], r["app_name"])

        existing_ext_ids = {
            r[0]
            for r in conn.execute(
                "SELECT external_id FROM inbox_messages WHERE external_id LIKE ?",
                (f"{config_id}:%",),
            ).fetchall()
        }
    finally:
        conn.close()

    # 1. 拉取全部 UID（按从新到旧倒序切片）
    imap_init = _open_qq_imap(username, password, host=host, port=port)
    try:
        st_sel, _ = imap_init.select(folder, readonly=True)
        if st_sel != "OK":
            raise RuntimeError(f"无法打开 QQ 邮箱目录 {folder}")
        st_srch, data = imap_init.uid("search", None, "ALL")
        if st_srch != "OK":
            raise RuntimeError("QQ IMAP SEARCH ALL 失败")
        all_uids = [u.decode("ascii") for u in (data[0] or b"").split() if u]
    finally:
        try:
            imap_init.logout()
        except Exception:
            pass

    all_uids.reverse()
    total_uids = len(all_uids)
    chunks = [all_uids[i:i + batch_size] for i in range(0, total_uids, batch_size)]

    task_q: "queue.Queue[List[str]]" = queue.Queue()
    for ch in chunks:
        task_q.put(ch)

    state_lock = threading.Lock()
    stats = {
        "total_uids": total_uids,
        "total_batches": len(chunks),
        "done_batches": 0,
        "fetched": 0,
        "inserted": 0,
        "skipped_existing": 0,
        "failed_batches": 0,
    }

    def _resolve_entity_mem(recipient: str, full_text: str, pkg_first: str) -> Tuple[Optional[int], str]:
        if recipient:
            for addr in re.split(r"[,;\s]+", recipient):
                hit = email_map.get(addr.strip().lower())
                if hit:
                    return hit
        for eid, full_name, short_name in entities_list:
            if full_name in full_text or (short_name and len(short_name) >= 2 and short_name in full_text):
                return eid, short_name
        if pkg_first and pkg_first in pkg_map:
            peid, pename, _ = pkg_map[pkg_first]
            return peid, pename
        if cfg.get("linked_entity_id"):
            for eid, _, short_name in entities_list:
                if eid == cfg["linked_entity_id"]:
                    return eid, short_name
        return None, ""

    def _worker(worker_idx: int) -> None:
        imap_cli = None
        try:
            while True:
                try:
                    chunk = task_q.get_nowait()
                except queue.Empty:
                    break

                batch_msgs: Optional[List[Tuple[str, Message]]] = None
                for attempt in range(3):
                    try:
                        if imap_cli is None:
                            imap_cli = _open_qq_imap(username, password, host=host, port=port)
                            st_s, _ = imap_cli.select(folder, readonly=True)
                            if st_s != "OK":
                                raise RuntimeError(f"SELECT {folder} 失败")
                        batch_msgs = _fetch_batch_uids_from_imap(imap_cli, chunk)
                        break
                    except Exception:
                        if imap_cli is not None:
                            try:
                                imap_cli.logout()
                            except Exception:
                                pass
                            imap_cli = None
                        # 若并发 worker >= 1 遇到 QQ 并发登录拒绝，尝试短暂退避重试
                        time.sleep([2, 5, 10][attempt])

                if batch_msgs is None:
                    with state_lock:
                        stats["failed_batches"] += 1
                        stats["done_batches"] += 1
                    task_q.task_done()
                    continue

                now_iso = utcnow_iso()
                insert_rows: List[Tuple[Any, ...]] = []
                skipped_cnt = 0

                for msg_id, msg in batch_msgs:
                    ext_id = f"{config_id}:{msg_id}"
                    with state_lock:
                        if ext_id in existing_ext_ids:
                            skipped_cnt += 1
                            continue
                        existing_ext_ids.add(ext_id)

                    subject = _decode_mime_words(msg.get("Subject"))
                    sender = _decode_mime_words(msg.get("From"))
                    body = _extract_body_text(msg)
                    recipient = _extract_original_recipients(msg, body, username)
                    received_at = _to_cn_time_str(msg.get("Date") or "")

                    parsed = parse_notification_email(
                        subject=subject,
                        body=body,
                        sender=sender,
                        recipient=recipient,
                        received_at=received_at,
                        conn=None,
                    )
                    pkg_first = parsed.get("detected_package_name") or ""
                    eid, ename = _resolve_entity_mem(recipient, f"{subject}\n{body}", pkg_first)
                    app_name = parsed.get("detected_app_name") or ""
                    if not app_name and pkg_first and pkg_first in pkg_map:
                        app_name = pkg_map[pkg_first][2]

                    insert_rows.append((
                        config_id,
                        ext_id,
                        parsed.get("channel") or "other",
                        parsed.get("category") or "other",
                        parsed.get("category_label") or "其他通知",
                        parsed.get("verification_code") or "",
                        eid,
                        ename,
                        app_name,
                        pkg_first,
                        parsed.get("proposed_status") or "",
                        subject[:300],
                        sender[:200],
                        recipient[:500],
                        received_at,
                        (body or subject or "")[:300],
                        (body or "")[:max_body_len],
                        None,
                        now_iso,
                    ))

                if insert_rows:
                    w_conn = get_connection()
                    try:
                        w_conn.executemany(
                            """
                            INSERT OR IGNORE INTO inbox_messages (
                                source_config_id, external_id, channel, category, category_label,
                                verification_code, entity_id, entity_name, app_name, package_name,
                                proposed_status, subject, sender, original_recipients, received_at,
                                snippet, body_text, linked_sync_event_id, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            insert_rows,
                        )
                        w_conn.commit()
                    finally:
                        w_conn.close()

                with state_lock:
                    stats["fetched"] += len(batch_msgs)
                    stats["inserted"] += len(insert_rows)
                    stats["skipped_existing"] += skipped_cnt
                    stats["done_batches"] += 1
                    snap = dict(stats)
                if progress_cb and (snap["done_batches"] % 10 == 0 or snap["done_batches"] == snap["total_batches"]):
                    progress_cb(snap)

                task_q.task_done()
        finally:
            if imap_cli is not None:
                try:
                    imap_cli.logout()
                except Exception:
                    pass

    worker_count = max(1, min(int(workers), len(chunks) or 1))
    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(worker_count)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    stats["elapsed_seconds"] = round(time.time() - t_start, 2)
    return stats

