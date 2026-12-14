# -*- coding: utf-8 -*-
"""SQLite 数据库初始化、连接工厂、审计日志与主体状态重算逻辑。"""

import json
import sqlite3
from pathlib import Path
from typing import Any, Optional

from backend.config import APP_ADMIN_PASSWORD, APP_ADMIN_USER, DB_PATH
from backend.security import hash_password, utcnow_iso

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL UNIQUE,
    short_name TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    entity_status TEXT NOT NULL DEFAULT '待完善',
    manual_status_override TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_short_name ON entities(short_name);
CREATE INDEX IF NOT EXISTS idx_entities_status ON entities(entity_status);

CREATE TABLE IF NOT EXISTS developer_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    password_enc TEXT NOT NULL DEFAULT '',
    account_status TEXT NOT NULL DEFAULT '待核实',
    raw_status TEXT NOT NULL DEFAULT '',
    portal_url TEXT NOT NULL DEFAULT '',
    complaint_reason TEXT NOT NULL DEFAULT '',
    freeze_until TEXT NOT NULL DEFAULT '',
    extra_accounts_json TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_id, platform)
);

CREATE INDEX IF NOT EXISTS idx_dev_acc_entity ON developer_accounts(entity_id);
CREATE INDEX IF NOT EXISTS idx_dev_acc_platform ON developer_accounts(platform);
CREATE INDEX IF NOT EXISTS idx_dev_acc_email ON developer_accounts(email);
CREATE INDEX IF NOT EXISTS idx_dev_acc_status ON developer_accounts(account_status);

CREATE TABLE IF NOT EXISTS app_listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_name TEXT NOT NULL DEFAULT '',
    sheet_type TEXT NOT NULL DEFAULT '商店',
    app_code TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    app_id TEXT NOT NULL DEFAULT '',
    raw_company TEXT NOT NULL DEFAULT '',
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    secondary_entity_name TEXT NOT NULL DEFAULT '',
    ui_version TEXT NOT NULL DEFAULT '',
    csj_account TEXT NOT NULL DEFAULT '',
    promo_channel TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    market TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    online_version_name TEXT NOT NULL DEFAULT '',
    online_version_code TEXT NOT NULL DEFAULT '',
    promo_status TEXT NOT NULL DEFAULT '',
    listing_status TEXT NOT NULL DEFAULT '',
    status_group TEXT NOT NULL DEFAULT '未提交/待定',
    update_version_name TEXT NOT NULL DEFAULT '',
    update_version_code TEXT NOT NULL DEFAULT '',
    submit_time TEXT NOT NULL DEFAULT '',
    beian_name TEXT NOT NULL DEFAULT '',
    wx_bind_status TEXT NOT NULL DEFAULT '',
    download_url TEXT NOT NULL DEFAULT '',
    reject_reason TEXT NOT NULL DEFAULT '',
    rectify_reason TEXT NOT NULL DEFAULT '',
    short_desc TEXT NOT NULL DEFAULT '',
    app_intro TEXT NOT NULL DEFAULT '',
    freeze_until TEXT NOT NULL DEFAULT '',
    extra_json TEXT NOT NULL DEFAULT '{}',
    source_row_key TEXT NOT NULL UNIQUE,
    last_synced_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_app_entity ON app_listings(entity_id);
CREATE INDEX IF NOT EXISTS idx_app_sheet ON app_listings(sheet_name);
CREATE INDEX IF NOT EXISTS idx_app_channel ON app_listings(channel);
CREATE INDEX IF NOT EXISTS idx_app_status_group ON app_listings(status_group);
CREATE INDEX IF NOT EXISTS idx_app_pkg ON app_listings(package_name);
CREATE INDEX IF NOT EXISTS idx_app_name ON app_listings(app_name);

CREATE TABLE IF NOT EXISTS rectification_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_sheet TEXT NOT NULL DEFAULT '',
    app_code TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    raw_company TEXT NOT NULL DEFAULT '',
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    package_name TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    version_name TEXT NOT NULL DEFAULT '',
    version_code TEXT NOT NULL DEFAULT '',
    rectify_status TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    event_time TEXT NOT NULL DEFAULT '',
    freeze_until TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    dedup_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rect_entity ON rectification_records(entity_id);
