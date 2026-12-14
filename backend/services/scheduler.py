# -*- coding: utf-8 -*-
"""后台轻量级定时轮询调度器（每 60 秒检查到期的邮箱与平台 API 同步任务）。"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.db import get_connection, is_entity_channel_locked
from backend.routers.spend import invalidate_spend_cache, warmup_default_spend_cache
from backend.services.ad_spend import sync_oppo_target_bids, sync_spend_accounts
from backend.services.honor_spend import sync_honor_target_bids
from backend.services.vivo_spend import sync_vivo_target_bids
from backend.services.multi_channel_sync import sync_entity_channel
from backend.services.oppo_sync import sync_oppo_entity_openapi
from backend.services.platform_api import sync_platform_api_config


def _is_due(last_sync_at: str, interval_minutes: int) -> bool:
    if not last_sync_at:
        return True
    try:
        s = str(last_sync_at).strip().replace("T", " ").rstrip("Z")[:19]
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - dt >= timedelta(minutes=max(1, int(interval_minutes or 15)))
    except Exception:
        return True


def _run_due_jobs_sync() -> None:
    conn = get_connection()
    try:
        api_cfgs = conn.execute(
            "SELECT id, last_sync_at, poll_interval_minutes FROM platform_api_configs WHERE enabled = 1"
        ).fetchall()
        for row in api_cfgs:
            if _is_due(row["last_sync_at"], row["poll_interval_minutes"]):
                sync_platform_api_config(conn, row["id"])

        oppo_cfgs = conn.execute(
            """
            SELECT entity_id, last_sync_at, poll_interval_minutes
            FROM oppo_sync_accounts
            WHERE enabled = 1 AND client_id != '' AND client_secret_enc != ''
            """
        ).fetchall()
        for row in oppo_cfgs:
            if is_entity_channel_locked(conn, row["entity_id"], "oppo"):
                continue
            if _is_due(row["last_sync_at"], row["poll_interval_minutes"]):
                try:
                    sync_oppo_entity_openapi(conn, row["entity_id"], actor="scheduler_oppo")
                except Exception:
                    continue

        ch_cfgs = conn.execute(
            """
            SELECT entity_id, platform, last_sync_at, poll_interval_minutes
            FROM entity_channel_apis
            WHERE enabled = 1 AND client_id != '' AND client_secret_enc != ''
            """
        ).fetchall()
        for row in ch_cfgs:
            if is_entity_channel_locked(conn, row["entity_id"], row["platform"]):
                continue
            if _is_due(row["last_sync_at"], row["poll_interval_minutes"]):
                try:
                    sync_entity_channel(conn, row["entity_id"], row["platform"], actor="scheduler_channel")
                except Exception:
                    continue

        spend_cfgs = conn.execute(
            """
            SELECT id, channel, last_sync_at, poll_interval_minutes
            FROM ad_spend_accounts
            WHERE enabled = 1 AND owner_id != '' AND api_id != '' AND api_key_enc != ''
            """
        ).fetchall()
        spend_updated = False
        for row in spend_cfgs:
            # 消耗数据严格每 2 小时拉取一次，其余时间完全复用缓存
            if _is_due(row["last_sync_at"], max(120, int(row["poll_interval_minutes"] or 120))):
                try:
                    sync_spend_accounts(
                        conn,
                        account_id=row["id"],
                        days=2,
                        include_today=True,
                        sync_bids=False,
                        actor="scheduler_spend",
                    )
                    spend_updated = True
                    invalidate_spend_cache()
                except Exception:
                    continue

        # 消耗报表关联的出价/流量场景等元数据每 24 小时拉取一次（OPPO 与 vivo 分别校验）
        has_bids_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ad_spend_bids'"
        ).fetchone()

        has_oppo_spend = any((r["channel"] or "oppo") == "oppo" for r in spend_cfgs)
        if has_oppo_spend:
            last_oppo_bids_at = ""
            if has_bids_tbl:
                mx_row = conn.execute("SELECT MAX(synced_at) AS mx FROM ad_spend_bids WHERE channel = 'oppo'").fetchone()
                last_oppo_bids_at = (mx_row["mx"] or "") if mx_row else ""
            if _is_due(last_oppo_bids_at, 1440):
                try:
                    sync_oppo_target_bids(conn, days=30, max_workers=6, actor="scheduler_bids_daily")
                    spend_updated = True
                except Exception:
                    pass

        has_vivo_spend = any((r["channel"] or "oppo") == "vivo" for r in spend_cfgs)
        if has_vivo_spend:
            last_vivo_bids_at = ""
            if has_bids_tbl:
                mx_row = conn.execute("SELECT MAX(synced_at) AS mx FROM ad_spend_bids WHERE channel = 'vivo'").fetchone()
                last_vivo_bids_at = (mx_row["mx"] or "") if mx_row else ""
            if _is_due(last_vivo_bids_at, 1440):
                try:
                    sync_vivo_target_bids(conn, days=30, max_workers=2, actor="scheduler_vivo_bids_daily")
                    spend_updated = True
                except Exception:
                    pass

        has_honor_spend = any((r["channel"] or "oppo") == "rongyao" for r in spend_cfgs)
        if has_honor_spend:
            last_honor_bids_at = ""
            if has_bids_tbl:
                mx_row = conn.execute("SELECT MAX(synced_at) AS mx FROM ad_spend_bids WHERE channel = 'rongyao'").fetchone()
                last_honor_bids_at = (mx_row["mx"] or "") if mx_row else ""
            if _is_due(last_honor_bids_at, 1440):
                try:
                    sync_honor_target_bids(conn, days=30, max_workers=3, actor="scheduler_honor_bids_daily")
                    spend_updated = True
                except Exception:
                    pass

        if spend_updated:
            invalidate_spend_cache()
            warmup_default_spend_cache(conn)
    finally:
        conn.close()


async def scheduler_loop(stop_event: asyncio.Event) -> None:
    """后台非阻塞轮询主循环。"""
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(_run_due_jobs_sync)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            continue
