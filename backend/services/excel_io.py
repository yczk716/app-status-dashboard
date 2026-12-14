# -*- coding: utf-8 -*-
"""Excel 多表解析、增量预览/合并入库、与标准多 Sheet 导出引擎。"""

import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from backend.config import MAIN_PLATFORMS
from backend.db import recompute_entity_status, write_audit_log
from backend.security import decrypt_text, encrypt_text, mask_email, mask_phone, mask_text_secrets, utcnow_iso
from backend.services.status_normalizer import (
    extract_company_parts,
    extract_company_short_name,
    extract_freeze_until,
    normalize_account_status,
    normalize_channel,
    normalize_listing_status_group,
    parse_excel_date,
)

# 已知简称常见同音或旧写法映射（不改变主库标准全称）
def _load_extra_short_aliases() -> Dict[str, str]:
    """从可选环境变量 JSON 文件加载企业简称同义映射，内置仅保留示例项。"""
    defaults = {
        "示例甲": "示例甲科技有限公司",
        "示例乙": "示例乙信息技术有限公司",
    }
    alias_file = __import__("os").environ.get("APP_ENTITY_ALIASES_FILE", "").strip()
    if alias_file and Path(alias_file).is_file():
        try:
            loaded = json.loads(Path(alias_file).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update({str(k): str(v) for k, v in loaded.items()})
        except Exception:
            pass
    return defaults


EXTRA_SHORT_ALIASES = _load_extra_short_aliases()

INVALID_COMPANY_TOKENS = {"", "无", "待定", "暂定", "未知", "-", "/"}


def _clean_company_candidate(raw_company: str) -> Tuple[str, str]:
    """清洗多行软著标注与外围括号，返回 `(primary, secondary)`。"""
    s = (raw_company or "").strip()
    if not s:
        return "", ""
    # 处理如 "主体A软著\n主体B账号" -> 优先取 "账号" 所在行作为上架账号主体，另一部分作为副主体
    if "\n" in s:
        lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
        acc_line = next((ln for ln in lines if "账号" in ln), "")
        other_line = next((ln for ln in lines if ln != acc_line), "")
        if acc_line:
            p = re.sub(r"(账号|主体|软著)$", "", acc_line).strip()
            sec = re.sub(r"(账号|主体|软著)$", "", other_line).strip()
            return p, sec
        s = lines[0]
    # 处理如 "（认领到零境）" / "（满屿）"
    m_wrap = re.fullmatch(r"[（(](?:认领到)?([^）)]+)[）)]", s)
    if m_wrap:
        return m_wrap.group(1).strip(), ""
    # 处理如 "认领到零境"
    m_claim = re.fullmatch(r"认领到(.+)", s)
    if m_claim:
        return m_claim.group(1).strip(), ""
    # 处理如 "燕帏/思尺/满屿"
    if "/" in s and "有限公司" not in s:
        parts = [p.strip() for p in s.split("/") if p.strip()]
        if parts:
            return parts[0], "/".join(parts[1:])
    return extract_company_parts(s)


@dataclass
class ParsedEntity:
    full_name: str
    short_name: str
    aliases: List[str] = field(default_factory=list)


@dataclass
class ParsedAccount:
    entity_full_name: str
    platform: str
    phone: str = ""
    email: str = ""
    password_plain: str = ""
    account_status: str = "待核实"
    raw_status: str = ""
    portal_url: str = ""
    complaint_reason: str = ""
    freeze_until: str = ""
    extra_accounts: Dict[str, Any] = field(default_factory=dict)
    notes: str = ""


@dataclass
class ParsedAppListing:
    sheet_name: str
    sheet_type: str
    app_code: str = ""
    app_name: str = ""
    app_id: str = ""
    raw_company: str = ""
    entity_full_name: str = ""
    secondary_entity_name: str = ""
    ui_version: str = ""
    csj_account: str = ""
    promo_channel: str = ""
    package_name: str = ""
    market: str = ""
    channel: str = ""
    online_version_name: str = ""
    online_version_code: str = ""
    promo_status: str = ""
    listing_status: str = ""
    status_group: str = "未提交/待定"
    update_version_name: str = ""
    update_version_code: str = ""
    submit_time: str = ""
    beian_name: str = ""
    wx_bind_status: str = ""
    download_url: str = ""
    reject_reason: str = ""
    rectify_reason: str = ""
    short_desc: str = ""
    app_intro: str = ""
    freeze_until: str = ""
    extra_data: Dict[str, str] = field(default_factory=dict)
    source_row_key: str = ""


@dataclass
class ParsedRectification:
    source_sheet: str
    app_code: str = ""
    app_name: str = ""
    raw_company: str = ""
    entity_full_name: str = ""
    package_name: str = ""
    channel: str = ""
    version_name: str = ""
    version_code: str = ""
    rectify_status: str = ""
    reason: str = ""
    event_time: str = ""
    freeze_until: str = ""
    notes: str = ""
    dedup_key: str = ""


@dataclass
class ParsedWorkbook:
    entities: Dict[str, ParsedEntity] = field(default_factory=dict)
    accounts: List[ParsedAccount] = field(default_factory=list)
    app_listings: List[ParsedAppListing] = field(default_factory=list)
    rectifications: List[ParsedRectification] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _cell_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _expand_sheet_matrix(ws) -> List[List[str]]:
    """读取工作表所有行并展开合并单元格。"""
    merge_map: Dict[Tuple[int, int], Any] = {}
    for rng in ws.merged_cells.ranges:
        top_val = ws.cell(rng.min_row, rng.min_col).value
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                merge_map[(r, c)] = top_val

    matrix: List[List[str]] = []
    for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
        row_vals: List[str] = []
        max_c = len(row)
        # 检查是否有右侧合并超出 row 长度
        for c_idx in range(1, max_c + 1):
            val = row[c_idx - 1]
            if val is None and (r_idx, c_idx) in merge_map:
                val = merge_map[(r_idx, c_idx)]
            row_vals.append(_cell_str(val))
        matrix.append(row_vals)
    return matrix


def _resolve_entity_name(
    raw_company: str, entities: Dict[str, ParsedEntity]
) -> Tuple[str, str]:
    """根据原始公司文本匹配或登记主体，返回 `(full_name, secondary_name)`。"""
    primary, secondary = _clean_company_candidate(raw_company)
    if not primary or primary in INVALID_COMPANY_TOKENS or re.fullmatch(r"\d+(?:\.\d+)?", primary):
        return "", secondary

    # 1) 精确匹配全名
    if primary in entities:
        return primary, secondary
    # 2) 已知别名表
    if primary in EXTRA_SHORT_ALIASES:
        full = EXTRA_SHORT_ALIASES[primary]
        if full not in entities:
            entities[full] = ParsedEntity(full_name=full, short_name=extract_company_short_name(full))
        return full, secondary
    # 3) 匹配已有主体简称 / 别名 / 包含关系
    for full, ent in entities.items():
        if primary == ent.short_name or primary in ent.aliases:
            return full, secondary
    for full, ent in entities.items():
        if len(primary) >= 2 and (primary in full or full in primary):
            if primary not in ent.aliases and primary != ent.short_name:
                ent.aliases.append(primary)
            return full, secondary

    # 4) 历史或新增未收录主体，自动补建主体档案以免丢失统计
    short = extract_company_short_name(primary)
    entities[primary] = ParsedEntity(full_name=primary, short_name=short, aliases=[primary])
    return primary, secondary


def _parse_developer_accounts_sheet(matrix: List[List[str]], parsed: ParsedWorkbook) -> None:
    if not matrix:
        return
    headers = [str(h).strip() if h is not None else "" for h in matrix[0]]
    hdr_idx: Dict[str, int] = {}
    for i, h in enumerate(headers):
        if h and h not in hdr_idx:
            hdr_idx[h] = i

    company_ci = hdr_idx.get("公司", hdr_idx.get("主体", 0))
    platform_ci = hdr_idx.get("平台", 1)
    phone_ci = hdr_idx.get("手机号", 2)
    email_ci = hdr_idx.get("邮箱", 3)
    pwd_ci = hdr_idx.get("密码", 4)
    status_ci = hdr_idx.get("状态")
    portal_ci = hdr_idx.get("网站")
    complaint_ci = hdr_idx.get("被投诉原因")
    has_status_col = status_ci is not None
    has_complaint_col = complaint_ci is not None

    # 仅当表头多于基础 5 列时才检查兼容旧版的第三方账号/副账号列
    has_extended_cols = len(headers) > 5
    extra_col_indices: List[int] = []
    if has_extended_cols:
        extra_col_indices = [i for i in range(7, min(15, len(headers)))]
        if len(headers) >= 21:
            extra_col_indices.append(20)

    current_company = ""
    seen_pairs = set()

    for r_idx in range(1, len(matrix)):
        row = matrix[r_idx]

        def col(i: Optional[int]) -> str:
            if i is None or i < 0 or i >= len(row):
                return ""
            return row[i]

        comp = col(company_ci)
        if comp:
            current_company = comp
        platform_raw = col(platform_ci)
        if not current_company or not platform_raw:
            continue

        std_platform, platform_note = normalize_channel(platform_raw)
        if not std_platform:
            continue

        if current_company not in parsed.entities:
            parsed.entities[current_company] = ParsedEntity(
                full_name=current_company,
                short_name=extract_company_short_name(current_company),
            )

        # 去重防同一主体+同平台重复行冲突
        pair_key = (current_company, std_platform)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)

        phone = col(phone_ci)
        email = col(email_ci)
        password_plain = col(pwd_ci)
        raw_status = col(status_ci)
        portal_url = col(portal_ci)
        complaint_reason = col(complaint_ci)

        extra_accounts: Dict[str, Any] = {}
        if has_extended_cols:
            for ci in extra_col_indices:
                val = col(ci)
                if val:
                    hdr_name = headers[ci].split("\n")[0].strip() if ci < len(headers) and headers[ci] else f"col_{ci+1}"
                    extra_accounts[hdr_name] = val

            # 兼容旧版副账号 P(15), Q(16), R(17), S(18)
            sub_plat, sub_phone, sub_email, sub_pwd = col(15), col(16), col(17), col(18)
            if any((sub_plat, sub_phone, sub_email, sub_pwd)) and sub_phone != phone:
                extra_accounts["备用/副平台账号"] = {
                    "platform": sub_plat,
                    "phone": sub_phone,
                    "email": sub_email,
                    "password": sub_pwd,
                }

        # 新版精简 5 列账号表不含状态/投诉列，登记在册的账号默认归为「正常」
        if not has_status_col and not has_complaint_col:
            acc_status = "正常"
        else:
            acc_status = normalize_account_status(raw_status, complaint_reason)
        freeze_until = extract_freeze_until(complaint_reason)

        parsed.accounts.append(
            ParsedAccount(
                entity_full_name=current_company,
                platform=std_platform,
                phone=phone,
                email=email,
                password_plain=password_plain,
                account_status=acc_status,
                raw_status=raw_status,
                portal_url=portal_url,
                complaint_reason=complaint_reason,
                freeze_until=freeze_until,
                extra_accounts=extra_accounts,
                notes=platform_note,
            )
        )