CREATE INDEX IF NOT EXISTS idx_rect_channel ON rectification_records(channel);
CREATE INDEX IF NOT EXISTS idx_rect_pkg ON rectification_records(package_name);

CREATE TABLE IF NOT EXISTS email_sync_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    protocol TEXT NOT NULL DEFAULT 'IMAP',
    host TEXT NOT NULL DEFAULT '',
    port INTEGER NOT NULL DEFAULT 993,
    use_ssl INTEGER NOT NULL DEFAULT 1,
    username TEXT NOT NULL DEFAULT '',
    password_enc TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT 'INBOX',
    linked_entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    auto_apply INTEGER NOT NULL DEFAULT 0,
    poll_interval_minutes INTEGER NOT NULL DEFAULT 15,
    last_uid TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '未运行',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_api_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    platform TEXT NOT NULL,
    client_id TEXT NOT NULL DEFAULT '',
    client_secret_enc TEXT NOT NULL DEFAULT '',
    extra_config_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 0,
    auto_apply INTEGER NOT NULL DEFAULT 0,
    poll_interval_minutes INTEGER NOT NULL DEFAULT 60,
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '未运行',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    source_config_id INTEGER,
    external_id TEXT NOT NULL DEFAULT '',
    raw_subject TEXT NOT NULL DEFAULT '',
    raw_sender TEXT NOT NULL DEFAULT '',
    raw_received_at TEXT NOT NULL DEFAULT '',
    raw_snippet TEXT NOT NULL DEFAULT '',
    detected_platform TEXT NOT NULL DEFAULT '',
    detected_entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    detected_app_name TEXT NOT NULL DEFAULT '',
    detected_package_name TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT '',
    target_id INTEGER,
    proposed_status TEXT NOT NULL DEFAULT '',
    proposed_status_group TEXT NOT NULL DEFAULT '',
    proposed_reason TEXT NOT NULL DEFAULT '',
    proposed_freeze_until TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'low',
    review_state TEXT NOT NULL DEFAULT 'pending',
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sync_events_state ON sync_events(review_state);
CREATE INDEX IF NOT EXISTS idx_sync_events_ext ON sync_events(source_type, external_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER,
    target_label TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    before_json TEXT NOT NULL DEFAULT '{}',
    after_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_logs(target_type, target_id);

CREATE TABLE IF NOT EXISTS admin_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'admin',
    permissions_json TEXT NOT NULL DEFAULT '',
    spend_channels_json TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    last_login_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oppo_sync_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL UNIQUE REFERENCES entities(id) ON DELETE CASCADE,
    dev_id TEXT NOT NULL DEFAULT '',
    company_name TEXT NOT NULL DEFAULT '',
    client_id TEXT NOT NULL DEFAULT '',
    client_secret_enc TEXT NOT NULL DEFAULT '',
    cookie_enc TEXT NOT NULL DEFAULT '',
    sync_mode TEXT NOT NULL DEFAULT 'openapi',
    session_status TEXT NOT NULL DEFAULT '未接入',
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_sync_summary TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    total_apps INTEGER NOT NULL DEFAULT 0,
    online_apps INTEGER NOT NULL DEFAULT 0,
    reviewing_apps INTEGER NOT NULL DEFAULT 0,
    rejected_apps INTEGER NOT NULL DEFAULT 0,
    frozen_apps INTEGER NOT NULL DEFAULT 0,
    offline_apps INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 0,
    auto_apply INTEGER NOT NULL DEFAULT 1,
    poll_interval_minutes INTEGER NOT NULL DEFAULT 30,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_oppo_acc_entity ON oppo_sync_accounts(entity_id);

CREATE TABLE IF NOT EXISTS oppo_app_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    dev_id TEXT NOT NULL DEFAULT '',
    app_id TEXT NOT NULL,
    app_name TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    audit_status TEXT NOT NULL DEFAULT '',
    audit_status_name TEXT NOT NULL DEFAULT '',
    latest_version_name TEXT NOT NULL DEFAULT '',
    latest_version_code TEXT NOT NULL DEFAULT '',
    online_status TEXT NOT NULL DEFAULT '',
    online_version_name TEXT NOT NULL DEFAULT '',
    online_version_code TEXT NOT NULL DEFAULT '',
    online_time TEXT NOT NULL DEFAULT '',
    is_freeze INTEGER NOT NULL DEFAULT 0,
    operation_time TEXT NOT NULL DEFAULT '',
    reject_reason TEXT NOT NULL DEFAULT '',
    modify_advice TEXT NOT NULL DEFAULT '',
    privacy_report_url TEXT NOT NULL DEFAULT '',
    extracted_app_code TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_id, app_id)
);

CREATE INDEX IF NOT EXISTS idx_oppo_snap_entity ON oppo_app_snapshots(entity_id);
CREATE INDEX IF NOT EXISTS idx_oppo_snap_pkg ON oppo_app_snapshots(package_name);
CREATE INDEX IF NOT EXISTS idx_oppo_snap_online ON oppo_app_snapshots(online_status);

CREATE TABLE IF NOT EXISTS inbox_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_config_id INTEGER REFERENCES email_sync_configs(id) ON DELETE SET NULL,
    external_id TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL DEFAULT 'other',
    category TEXT NOT NULL DEFAULT 'other',
    category_label TEXT NOT NULL DEFAULT '其他通知',
    verification_code TEXT NOT NULL DEFAULT '',
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    entity_name TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    proposed_status TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    original_recipients TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL DEFAULT '',
    snippet TEXT NOT NULL DEFAULT '',
    body_text TEXT NOT NULL DEFAULT '',
    linked_sync_event_id INTEGER REFERENCES sync_events(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inbox_cat_time ON inbox_messages(category, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbox_ch_time ON inbox_messages(channel, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbox_ch_pkg ON inbox_messages(channel, package_name);
CREATE INDEX IF NOT EXISTS idx_inbox_ch_app ON inbox_messages(channel, app_name);
CREATE INDEX IF NOT EXISTS idx_inbox_entity ON inbox_messages(entity_id);
CREATE INDEX IF NOT EXISTS idx_inbox_code ON inbox_messages(verification_code);

CREATE TABLE IF NOT EXISTS entity_channel_apis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    client_id TEXT NOT NULL DEFAULT '',
    client_secret_enc TEXT NOT NULL DEFAULT '',
    extra_config_json TEXT NOT NULL DEFAULT '{}',
    session_status TEXT NOT NULL DEFAULT '待同步',
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_sync_summary TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    total_apps INTEGER NOT NULL DEFAULT 0,
    online_apps INTEGER NOT NULL DEFAULT 0,
    reviewing_apps INTEGER NOT NULL DEFAULT 0,
    rejected_apps INTEGER NOT NULL DEFAULT 0,
    frozen_apps INTEGER NOT NULL DEFAULT 0,
    offline_apps INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    poll_interval_minutes INTEGER NOT NULL DEFAULT 30,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_id, platform)
);

CREATE INDEX IF NOT EXISTS idx_ent_ch_api_entity ON entity_channel_apis(entity_id);
CREATE INDEX IF NOT EXISTS idx_ent_ch_api_plat ON entity_channel_apis(platform);

CREATE TABLE IF NOT EXISTS channel_app_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    app_id TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    app_type TEXT NOT NULL DEFAULT 'Android',
    release_state TEXT NOT NULL DEFAULT '',
    listing_status TEXT NOT NULL DEFAULT '',
    status_group TEXT NOT NULL DEFAULT '未提交/待定',
    latest_version_name TEXT NOT NULL DEFAULT '',
    online_version_name TEXT NOT NULL DEFAULT '',
    operation_time TEXT NOT NULL DEFAULT '',
    reject_reason TEXT NOT NULL DEFAULT '',
    privacy_url TEXT NOT NULL DEFAULT '',
    extracted_app_code TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_id, platform, app_id, package_name)
);