def _parse_rectification_sheet(
    sheet_name: str, matrix: List[List[str]], parsed: ParsedWorkbook
) -> None:
    if len(matrix) < 2:
        return
    headers = [h.strip() for h in matrix[0]]
    col_idx = {h: i for i, h in enumerate(headers) if h}
    occ_counter: Counter = Counter()

    for r_idx in range(1, len(matrix)):
        row = matrix[r_idx]
        def get_by(names: Tuple[str, ...]) -> str:
            for nm in names:
                idx = col_idx.get(nm)
                if idx is not None and idx < len(row) and row[idx]:
                    return row[idx]
            return ""

        app_name = get_by(("App名称",))
        pkg = get_by(("包名",))
        reason = get_by(("整改原因", "下架原因"))
        if not app_name and not pkg and not reason:
            continue

        app_code = get_by(("AppCode", "Appcode"))
        raw_comp = get_by(("公司", "主体"))
        entity_full, _ = _resolve_entity_name(raw_comp, parsed.entities) if raw_comp else ("", "")
        raw_ch = get_by(("渠道",))
        ch, _ = normalize_channel(raw_ch) if raw_ch else ("xiaomi" if sheet_name == "小米下架记录" else "", "")
        ver_name = get_by(("在架版本名",))
        ver_code = get_by(("在架版本号",))
        rect_status = get_by(("整改状态",))
        if not rect_status:
            rect_status = "被下架冻结" if ("冻结" in reason or "L3" in reason or "L4" in reason) else "被下架"
        event_time = parse_excel_date(get_by(("整改/下架时间",)))
        freeze_until = parse_excel_date(get_by(("冻结结束时间",)))
        if not freeze_until:
            freeze_until = extract_freeze_until(reason, event_time)
        notes = get_by(("备注",))

        base_sig = f"{sheet_name}|{pkg or app_name}|{ch}|{event_time}|{reason[:60]}"
        occ_counter[base_sig] += 1
        dedup_hash = hashlib.sha1(f"{base_sig}#{occ_counter[base_sig]}".encode("utf-8")).hexdigest()[:24]

        parsed.rectifications.append(
            ParsedRectification(
                source_sheet=sheet_name,
                app_code=app_code,
                app_name=app_name,
                raw_company=raw_comp,
                entity_full_name=entity_full,
                package_name=pkg,
                channel=ch,
                version_name=ver_name,
                version_code=ver_code,
                rectify_status=rect_status,
                reason=reason,
                event_time=event_time,
                freeze_until=freeze_until,
                notes=notes,
                dedup_key=dedup_hash,
            )
        )