CREATE INDEX IF NOT EXISTS idx_ch_snap_ent_plat ON channel_app_snapshots(entity_id, platform);
CREATE INDEX IF NOT EXISTS idx_ch_snap_pkg ON channel_app_snapshots(package_name);
CREATE INDEX IF NOT EXISTS idx_ch_snap_time ON channel_app_snapshots(operation_time DESC, synced_at DESC);

CREATE TABLE IF NOT EXISTS ad_spend_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL DEFAULT 'oppo',
    account_name TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL,
    api_id TEXT NOT NULL DEFAULT '',
    api_key_enc TEXT NOT NULL DEFAULT '',
    customer_count INTEGER NOT NULL DEFAULT 0,
    cash_balance_fen INTEGER NOT NULL DEFAULT 0,
    discount_balance_fen INTEGER NOT NULL DEFAULT 0,
    balance_synced_at TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    poll_interval_minutes INTEGER NOT NULL DEFAULT 30,
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '未同步',
    last_error TEXT NOT NULL DEFAULT '',
    last_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(channel, owner_id)
);

CREATE INDEX IF NOT EXISTS idx_spend_acc_ch ON ad_spend_accounts(channel);

CREATE TABLE IF NOT EXISTS ad_spend_sub_balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL DEFAULT 'vivo',
    account_id INTEGER NOT NULL REFERENCES ad_spend_accounts(id) ON DELETE CASCADE,
    sub_owner_id TEXT NOT NULL,
    sub_owner_name TEXT NOT NULL DEFAULT '',
    company_name TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    matched_app_name TEXT NOT NULL DEFAULT '',
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    entity_name TEXT NOT NULL DEFAULT '',
    cash_balance_fen INTEGER NOT NULL DEFAULT 0,
    discount_balance_fen INTEGER NOT NULL DEFAULT 0,
    total_balance_fen INTEGER NOT NULL DEFAULT 0,
    account_status INTEGER NOT NULL DEFAULT 2,
    synced_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(channel, account_id, sub_owner_id)
);

CREATE INDEX IF NOT EXISTS idx_spend_sub_bal_ch_acc ON ad_spend_sub_balances(channel, account_id);
CREATE INDEX IF NOT EXISTS idx_spend_sub_bal_total ON ad_spend_sub_balances(channel, total_balance_fen DESC);

CREATE TABLE IF NOT EXISTS ad_spend_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL DEFAULT 'oppo',
    account_id INTEGER NOT NULL REFERENCES ad_spend_accounts(id) ON DELETE CASCADE,
    account_name TEXT NOT NULL DEFAULT '',
    stat_date TEXT NOT NULL,
    is_realtime INTEGER NOT NULL DEFAULT 0,
    sub_owner_id TEXT NOT NULL DEFAULT '',
    sub_owner_name TEXT NOT NULL DEFAULT '',
    company_name TEXT NOT NULL DEFAULT '',
    raw_app_name TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    matched_app_name TEXT NOT NULL DEFAULT '',
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    entity_name TEXT NOT NULL DEFAULT '',
    app_code TEXT NOT NULL DEFAULT '',
    listing_status TEXT NOT NULL DEFAULT '',
    cost_fen INTEGER NOT NULL DEFAULT 0,
    expose INTEGER NOT NULL DEFAULT 0,
    click INTEGER NOT NULL DEFAULT 0,
    download INTEGER NOT NULL DEFAULT 0,
    convert_active INTEGER NOT NULL DEFAULT 0,
    convert_register INTEGER NOT NULL DEFAULT 0,
    convert_retention INTEGER NOT NULL DEFAULT 0,
    balance_fen INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(channel, account_id, stat_date, sub_owner_id, package_name)
);