def _map_app_headers(headers: List[str]) -> Dict[int, str]:
    """智能识别 151 个品类/信息流工作表的列含义（含异常表头兜底）。"""
    exact_map = {
        "AppCode": "app_code",
        "Appcode": "app_code",
        "APPcode": "app_code",
        "App名称": "app_name",
        "Appid": "app_id",
        "公司": "raw_company",
        "主体": "raw_company",
        "UI版本": "ui_version",
        "穿山甲账号": "csj_account",
        "穿山甲": "csj_account",
        "推广渠道": "promo_channel",
        "包名": "package_name",
        "应用市场": "market",
        "渠道": "channel",
        "在架版本名": "online_version_name",
        "在架版本号": "online_version_code",
        "推广状态": "promo_status",
        "投放状态": "promo_status",
        "上架状态": "listing_status",
        "更新版本名": "update_version_name",
        "更新版本号": "update_version_code",
        "提交时间": "submit_time",
        "备案名称": "beian_name",
        "微信绑定状态": "wx_bind_status",
        "下载链接": "download_url",
        "驳回原因": "reject_reason",
        "驳回报告": "reject_reason",
        "整改原因": "rectify_reason",
        "一句话介绍": "short_desc",
        "副标题及一句话介绍": "short_desc",
        "应用简介": "app_intro",
        "参考icon": "ref_icon",
        "备注": "notes",
    }

    mapping: Dict[int, str] = {}
    for idx, h in enumerate(headers):
        hs = h.strip()
        if not hs:
            continue
        if hs in exact_map:
            mapping[idx] = exact_map[hs]
        elif hs.startswith("一句话介绍"):
            mapping[idx] = "short_desc"
        elif hs.startswith("副标题"):
            mapping[idx] = "short_desc"
        elif "穿山甲" in hs:
            mapping[idx] = "csj_account"
        elif "驳回" in hs and "reject_reason" not in mapping.values():
            mapping[idx] = "reject_reason"

    # 异常表头位置兜底（如 定位 A="2"、公交查询 A="录音"、灵动岛 F="99"、WIFI商店 R="9"）
    assigned_fields = set(mapping.values())
    for idx, h in enumerate(headers):
        if idx in mapping or not h.strip():
            continue
        if idx == 0 and idx + 1 in mapping and mapping[idx + 1] == "app_name" and "app_code" not in assigned_fields:
            mapping[idx] = "app_code"
            assigned_fields.add("app_code")
        elif idx + 1 in mapping and mapping[idx + 1] == "channel" and "package_name" not in assigned_fields:
            mapping[idx] = "package_name"
            assigned_fields.add("package_name")
        elif idx + 1 in mapping and mapping[idx + 1] == "app_intro" and "short_desc" not in assigned_fields:
            mapping[idx] = "short_desc"
            assigned_fields.add("short_desc")
        else:
            mapping[idx] = f"extra:{h.strip()}"
    return mapping


def _parse_app_sheet(
    sheet_name: str, matrix: List[List[str]], parsed: ParsedWorkbook
) -> None:
    if len(matrix) < 2:
        return
    headers = matrix[0]
    col_map = _map_app_headers(headers)
    if "app_name" not in col_map.values() and "channel" not in col_map.values():
        return

    sheet_type = "信息流" if "信息流" in sheet_name else "商店"
    occ_counter: Counter = Counter()

    # 同组内向上继承（针对未合并但仅在组首行填写公司/App名/包名的延续行）
    group_ctx: Dict[str, str] = {}
    inherit_keys = ("app_code", "app_name", "raw_company", "package_name", "ui_version", "csj_account", "promo_channel", "app_id", "market")

    for r_idx in range(1, len(matrix)):
        row = matrix[r_idx]
        rec: Dict[str, str] = {}
        extra: Dict[str, str] = {}
        for c_idx, field_name in col_map.items():
            val = row[c_idx] if c_idx < len(row) else ""
            if not val:
                continue
            if field_name.startswith("extra:"):
                extra[field_name[6:]] = val
            else:
                rec[field_name] = val

        if not rec and not extra:
            group_ctx = {}
            continue

        # 判断是否开启了新的 App 组
        if rec.get("app_name") or rec.get("package_name"):
            # 若包名或 app_code 改变则更新组上下文
            for k in inherit_keys:
                if k in rec:
                    group_ctx[k] = rec[k]
                elif k in group_ctx and not rec.get("app_name"):
                    rec[k] = group_ctx[k]
            # 对只有 app_name 但缺 company/package 的情况（同组多马甲名），若公司缺失也继承同组公司
            if not rec.get("raw_company") and group_ctx.get("raw_company"):
                rec["raw_company"] = group_ctx["raw_company"]
            if not rec.get("package_name") and group_ctx.get("package_name"):
                rec["package_name"] = group_ctx["package_name"]
            if not rec.get("app_code") and group_ctx.get("app_code"):
                rec["app_code"] = group_ctx["app_code"]
        elif rec.get("channel") or rec.get("listing_status"):
            for k in inherit_keys:
                if k not in rec and group_ctx.get(k):
                    rec[k] = group_ctx[k]

        app_name = rec.get("app_name", "")
        pkg = rec.get("package_name", "")
        raw_ch = rec.get("channel", "")
        listing_status = rec.get("listing_status", "")

        # 过滤完全没有有效主体信息且无渠道无状态的残余备注行
        if not (app_name or pkg) or not (raw_ch or listing_status):
            continue

        ch, ch_note = normalize_channel(raw_ch)
        if ch_note:
            extra["渠道备注"] = ch_note
        raw_comp = rec.get("raw_company", "")
        entity_full, secondary_ent = _resolve_entity_name(raw_comp, parsed.entities) if raw_comp else ("", "")

        submit_time = parse_excel_date(rec.get("submit_time", ""))
        combined_reason = (rec.get("rectify_reason", "") + "\n" + rec.get("reject_reason", "")).strip()
        freeze_until = extract_freeze_until(combined_reason, submit_time)

        sig = f"{sheet_name}|{pkg or app_name}|{app_name}|{ch}|{rec.get('market', '')}"
        occ_counter[sig] += 1
        occ = occ_counter[sig]
        row_key = sig if occ == 1 else f"{sig}#{occ}"

        parsed.app_listings.append(
            ParsedAppListing(
                sheet_name=sheet_name,
                sheet_type=sheet_type,
                app_code=rec.get("app_code", ""),
                app_name=app_name,
                app_id=rec.get("app_id", ""),
                raw_company=raw_comp,
                entity_full_name=entity_full,
                secondary_entity_name=secondary_ent,
                ui_version=rec.get("ui_version", ""),
                csj_account=rec.get("csj_account", ""),
                promo_channel=rec.get("promo_channel", ""),
                package_name=pkg,
                market=rec.get("market", ""),
                channel=ch,
                online_version_name=rec.get("online_version_name", ""),
                online_version_code=rec.get("online_version_code", ""),
                promo_status=rec.get("promo_status", ""),
                listing_status=listing_status,
                status_group=normalize_listing_status_group(listing_status),
                update_version_name=rec.get("update_version_name", ""),
                update_version_code=rec.get("update_version_code", ""),
                submit_time=submit_time,
                beian_name=rec.get("beian_name", ""),
                wx_bind_status=rec.get("wx_bind_status", ""),
                download_url=rec.get("download_url", ""),
                reject_reason=rec.get("reject_reason", ""),
                rectify_reason=rec.get("rectify_reason", ""),
                short_desc=rec.get("short_desc", ""),
                app_intro=rec.get("app_intro", ""),
                freeze_until=freeze_until,
                extra_data=extra,
                source_row_key=row_key,
            )
        )


def parse_workbook(file_path: Path) -> ParsedWorkbook:
    """全量解析包含《开发者账号》及各品类/信息流工作表的 Excel 文件。"""
    parsed = ParsedWorkbook()
    wb = openpyxl.load_workbook(file_path, data_only=True)
    try:
        # 优先解析 开发者账号 以建立权威主体与账号库
        if "开发者账号" in wb.sheetnames:
            _parse_developer_accounts_sheet(_expand_sheet_matrix(wb["开发者账号"]), parsed)

        for sname in wb.sheetnames:
            if sname == "开发者账号":
                continue
            ws = wb[sname]
            matrix = _expand_sheet_matrix(ws)
            if sname in ("App整改下架记录", "小米下架记录"):
                _parse_rectification_sheet(sname, matrix, parsed)
            else:
                _parse_app_sheet(sname, matrix, parsed)
    finally:
        wb.close()

    # 用整改记录中的最新冻结截止时间补全对应 app_listings
    freeze_lookup: Dict[Tuple[str, str], str] = {}
    for rec in parsed.rectifications:
        if rec.package_name and rec.channel and rec.freeze_until:
            key = (rec.package_name, rec.channel)
            if key not in freeze_lookup or rec.freeze_until > freeze_lookup[key]:
                freeze_lookup[key] = rec.freeze_until

    for app in parsed.app_listings:
        if not app.freeze_until and app.package_name and app.channel:
            f_dt = freeze_lookup.get((app.package_name, app.channel))
            if f_dt:
                app.freeze_until = f_dt

    return parsed