CREATE INDEX IF NOT EXISTS idx_spend_date_ch ON ad_spend_daily(stat_date DESC, channel);
CREATE INDEX IF NOT EXISTS idx_spend_ch_date ON ad_spend_daily(channel, stat_date DESC);
CREATE INDEX IF NOT EXISTS idx_spend_ch_app ON ad_spend_daily(channel, matched_app_name);
CREATE INDEX IF NOT EXISTS idx_spend_pkg ON ad_spend_daily(package_name);
CREATE INDEX IF NOT EXISTS idx_spend_acc_date ON ad_spend_daily(account_id, stat_date DESC);

CREATE TABLE IF NOT EXISTS entity_channel_status_overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    manual_status TEXT NOT NULL DEFAULT '',
    manual_locked INTEGER NOT NULL DEFAULT 1,
    freeze_until TEXT NOT NULL DEFAULT '',
    manual_note TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_id, platform)
);

CREATE INDEX IF NOT EXISTS idx_ent_ch_ov_eid ON entity_channel_status_overrides(entity_id);
CREATE INDEX IF NOT EXISTS idx_ent_ch_ov_locked ON entity_channel_status_overrides(manual_locked, platform);

CREATE TABLE IF NOT EXISTS app_category_catalog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category_name TEXT NOT NULL,
    app_code TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    app_name_norm TEXT NOT NULL DEFAULT '',
    package_name TEXT NOT NULL DEFAULT '',
    company_short TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cat_pkg ON app_category_catalog(package_name);
CREATE INDEX IF NOT EXISTS idx_cat_name ON app_category_catalog(app_name_norm);

CREATE TABLE IF NOT EXISTS ad_spend_bids (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL DEFAULT 'oppo',
    account_id INTEGER NOT NULL REFERENCES ad_spend_accounts(id) ON DELETE CASCADE,
    sub_owner_id TEXT NOT NULL,
    package_name TEXT NOT NULL DEFAULT '',
    app_id TEXT NOT NULL DEFAULT '',
    target_bid_fen INTEGER NOT NULL DEFAULT 0,
    min_bid_fen INTEGER NOT NULL DEFAULT 0,
    max_bid_fen INTEGER NOT NULL DEFAULT 0,
    ocpc_type INTEGER NOT NULL DEFAULT 0,
    ocpc_type_name TEXT NOT NULL DEFAULT '',
    deep_ocpc_type_name TEXT NOT NULL DEFAULT '',
    deep_bid_fen INTEGER NOT NULL DEFAULT 0,
    active_group_count INTEGER NOT NULL DEFAULT 0,
    total_group_count INTEGER NOT NULL DEFAULT 0,
    bid_display TEXT NOT NULL DEFAULT '',
    sample_group_name TEXT NOT NULL DEFAULT '',
    groups_json TEXT NOT NULL DEFAULT '[]',
    scene_supported INTEGER NOT NULL DEFAULT -1,
    scene_msg TEXT NOT NULL DEFAULT '',
    scene_checked_at TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(channel, account_id, sub_owner_id)
);

CREATE INDEX IF NOT EXISTS idx_spend_bids_acc_sub ON ad_spend_bids(channel, account_id, sub_owner_id);
CREATE INDEX IF NOT EXISTS idx_spend_bids_pkg ON ad_spend_bids(channel, package_name);

CREATE TABLE IF NOT EXISTS email_classification_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 1,
    match_mode TEXT NOT NULL DEFAULT 'any',
    sender_pattern TEXT NOT NULL DEFAULT '',
    recipient_pattern TEXT NOT NULL DEFAULT '',
    subject_pattern TEXT NOT NULL DEFAULT '',
    body_pattern TEXT NOT NULL DEFAULT '',
    exclude_pattern TEXT NOT NULL DEFAULT '',
    target_channel TEXT NOT NULL DEFAULT '',
    target_category TEXT NOT NULL DEFAULT 'other',
    target_category_label TEXT NOT NULL DEFAULT '',
    target_judgment TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    hit_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_rules_prio ON email_classification_rules(enabled, priority, id);
"""


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """获取配置好 WAL 与外键约束的 SQLite 连接。"""
    target = db_path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _ensure_column_migrations(conn: sqlite3.Connection) -> None:
    """幂等补充升级后新增的数据库字段。"""
    migrations = {
        "oppo_sync_accounts": [
            ("client_id", "TEXT NOT NULL DEFAULT ''"),
            ("client_secret_enc", "TEXT NOT NULL DEFAULT ''"),
        ],
        "oppo_app_snapshots": [
            ("online_time", "TEXT NOT NULL DEFAULT ''"),
            ("privacy_report_url", "TEXT NOT NULL DEFAULT ''"),
            ("extracted_app_code", "TEXT NOT NULL DEFAULT ''"),
        ],
        "ad_spend_bids": [
            ("scene_supported", "INTEGER NOT NULL DEFAULT -1"),
            ("scene_msg", "TEXT NOT NULL DEFAULT ''"),
            ("scene_checked_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        "inbox_messages": [
            ("matched_rule_id", "INTEGER DEFAULT NULL"),
            ("matched_rule_name", "TEXT NOT NULL DEFAULT ''"),
            ("judgment_label", "TEXT NOT NULL DEFAULT ''"),
        ],
        "admin_users": [
            ("display_name", "TEXT NOT NULL DEFAULT ''"),
            ("role", "TEXT NOT NULL DEFAULT 'admin'"),
            ("permissions_json", "TEXT NOT NULL DEFAULT ''"),
            ("spend_channels_json", "TEXT NOT NULL DEFAULT ''"),
            ("enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("notes", "TEXT NOT NULL DEFAULT ''"),
            ("last_login_at", "TEXT NOT NULL DEFAULT ''"),
        ],
        "ad_spend_accounts": [
            ("cash_balance_fen", "INTEGER NOT NULL DEFAULT 0"),
            ("discount_balance_fen", "INTEGER NOT NULL DEFAULT 0"),
            ("balance_synced_at", "TEXT NOT NULL DEFAULT ''"),
        ],
    }
    for table, columns in migrations.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


def _ensure_rbac_bootstrap(conn: sqlite3.Connection) -> None:
    """确保多用户与 RBAC 字段平滑升级，且系统至少有一位启用的超级管理员。"""
    from backend.permissions import ALL_PERMISSION_CODES, ROLE_MAP, normalize_permissions

    all_perms_json = json.dumps(list(ALL_PERMISSION_CODES), ensure_ascii=False)
    has_super = conn.execute(
        "SELECT 1 FROM admin_users WHERE role = 'super_admin' AND enabled = 1 LIMIT 1"
    ).fetchone()
    if not has_super:
        default_row = conn.execute(
            "SELECT id, display_name FROM admin_users WHERE username = ? LIMIT 1",
            (APP_ADMIN_USER,),
        ).fetchone()
        target_row = default_row or conn.execute(
            "SELECT id, display_name FROM admin_users WHERE enabled = 1 ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if target_row:
            disp = (target_row["display_name"] or "").strip() or "超级管理员"
            conn.execute(
                """
                UPDATE admin_users
                SET role = 'super_admin',
                    display_name = ?,
                    permissions_json = ?,
                    enabled = 1
                WHERE id = ?
                """,
                (disp, all_perms_json, target_row["id"]),
            )

    rows = conn.execute(
        "SELECT id, username, display_name, role, permissions_json FROM admin_users"
    ).fetchall()
    for r in rows:
        role = (r["role"] or "").strip() or "admin"
        if role not in ROLE_MAP:
            role = "admin"
        raw_pj = (r["permissions_json"] or "").strip()
        if not raw_pj:
            perms = normalize_permissions(role, None)
            conn.execute(
                "UPDATE admin_users SET role = ?, permissions_json = ?, display_name = ? WHERE id = ?",
                (
                    role,
                    json.dumps(perms, ensure_ascii=False),
                    (r["display_name"] or "").strip() or r["username"],
                    r["id"],
                ),
            )


def init_db(db_path: Optional[Path] = None) -> None:
    """初始化表结构并确保默认超级管理员账号存在。"""
    from backend.permissions import ALL_PERMISSION_CODES

    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        _ensure_column_migrations(conn)
        count_row = conn.execute("SELECT COUNT(*) AS c FROM admin_users").fetchone()
        if count_row and count_row["c"] == 0:
            now = utcnow_iso()
            conn.execute(
                """
                INSERT INTO admin_users (
                    username, password_hash, display_name, role,
                    permissions_json, enabled, notes, last_login_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'super_admin', ?, 1, '系统默认超级管理员', '', ?, ?)
                """,
                (
                    APP_ADMIN_USER,
                    hash_password(APP_ADMIN_PASSWORD),
                    "超级管理员",
                    json.dumps(list(ALL_PERMISSION_CODES), ensure_ascii=False),
                    now,
                    now,
                ),
            )
        _ensure_rbac_bootstrap(conn)
        ensure_vivo_mobile_reports_table(conn)
        conn.commit()
    finally:
        conn.close()


def write_audit_log(
    conn: sqlite3.Connection,
    actor: str,
    target_type: str,
    target_id: Optional[int],
    target_label: str,
    action: str,
    before_data: Any,
    after_data: Any,
    summary: str = "",
) -> None:
    """写入系统审计日志。"""
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO audit_logs (
            actor, target_type, target_id, target_label, action,
            before_json, after_json, summary, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            actor,
            target_type,
            target_id,
            target_label,
            action,
            json.dumps(before_data if before_data is not None else {}, ensure_ascii=False),
            json.dumps(after_data if after_data is not None else {}, ensure_ascii=False),
            summary,
            now,
        ),
    )


def ensure_vivo_mobile_reports_table(conn: sqlite3.Connection) -> None:
    """幂等确保 vivo 免登录移动端审核报告持久化缓存表存在。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS vivo_mobile_audit_reports (
            token TEXT PRIMARY KEY,
            mobile_url TEXT NOT NULL,
            package_name TEXT NOT NULL DEFAULT '',
            app_name TEXT NOT NULL DEFAULT '',
            version_name TEXT NOT NULL DEFAULT '',
            developer_name TEXT NOT NULL DEFAULT '',
            email_received_at TEXT NOT NULL DEFAULT '',
            expire_at TEXT NOT NULL DEFAULT '',
            fetch_status TEXT NOT NULL DEFAULT 'pending',
            reject_summary TEXT NOT NULL DEFAULT '',
            reject_details_json TEXT NOT NULL DEFAULT '[]',
            evidence_urls_json TEXT NOT NULL DEFAULT '[]',
            raw_json TEXT NOT NULL DEFAULT '{}',
            fetched_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_vivo_mrep_pkg ON vivo_mobile_audit_reports(package_name, email_received_at DESC);
        CREATE INDEX IF NOT EXISTS idx_vivo_mrep_app ON vivo_mobile_audit_reports(app_name, email_received_at DESC);
        CREATE INDEX IF NOT EXISTS idx_vivo_mrep_status ON vivo_mobile_audit_reports(fetch_status);
        """
    )


def ensure_entity_channel_overrides_table(conn: sqlite3.Connection) -> None:
    """幂等确保主体渠道自定义状态与锁定保护表存在。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS entity_channel_status_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            platform TEXT NOT NULL,
            manual_status TEXT NOT NULL DEFAULT '',
            manual_locked INTEGER NOT NULL DEFAULT 1,
            freeze_until TEXT NOT NULL DEFAULT '',
            manual_note TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(entity_id, platform)
        );
        CREATE INDEX IF NOT EXISTS idx_ent_ch_ov_eid ON entity_channel_status_overrides(entity_id);
        CREATE INDEX IF NOT EXISTS idx_ent_ch_ov_locked ON entity_channel_status_overrides(manual_locked, platform);
        """
    )


def load_entity_channel_overrides(conn: sqlite3.Connection) -> Dict[tuple[int, str], Dict[str, Any]]:
    """加载全量主体×渠道人工状态覆盖映射，按 (entity_id, platform) 索引。"""
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_channel_status_overrides'"
    ).fetchone()
    if not has_tbl:
        return {}
    res: Dict[tuple[int, str], Dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM entity_channel_status_overrides").fetchall():
        d = dict(row)
        plat = (d.get("platform") or "").strip().lower()
        if d.get("entity_id") is not None and plat:
            res[(int(d["entity_id"]), plat)] = d
    return res


def is_entity_channel_locked(conn: sqlite3.Connection, entity_id: Optional[int], platform: str) -> bool:
    """检查指定主体指定渠道是否已开启人工锁定状态保护。"""
    if not entity_id or not (platform or "").strip():
        return False
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_channel_status_overrides'"
    ).fetchone()
    if not has_tbl:
        return False
    row = conn.execute(
        """
        SELECT manual_locked, manual_status
        FROM entity_channel_status_overrides
        WHERE entity_id = ? AND platform = ?
        """,
        (int(entity_id), (platform or "").strip().lower()),
    ).fetchone()
    return bool(row and int(row["manual_locked"] or 0) == 1 and (row["manual_status"] or "").strip())


def recompute_entity_status(conn: sqlite3.Connection, entity_id: Optional[int]) -> str:
    """根据名下开发者账号与人工渠道覆盖状态自动重算主体综合状态（尊重主体手动覆盖）。"""
    if not entity_id:
        return ""
    entity = conn.execute(
        "SELECT id, entity_status, manual_status_override FROM entities WHERE id = ?",
        (entity_id,),
    ).fetchone()
    if not entity:
        return ""
    override = (entity["manual_status_override"] or "").strip()
    if override:
        if entity["entity_status"] != override:
            conn.execute(
                "UPDATE entities SET entity_status = ?, updated_at = ? WHERE id = ?",
                (override, utcnow_iso(), entity_id),
            )
        return override

    plat_status_map: Dict[str, str] = {}
    accounts = conn.execute(
        "SELECT platform, account_status FROM developer_accounts WHERE entity_id = ?",
        (entity_id,),
    ).fetchall()
    for row in accounts:
        plat = (row["platform"] or "").strip().lower()
        if plat and (row["account_status"] or "").strip():
            plat_status_map[plat] = row["account_status"].strip()

    has_ov = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entity_channel_status_overrides'"
    ).fetchone()
    if has_ov:
        ov_rows = conn.execute(
            "SELECT platform, manual_status FROM entity_channel_status_overrides WHERE entity_id = ? AND manual_status != ''",
            (entity_id,),
        ).fetchall()
        for r in ov_rows:
            plat = (r["platform"] or "").strip().lower()
            st = (r["manual_status"] or "").strip()
            if plat and st:
                plat_status_map[plat] = st

    if not plat_status_map:
        computed = "待完善"
    else:
        statuses = list(plat_status_map.values())
        if any(any(k in s for k in ("冻结", "封禁", "拉黑")) for s in statuses):
            computed = "冻结预警"
        elif any(
            s in ("异常", "已停用", "账号风控受限", "无法登录", "已注销")
            or any(k in s for k in ("无法登录", "异常", "停用"))
            for s in statuses
        ):
            computed = "部分异常"
        elif all(s == "正常" for s in statuses):
            computed = "正常"
        else:
            computed = "待完善"

    if entity["entity_status"] != computed:
        conn.execute(
            "UPDATE entities SET entity_status = ?, updated_at = ? WHERE id = ?",
            (computed, utcnow_iso(), entity_id),
        )
    return computed


def get_or_create_setting(conn: sqlite3.Connection, key: str, default_factory) -> str:
    """获取或初始化系统键值配置。"""
    row = conn.execute("SELECT value FROM kv_settings WHERE key = ?", (key,)).fetchone()
    if row and row["value"]:
        return row["value"]
    val = default_factory()
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, val, now),
    )
    conn.commit()
    return val


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    """更新系统键值配置。"""
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now),
    )
    conn.commit()