def preview_import(conn, parsed: ParsedWorkbook) -> Dict[str, Any]:
    """对比 ParsedWorkbook 与数据库现状，返回预览差异报告（不写库）。"""
    existing_entities = {r["full_name"]: dict(r) for r in conn.execute("SELECT * FROM entities")}
    existing_accounts = {
        (r["full_name"], r["platform"]): dict(r)
        for r in conn.execute(
            "SELECT e.full_name, d.* FROM developer_accounts d JOIN entities e ON d.entity_id = e.id"
        )
    }
    existing_apps = {
        r["source_row_key"]: dict(r)
        for r in conn.execute("SELECT source_row_key, listing_status, promo_status, online_version_name, freeze_until FROM app_listings")
    }
    existing_rects = {
        r["dedup_key"]: dict(r)
        for r in conn.execute("SELECT dedup_key, rectify_status, freeze_until FROM rectification_records")
    }

    summary = {
        "entities": {"new": 0, "updated": 0, "unchanged": 0, "removed": 0, "total": len(parsed.entities)},
        "accounts": {"new": 0, "updated": 0, "unchanged": 0, "removed": 0, "total": len(parsed.accounts)},
        "apps": {"new": 0, "updated": 0, "unchanged": 0, "removed": 0, "total": len(parsed.app_listings)},
        "rectifications": {"new": 0, "updated": 0, "unchanged": 0, "removed": 0, "total": len(parsed.rectifications)},
    }
    samples: List[Dict[str, str]] = []

    for full_name in parsed.entities:
        if full_name not in existing_entities:
            summary["entities"]["new"] += 1
            if len(samples) < 30:
                samples.append({"type": "主体", "action": "新增", "label": full_name, "detail": parsed.entities[full_name].short_name})
        else:
            summary["entities"]["unchanged"] += 1

    new_acc_keys = set()
    for acc in parsed.accounts:
        key = (acc.entity_full_name, acc.platform)
        new_acc_keys.add(key)
        old = existing_accounts.get(key)
        if not old:
            summary["accounts"]["new"] += 1
            if len(samples) < 30:
                samples.append({"type": "开发者账号", "action": "新增", "label": f"{acc.entity_full_name} / {acc.platform}", "detail": acc.account_status})
        elif old["account_status"] != acc.account_status or old["raw_status"] != acc.raw_status or old["complaint_reason"] != acc.complaint_reason:
            summary["accounts"]["updated"] += 1
            if len(samples) < 30:
                samples.append({
                    "type": "开发者账号",
                    "action": "更新",
                    "label": f"{acc.entity_full_name} / {acc.platform}",
                    "detail": f"{old['account_status']} -> {acc.account_status}",
                })
        else:
            summary["accounts"]["unchanged"] += 1

    new_app_keys = set()
    for app in parsed.app_listings:
        new_app_keys.add(app.source_row_key)
        old = existing_apps.get(app.source_row_key)
        if not old:
            summary["apps"]["new"] += 1
            if len(samples) < 30:
                samples.append({
                    "type": "App记录",
                    "action": "新增",
                    "label": f"[{app.sheet_name}] {app.app_name} ({app.channel})",
                    "detail": app.listing_status or "未填写状态",
                })
        elif (
            old["listing_status"] != app.listing_status
            or old["promo_status"] != app.promo_status
            or old["online_version_name"] != app.online_version_name
            or (app.freeze_until and old["freeze_until"] != app.freeze_until)
        ):
            summary["apps"]["updated"] += 1
            if len(samples) < 30:
                samples.append({
                    "type": "App记录",
                    "action": "更新",
                    "label": f"[{app.sheet_name}] {app.app_name} ({app.channel})",
                    "detail": f"{old['listing_status'] or '(空)'} -> {app.listing_status or '(空)'}",
                })
        else:
            summary["apps"]["unchanged"] += 1

    new_rect_keys = set()
    for rec in parsed.rectifications:
        new_rect_keys.add(rec.dedup_key)
        old = existing_rects.get(rec.dedup_key)
        if not old:
            summary["rectifications"]["new"] += 1
        elif old["rectify_status"] != rec.rectify_status or old["freeze_until"] != rec.freeze_until:
            summary["rectifications"]["updated"] += 1
        else:
            summary["rectifications"]["unchanged"] += 1

    # 统计当前库中存在但新表格已删除的冗余数据
    removed_samples = 0
    for full_name in existing_entities:
        if full_name not in parsed.entities:
            summary["entities"]["removed"] += 1
            if removed_samples < 10 and len(samples) < 40:
                samples.append({"type": "主体", "action": "移除", "label": full_name, "detail": "新表已不包含此主体"})
                removed_samples += 1

    for key in existing_accounts:
        if key not in new_acc_keys:
            summary["accounts"]["removed"] += 1
            if removed_samples < 10 and len(samples) < 40:
                samples.append({"type": "开发者账号", "action": "移除", "label": f"{key[0]} / {key[1]}", "detail": "新表已删除"})
                removed_samples += 1

    for rkey in existing_apps:
        if rkey not in new_app_keys:
            summary["apps"]["removed"] += 1
            if removed_samples < 10 and len(samples) < 40:
                samples.append({"type": "App记录", "action": "移除", "label": rkey, "detail": "新表已删除此记录/工作表"})
                removed_samples += 1

    for dkey in existing_rects:
        if dkey not in new_rect_keys:
            summary["rectifications"]["removed"] += 1

    return {"summary": summary, "samples": samples}


def apply_import(conn, parsed: ParsedWorkbook, actor: str = "excel_import", replace_all: bool = False) -> Dict[str, Any]:
    """将解析后的数据写入 SQLite；当 replace_all=True 时同步清除新表外的所有多余旧记录。"""
    now = utcnow_iso()
    stats = {
        "entities_created": 0,
        "entities_updated": 0,
        "entities_deleted": 0,
        "accounts_upserted": 0,
        "accounts_deleted": 0,
        "apps_inserted": 0,
        "apps_updated": 0,
        "apps_deleted": 0,
        "rectifications_upserted": 0,
        "rectifications_deleted": 0,
    }

    entity_id_map: Dict[str, int] = {
        r["full_name"]: r["id"] for r in conn.execute("SELECT id, full_name FROM entities")
    }

    # 1. Upsert entities
    for full_name, ent in parsed.entities.items():
        if full_name in entity_id_map:
            eid = entity_id_map[full_name]
            row = conn.execute("SELECT aliases_json, short_name FROM entities WHERE id = ?", (eid,)).fetchone()
            existing_aliases = set(json.loads(row["aliases_json"] or "[]"))
            merged_aliases = sorted(existing_aliases | set(ent.aliases))
            short = row["short_name"] or ent.short_name
            conn.execute(
                "UPDATE entities SET short_name = ?, aliases_json = ?, updated_at = ? WHERE id = ?",
                (short, json.dumps(merged_aliases, ensure_ascii=False), now, eid),
            )
            stats["entities_updated"] += 1
        else:
            cur = conn.execute(
                """
                INSERT INTO entities (full_name, short_name, aliases_json, entity_status, created_at, updated_at)
                VALUES (?, ?, ?, '待完善', ?, ?)
                """,
                (full_name, ent.short_name, json.dumps(ent.aliases, ensure_ascii=False), now, now),
            )
            entity_id_map[full_name] = cur.lastrowid
            stats["entities_created"] += 1

    # 2. Upsert developer_accounts
    acc_conflict_sql = (
        """
            ON CONFLICT(entity_id, platform) DO UPDATE SET
                phone = excluded.phone,
                email = excluded.email,
                password_enc = CASE WHEN excluded.password_enc != '' THEN excluded.password_enc ELSE '' END,
                account_status = excluded.account_status,
                raw_status = excluded.raw_status,
                portal_url = excluded.portal_url,
                complaint_reason = excluded.complaint_reason,
                freeze_until = excluded.freeze_until,
                extra_accounts_json = excluded.extra_accounts_json,
                notes = excluded.notes,
                last_synced_at = excluded.last_synced_at,
                updated_at = excluded.updated_at
        """
        if replace_all
        else """
            ON CONFLICT(entity_id, platform) DO UPDATE SET
                phone = CASE WHEN excluded.phone != '' THEN excluded.phone ELSE developer_accounts.phone END,
                email = CASE WHEN excluded.email != '' THEN excluded.email ELSE developer_accounts.email END,
                password_enc = CASE WHEN excluded.password_enc != '' THEN excluded.password_enc ELSE developer_accounts.password_enc END,
                account_status = excluded.account_status,
                raw_status = excluded.raw_status,
                portal_url = CASE WHEN excluded.portal_url != '' THEN excluded.portal_url ELSE developer_accounts.portal_url END,
                complaint_reason = CASE WHEN excluded.complaint_reason != '' THEN excluded.complaint_reason ELSE developer_accounts.complaint_reason END,
                freeze_until = CASE WHEN excluded.freeze_until != '' THEN excluded.freeze_until ELSE developer_accounts.freeze_until END,
                extra_accounts_json = CASE WHEN excluded.extra_accounts_json != '' THEN excluded.extra_accounts_json ELSE developer_accounts.extra_accounts_json END,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE developer_accounts.notes END,
                last_synced_at = excluded.last_synced_at,
                updated_at = excluded.updated_at
        """
    )
    for acc in parsed.accounts:
        eid = entity_id_map.get(acc.entity_full_name)
        if not eid:
            continue
        pwd_enc = encrypt_text(acc.password_plain)
        extra_enc = encrypt_text(json.dumps(acc.extra_accounts, ensure_ascii=False)) if acc.extra_accounts else ""
        conn.execute(
            f"""
            INSERT INTO developer_accounts (
                entity_id, platform, phone, email, password_enc, account_status, raw_status,
                portal_url, complaint_reason, freeze_until, extra_accounts_json, notes,
                last_synced_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {acc_conflict_sql}
            """,
            (
                eid, acc.platform, acc.phone, acc.email, pwd_enc, acc.account_status, acc.raw_status,
                acc.portal_url, acc.complaint_reason, acc.freeze_until, extra_enc, acc.notes,
                now, now, now,
            ),
        )
        stats["accounts_upserted"] += 1

    # 3. Upsert app_listings
    existing_keys = {r["source_row_key"] for r in conn.execute("SELECT source_row_key FROM app_listings")}
    for app in parsed.app_listings:
        eid = entity_id_map.get(app.entity_full_name)
        is_new = app.source_row_key not in existing_keys
        conn.execute(
            """
            INSERT INTO app_listings (
                sheet_name, sheet_type, app_code, app_name, app_id, raw_company, entity_id,
                secondary_entity_name, ui_version, csj_account, promo_channel, package_name,
                market, channel, online_version_name, online_version_code, promo_status,
                listing_status, status_group, update_version_name, update_version_code,
                submit_time, beian_name, wx_bind_status, download_url, reject_reason,
                rectify_reason, short_desc, app_intro, freeze_until, extra_json,
                source_row_key, last_synced_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_row_key) DO UPDATE SET
                app_code = excluded.app_code,
                app_name = excluded.app_name,
                app_id = excluded.app_id,
                raw_company = excluded.raw_company,
                entity_id = COALESCE(excluded.entity_id, app_listings.entity_id),
                secondary_entity_name = excluded.secondary_entity_name,
                ui_version = excluded.ui_version,
                csj_account = excluded.csj_account,
                promo_channel = excluded.promo_channel,
                package_name = excluded.package_name,
                market = excluded.market,
                channel = excluded.channel,
                online_version_name = excluded.online_version_name,
                online_version_code = excluded.online_version_code,
                promo_status = excluded.promo_status,
                listing_status = excluded.listing_status,
                status_group = excluded.status_group,
                update_version_name = excluded.update_version_name,
                update_version_code = excluded.update_version_code,
                submit_time = excluded.submit_time,
                beian_name = excluded.beian_name,
                wx_bind_status = excluded.wx_bind_status,
                download_url = excluded.download_url,
                reject_reason = excluded.reject_reason,
                rectify_reason = excluded.rectify_reason,
                short_desc = excluded.short_desc,
                app_intro = excluded.app_intro,
                freeze_until = CASE WHEN excluded.freeze_until != '' THEN excluded.freeze_until ELSE app_listings.freeze_until END,
                extra_json = excluded.extra_json,
                last_synced_at = excluded.last_synced_at,
                updated_at = excluded.updated_at
            """,
            (
                app.sheet_name, app.sheet_type, app.app_code, app.app_name, app.app_id,
                app.raw_company, eid, app.secondary_entity_name, app.ui_version, app.csj_account,
                app.promo_channel, app.package_name, app.market, app.channel,
                app.online_version_name, app.online_version_code, app.promo_status,
                app.listing_status, app.status_group, app.update_version_name,
                app.update_version_code, app.submit_time, app.beian_name,
                app.wx_bind_status, app.download_url, app.reject_reason, app.rectify_reason,
                app.short_desc, app.app_intro, app.freeze_until,
                json.dumps(app.extra_data, ensure_ascii=False), app.source_row_key, now, now, now,
            ),
        )
        if is_new:
            stats["apps_inserted"] += 1
            existing_keys.add(app.source_row_key)
        else:
            stats["apps_updated"] += 1

    # 4. Upsert rectification_records
    for rec in parsed.rectifications:
        eid = entity_id_map.get(rec.entity_full_name)
        conn.execute(
            """
            INSERT INTO rectification_records (
                source_sheet, app_code, app_name, raw_company, entity_id, package_name,
                channel, version_name, version_code, rectify_status, reason,
                event_time, freeze_until, notes, dedup_key, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedup_key) DO UPDATE SET
                entity_id = COALESCE(excluded.entity_id, rectification_records.entity_id),
                rectify_status = excluded.rectify_status,
                reason = excluded.reason,
                event_time = CASE WHEN excluded.event_time != '' THEN excluded.event_time ELSE rectification_records.event_time END,
                freeze_until = CASE WHEN excluded.freeze_until != '' THEN excluded.freeze_until ELSE rectification_records.freeze_until END,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE rectification_records.notes END,
                updated_at = excluded.updated_at
            """,
            (
                rec.source_sheet, rec.app_code, rec.app_name, rec.raw_company, eid,
                rec.package_name, rec.channel, rec.version_name, rec.version_code,
                rec.rectify_status, rec.reason, rec.event_time, rec.freeze_until,
                rec.notes, rec.dedup_key, now, now,
            ),
        )
        stats["rectifications_upserted"] += 1

    # 4.5. 全量覆盖模式下清除新表格之外的旧记录
    if replace_all:
        new_app_keys = {a.source_row_key for a in parsed.app_listings}
        del_app_ids = [
            (r["id"],)
            for r in conn.execute("SELECT id, source_row_key FROM app_listings")
            if r["source_row_key"] not in new_app_keys
        ]
        if del_app_ids:
            conn.executemany("DELETE FROM app_listings WHERE id = ?", del_app_ids)
            stats["apps_deleted"] = len(del_app_ids)

        new_rect_keys = {r.dedup_key for r in parsed.rectifications}
        if not new_rect_keys:
            cur_del_rect = conn.execute("DELETE FROM rectification_records")
            stats["rectifications_deleted"] = cur_del_rect.rowcount if cur_del_rect.rowcount >= 0 else 0
        else:
            del_rect_ids = [
                (r["id"],)
                for r in conn.execute("SELECT id, dedup_key FROM rectification_records")
                if r["dedup_key"] not in new_rect_keys
            ]
            if del_rect_ids:
                conn.executemany("DELETE FROM rectification_records WHERE id = ?", del_rect_ids)
                stats["rectifications_deleted"] = len(del_rect_ids)

        new_acc_pairs = {
            (entity_id_map[a.entity_full_name], a.platform)
            for a in parsed.accounts
            if a.entity_full_name in entity_id_map
        }
        del_acc_ids = [
            (r["id"],)
            for r in conn.execute("SELECT id, entity_id, platform FROM developer_accounts")
            if (r["entity_id"], r["platform"]) not in new_acc_pairs
        ]
        if del_acc_ids:
            conn.executemany("DELETE FROM developer_accounts WHERE id = ?", del_acc_ids)
            stats["accounts_deleted"] = len(del_acc_ids)

        del_ent_ids = [
            (r["id"], r["full_name"])
            for r in conn.execute("SELECT id, full_name FROM entities")
            if r["full_name"] not in parsed.entities
        ]
        if del_ent_ids:
            conn.executemany("DELETE FROM entities WHERE id = ?", [(eid,) for eid, _ in del_ent_ids])
            for _, fname in del_ent_ids:
                entity_id_map.pop(fname, None)
            stats["entities_deleted"] = len(del_ent_ids)

    # 5. Recompute all entity statuses
    for eid in entity_id_map.values():
        recompute_entity_status(conn, eid)

    import_label = "Excel 全量覆盖重建" if replace_all else "Excel 增量合并"
    extra_del_msg = (
        f"；清除旧数据：App {stats['apps_deleted']}，主体 {stats['entities_deleted']}，账号 {stats['accounts_deleted']}，整改 {stats['rectifications_deleted']}"
        if replace_all
        else ""
    )
    write_audit_log(
        conn,
        actor=actor,
        target_type="excel_import",
        target_id=None,
        target_label=import_label,
        action="import",
        before_data={},
        after_data=stats,
        summary=f"{import_label}完成：新增 App {stats['apps_inserted']}，更新 App {stats['apps_updated']}，主体新增 {stats['entities_created']}，账号 {stats['accounts_upserted']}，整改记录 {stats['rectifications_upserted']}{extra_del_msg}",
    )
    conn.commit()
    return stats


_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_excel_val(val: Any) -> Any:
    """清洗写入 Excel 单元格值中的 XML 非法控制字符，防止 openpyxl 抛出 IllegalCharacterError。"""
    if isinstance(val, str):
        return _ILLEGAL_XML_RE.sub("", val)
    return val


def _append_clean_row(ws, vals: List[Any]) -> None:
    ws.append([clean_excel_val(v) for v in vals])


def _style_header(ws, cols: int) -> None:
    fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    font = Font(color="FFFFFF", bold=True, size=10)
    for c in range(1, cols + 1):
        cell = ws.cell(1, c)
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"


def write_styled_sheet(
    wb: openpyxl.Workbook,
    title: str,
    headers: List[str],
    rows: List[List[Any]],
    *,
    money_cols: Tuple[int, ...] = (),
    int_cols: Tuple[int, ...] = (),
    bold_row_indices: Optional[set] = None,
    use_active: bool = False,
):
    """创建并填充带统一样式表头、数字格式、首行冻结与列宽自适应的工作表。"""
    clean_title = re.sub(r"[\\/*?:\[\]]", "_", str(title or "Sheet"))[:31] or "Sheet"
    ws = wb.active if use_active else wb.create_sheet(clean_title)
    if use_active:
        ws.title = clean_title
    ws.append([clean_excel_val(h) for h in headers])
    _style_header(ws, len(headers))

    bold_set = bold_row_indices or set()
    summary_font = Font(bold=True, size=10)
    summary_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    col_widths = [sum(2 if ord(ch) > 127 else 1 for ch in str(h)) + 4 for h in headers]

    for row_idx, raw_row in enumerate(rows):
        cleaned = [clean_excel_val(v) for v in raw_row]
        ws.append(cleaned)
        excel_r = row_idx + 2
        is_summary = row_idx in bold_set
        for c_idx, val in enumerate(cleaned):
            col_no = c_idx + 1
            cell = ws.cell(excel_r, col_no)
            if col_no in money_cols and isinstance(val, (int, float)):
                cell.number_format = "#,##0.00"
            elif col_no in int_cols and isinstance(val, (int, float)):
                cell.number_format = "#,##0"
            if is_summary:
                cell.font = summary_font
                cell.fill = summary_fill
            txt = "" if val is None else str(val)
            est = sum(2 if ord(ch) > 127 else 1 for ch in txt[:60]) + 3
            if est > col_widths[c_idx]:
                col_widths[c_idx] = min(52, est)

    for c_idx, w in enumerate(col_widths):
        ws.column_dimensions[get_column_letter(c_idx + 1)].width = max(10, min(52, w))
    return ws


def export_workbook(conn, include_secrets: bool = False) -> bytes:
    """导出包含总览、主体账号、整改台账与各品类工作表的最新 Excel 字节流。"""
    wb = openpyxl.Workbook()
    # 1. 状态统计总览
    ws_sum = wb.active
    ws_sum.title = "状态统计总览"
    _append_clean_row(ws_sum, ["主体全称", "简称", "主体状态", "上架记录数", "已上架", "审核中", "需整改", "驳回", "已下架", "冻结拉黑"])

    ent_rows = conn.execute(
        """
        SELECT e.id, e.full_name, e.short_name, e.entity_status,
            COUNT(a.id) AS total_apps,
            SUM(CASE WHEN a.status_group='已上架' THEN 1 ELSE 0 END) AS online_cnt,
            SUM(CASE WHEN a.status_group='审核中' THEN 1 ELSE 0 END) AS review_cnt,
            SUM(CASE WHEN a.status_group='需整改' THEN 1 ELSE 0 END) AS rect_cnt,
            SUM(CASE WHEN a.status_group='驳回' THEN 1 ELSE 0 END) AS reject_cnt,
            SUM(CASE WHEN a.status_group='已下架' THEN 1 ELSE 0 END) AS off_cnt,
            SUM(CASE WHEN a.status_group='冻结拉黑' THEN 1 ELSE 0 END) AS freeze_cnt
        FROM entities e
        LEFT JOIN app_listings a ON a.entity_id = e.id
        GROUP BY e.id
        ORDER BY total_apps DESC, e.id ASC
        """
    ).fetchall()
    for r in ent_rows:
        _append_clean_row(ws_sum, [
            r["full_name"], r["short_name"], r["entity_status"],
            r["total_apps"] or 0, r["online_cnt"] or 0, r["review_cnt"] or 0,
            r["rect_cnt"] or 0, r["reject_cnt"] or 0, r["off_cnt"] or 0, r["freeze_cnt"] or 0,
        ])
    _style_header(ws_sum, 10)

    # 2. 主体与开发者账号
    ws_dev = wb.create_sheet("开发者账号")
    dev_hdr = ["公司", "平台", "手机号", "邮箱"]
    if include_secrets:
        dev_hdr.append("密码")
    dev_hdr.extend(["状态", "原始状态", "冻结截止", "网站", "被投诉原因", "备注"])
    if include_secrets:
        dev_hdr.append("第三方账号详情")
    _append_clean_row(ws_dev, dev_hdr)

    acc_rows = conn.execute(
        """
        SELECT e.full_name, d.*
        FROM developer_accounts d
        JOIN entities e ON d.entity_id = e.id
        ORDER BY e.id ASC, d.id ASC
        """
    ).fetchall()
    for r in acc_rows:
        row_vals = [
            r["full_name"],
            r["platform"],
            r["phone"] if include_secrets else mask_phone(r["phone"]),
            r["email"] if include_secrets else mask_email(r["email"]),
        ]
        if include_secrets:
            row_vals.append(decrypt_text(r["password_enc"]))
        complaint = r["complaint_reason"] if include_secrets else mask_text_secrets(r["complaint_reason"])
        row_vals.extend([
            r["account_status"], r["raw_status"], r["freeze_until"],
            r["portal_url"], complaint, r["notes"],
        ])
        if include_secrets:
            row_vals.append(decrypt_text(r["extra_accounts_json"]))
        _append_clean_row(ws_dev, row_vals)
    _style_header(ws_dev, len(dev_hdr))

    # 3. 整改与下架记录
    ws_rect = wb.create_sheet("App整改下架记录")
    rect_hdr = ["来源表", "AppCode", "App名称", "公司", "包名", "渠道", "在架版本名", "在架版本号", "整改状态", "整改原因", "整改/下架时间", "冻结结束时间", "备注"]
    _append_clean_row(ws_rect, rect_hdr)
    for r in conn.execute("SELECT * FROM rectification_records ORDER BY id DESC"):
        _append_clean_row(ws_rect, [
            r["source_sheet"], r["app_code"], r["app_name"], r["raw_company"],
            r["package_name"], r["channel"], r["version_name"], r["version_code"],
            r["rectify_status"], r["reason"], r["event_time"], r["freeze_until"], r["notes"],
        ])
    _style_header(ws_rect, len(rect_hdr))

    # 4. 按品类工作表导出 App 记录（Excel sheet 名上限 31 字符）
    by_sheet: Dict[str, List[Any]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT a.*, COALESCE(e.short_name, a.raw_company) AS ent_label
        FROM app_listings a
        LEFT JOIN entities e ON a.entity_id = e.id
        ORDER BY a.sheet_name ASC, a.id ASC
        """
    ):
        by_sheet[r["sheet_name"] or "未分类"].append(r)

    app_hdr = [
        "AppCode", "App名称", "Appid", "公司", "包名", "应用市场", "渠道",
        "在架版本名", "在架版本号", "推广状态", "上架状态", "状态分类",
        "更新版本名", "更新版本号", "提交时间", "冻结结束时间",
        "驳回原因", "整改原因", "一句话介绍", "应用简介",
    ]
    used_titles = set(wb.sheetnames)
    for sname, items in by_sheet.items():
        clean_title = re.sub(r"[\\/*?:\[\]]", "_", sname)[:31] or "未分类"
        title = clean_title
        idx = 2
        while title in used_titles:
            suffix = f"_{idx}"
            title = clean_title[: 31 - len(suffix)] + suffix
            idx += 1
        used_titles.add(title)
        ws = wb.create_sheet(title)
        _append_clean_row(ws, app_hdr)
        for r in items:
            _append_clean_row(ws, [
                r["app_code"], r["app_name"], r["app_id"], r["raw_company"] or r["ent_label"],
                r["package_name"], r["market"], r["channel"],
                r["online_version_name"], r["online_version_code"], r["promo_status"],
                r["listing_status"], r["status_group"],
                r["update_version_name"], r["update_version_code"], r["submit_time"], r["freeze_until"],
                r["reject_reason"], r["rectify_reason"], r["short_desc"], r["app_intro"],
            ])
        _style_header(ws, len(app_hdr))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
