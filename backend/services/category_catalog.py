# -*- coding: utf-8 -*-
"""品类与 AppCode 标准字典解析、入库与全量台账自动匹配服务。"""

import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl

from backend.security import utcnow_iso

_PKG_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z0-9_]+)+$")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff\s]+")
_CODE_PREFIX_RE = re.compile(r"^(\d+(?:_\d+)?)")
_AUTO_SHEET_SUFFIXES = ("开放平台", "邮箱直采", "同步新增")


def ensure_catalog_table(conn: sqlite3.Connection) -> None:
    """幂等确保 app_category_catalog 表及索引存在。"""
    conn.executescript(
        """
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
        """
    )


def clean_package_name(raw: Any) -> str:
    """清洗包名中的零宽字符、空白与括号备注，校验后返回规范包名。"""
    s = _ZERO_WIDTH_RE.sub("", str(raw or ""))
    s = re.split(r"[（(]", s)[0].strip()
    if _PKG_RE.match(s):
        return s.lower()
    return ""


def normalize_app_name(raw: Any) -> str:
    """标准化应用名用于模糊/精确对照（去空白、去常见分隔符并小写）。"""
    s = _ZERO_WIDTH_RE.sub("", str(raw or "")).lower()
    return s


def extract_app_name_variants(raw: Any) -> List[str]:
    """提取应用名标准化变体（完整名、括号/短横线前主名、括号内有效别名）。"""
    txt = str(raw or "").strip()
    if not txt:
        return []
    variants: List[str] = []

    def _add(val: str) -> None:
        nv = normalize_app_name(val)
        if len(nv) >= 2 and nv not in variants:
            variants.append(nv)

    _add(txt)
    # 去掉末尾小尾巴（如 "（10021的）" / "（yw）"）
    base = re.split(r"[（(\-－]", txt)[0].strip()
    _add(base)
    for m in re.finditer(r"[（(]([^）)]+)[）)]", txt):
        inner = m.group(1).strip()
        if len(inner) >= 3 and not inner.endswith("的"):
            _add(inner)
    return variants


def _clean_company_short(raw: Any) -> str:
    lines = str(raw or "").strip().splitlines()
    s = lines[0].strip() if lines else ""
    s = re.split(r"[（(/]", s)[0].strip()
    if "已经用过" in s or "认领" in s:
        return ""
    return s


def parse_category_catalog_xlsx(xlsx_path: Path) -> List[Dict[str, str]]:
    """解析多 Sheet 品类字典 Excel，向下继承 AppCode 与主应用名并清洗包名。"""
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    records: List[Dict[str, str]] = []
    try:
        for sname in wb.sheetnames:
            ws = wb[sname]
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                continue
            hdr = [str(c or "").strip() for c in rows[0]]
            idx_code = 0
            idx_name = next((i for i, h in enumerate(hdr) if "名称" in h or h.lower() == "appname"), 1)
            idx_comp = next((i for i, h in enumerate(hdr) if "公司" in h or "主体" in h), 2)
            idx_pkg = next((i for i, h in enumerate(hdr) if "包名" in h), None)
            if idx_pkg is None:
                for col_i in range(min(8, max(len(hdr), 5))):
                    if any(
                        clean_package_name(r[col_i])
                        for r in rows[1:35]
                        if len(r) > col_i and r[col_i]
                    ):
                        idx_pkg = col_i
                        break
                if idx_pkg is None:
                    idx_pkg = 3

            cur_code = ""
            cur_name = ""
            for r in rows[1:]:
                def _cell(i: int) -> str:
                    return str(r[i] or "").strip() if i < len(r) and r[i] is not None else ""

                raw_code = _cell(idx_code)
                raw_name = _cell(idx_name)
                raw_comp = _cell(idx_comp)
                raw_pkg = _cell(idx_pkg)
                if not raw_code and not raw_name and not raw_comp and not raw_pkg:
                    continue

                if raw_code and "已经用过" not in raw_code:
                    m_code = _CODE_PREFIX_RE.match(raw_code)
                    if m_code:
                        cur_code = m_code.group(1)
                if raw_name:
                    cur_name = raw_name

                app_name = (raw_name or cur_name).strip()
                pkg = clean_package_name(raw_pkg)
                comp = _clean_company_short(raw_comp)
                if not pkg and not app_name:
                    continue

                records.append(
                    {
                        "category_name": sname.strip(),
                        "app_code": cur_code,
                        "app_name": app_name,
                        "app_name_norm": normalize_app_name(app_name),
                        "package_name": pkg,
                        "company_short": comp,
                    }
                )
    finally:
        wb.close()
    return records


def _harmony_fallback_pkg(pkg_low: str) -> str:
    """鸿蒙包名常在原包名中加入 `.hm.`（如 com.hm.xxx -> com.xxx）。"""
    if pkg_low.startswith("com.hm."):
        return "com." + pkg_low[len("com.hm."):]
    if pkg_low.startswith("com.ohos."):
        return "com." + pkg_low[len("com.ohos."):]
    return ""


def _build_catalog_indexes(conn: sqlite3.Connection) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT category_name, app_code, app_name, app_name_norm, package_name, company_short FROM app_category_catalog ORDER BY id ASC"
    ).fetchall()
    pkg_map: Dict[str, Tuple[str, str]] = {}
    ent_name_map: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
    name_candidates: Dict[str, List[Tuple[str, str, str]]] = {}

    for r in rows:
        cat = (r["category_name"] or "").strip()
        code = (r["app_code"] or "").strip()
        pkg = (r["package_name"] or "").strip().lower()
        comp = (r["company_short"] or "").strip()
        if pkg and pkg not in pkg_map:
            pkg_map[pkg] = (cat, code)
        for v in extract_app_name_variants(r["app_name"] or ""):
            if comp and (comp, v) not in ent_name_map:
                ent_name_map[(comp, v)] = (cat, code, pkg)
            name_candidates.setdefault(v, []).append((cat, code, pkg))

    # 仅保留无歧义的 name -> pkg，与 name -> (cat, code)
    name_map: Dict[str, Tuple[str, str]] = {}
    name_unique_pkg: Dict[str, str] = {}
    for nv, cands in name_candidates.items():
        # 第一项作兜底类别
        first_cat, first_code, _ = cands[0]
        codes = {c[1] for c in cands if c[1]}
        cats = {c[0] for c in cands if c[0]}
        name_map[nv] = (first_cat if len(cats) == 1 else cands[0][0], next(iter(codes)) if len(codes) == 1 else first_code)
        pkgs = {c[2] for c in cands if c[2]}
        if len(pkgs) == 1:
            name_unique_pkg[nv] = next(iter(pkgs))

    return {
        "total": len(rows),
        "pkg_map": pkg_map,
        "ent_name_map": ent_name_map,
        "name_map": name_map,
        "name_unique_pkg": name_unique_pkg,
    }


def _backfill_empty_packages(conn: sqlite3.Connection, idx: Dict[str, Any], now: str) -> int:
    """利用已有开放平台快照与品类字典，为空包名行（多为邮箱直采）回填真实包名。"""
    ent_pkg_by_name: Dict[Tuple[Any, str], set] = {}
    global_pkg_by_name: Dict[str, set] = {}
    for r in conn.execute(
        "SELECT entity_id, app_name, LOWER(TRIM(package_name)) AS pkg FROM app_listings WHERE TRIM(package_name) != ''"
    ).fetchall():
        pkg = (r["pkg"] or "").strip()
        if not pkg:
            continue
        for nv in extract_app_name_variants(r["app_name"] or ""):
            ent_pkg_by_name.setdefault((r["entity_id"], nv), set()).add(pkg)
            global_pkg_by_name.setdefault(nv, set()).add(pkg)

    ent_shorts = {
        r["id"]: (r["short_name"] or "").strip()
        for r in conn.execute("SELECT id, short_name FROM entities").fetchall()
    }

    filled = 0
    empty_rows = conn.execute(
        "SELECT id, entity_id, app_name FROM app_listings WHERE TRIM(package_name) = '' AND TRIM(app_name) != ''"
    ).fetchall()
    for r in empty_rows:
        eid = r["entity_id"]
        comp = ent_shorts.get(eid, "")
        matched_pkg = ""
        for nv in extract_app_name_variants(r["app_name"] or ""):
            if eid and len(ent_pkg_by_name.get((eid, nv), set())) == 1:
                matched_pkg = next(iter(ent_pkg_by_name[(eid, nv)]))
                break
            if comp and (comp, nv) in idx["ent_name_map"] and idx["ent_name_map"][(comp, nv)][2]:
                matched_pkg = idx["ent_name_map"][(comp, nv)][2]
                break
            if nv in idx["name_unique_pkg"]:
                matched_pkg = idx["name_unique_pkg"][nv]
                break
            if len(global_pkg_by_name.get(nv, set())) == 1:
                matched_pkg = next(iter(global_pkg_by_name[nv]))
                break
        if matched_pkg:
            conn.execute(
                "UPDATE app_listings SET package_name = ?, updated_at = ? WHERE id = ?",
                (matched_pkg, now, r["id"]),
            )
            filled += 1
    return filled


def _dedup_same_channel_packages(conn: sqlite3.Connection) -> int:
    """回填包名后合并同渠道同包名冗余行，优先保留开放平台快照行。"""
    rows = conn.execute(
        """
        SELECT id, channel, LOWER(TRIM(package_name)) AS pkg_low, source_row_key, app_code, last_synced_at
        FROM app_listings
        WHERE TRIM(package_name) != ''
        ORDER BY CASE WHEN source_row_key LIKE 'email_rebuild|%' THEN 1 ELSE 0 END ASC,
                 last_synced_at DESC, id DESC
        """
    ).fetchall()
    seen: Dict[Tuple[str, str], int] = {}
    del_ids: List[int] = []
    for r in rows:
        key = (r["channel"], r["pkg_low"])
        if key not in seen:
            seen[key] = r["id"]
        else:
            del_ids.append(r["id"])
    if del_ids:
        ph = ",".join("?" for _ in del_ids)
        conn.execute(f"DELETE FROM app_listings WHERE id IN ({ph})", del_ids)
    return len(del_ids)


def apply_category_catalog_to_listings(conn: sqlite3.Connection) -> Dict[str, Any]:
    """用 app_category_catalog 匹配并更新全部 app_listings / rectification_records 的品类与 AppCode。"""
    ensure_catalog_table(conn)
    idx = _build_catalog_indexes(conn)
    if idx["total"] == 0:
        return {"catalog_rows": 0, "packages_filled": 0, "deduped": 0, "matched": 0, "unmatched": 0}

    now = utcnow_iso()
    pkgs_filled = _backfill_empty_packages(conn, idx, now)
    deduped = _dedup_same_channel_packages(conn)

    ent_shorts = {
        r["id"]: (r["short_name"] or "").strip()
        for r in conn.execute("SELECT id, short_name FROM entities").fetchall()
    }

    matched = 0
    unmatched = 0
    code_updated = 0
    pkg_cat_cache: Dict[str, Tuple[str, str]] = {}

    all_rows = conn.execute(
        "SELECT id, entity_id, sheet_name, app_code, app_name, package_name FROM app_listings"
    ).fetchall()
    for r in all_rows:
        pkg_low = (r["package_name"] or "").strip().lower()
        comp = ent_shorts.get(r["entity_id"], "")
        cur_sheet = (r["sheet_name"] or "").strip()
        cur_code = (r["app_code"] or "").strip()

        hit: Optional[Tuple[str, str]] = None
        if pkg_low:
            hit = idx["pkg_map"].get(pkg_low)
            if not hit:
                hm_fb = _harmony_fallback_pkg(pkg_low)
                if hm_fb:
                    hit = idx["pkg_map"].get(hm_fb)
        if not hit:
            for nv in extract_app_name_variants(r["app_name"] or ""):
                if comp and (comp, nv) in idx["ent_name_map"]:
                    c, cd, _ = idx["ent_name_map"][(comp, nv)]
                    hit = (c, cd)
                    break
            if not hit:
                for nv in extract_app_name_variants(r["app_name"] or ""):
                    if nv in idx["name_map"]:
                        hit = idx["name_map"][nv]
                        break

        if hit:
            new_sheet, new_code_cand = hit
            new_code = new_code_cand or cur_code
            matched += 1
            if pkg_low:
                pkg_cat_cache[pkg_low] = (new_sheet, new_code)
            if new_sheet != cur_sheet or new_code != cur_code:
                if new_code != cur_code:
                    code_updated += 1
                conn.execute(
                    "UPDATE app_listings SET sheet_name = ?, app_code = ?, updated_at = ? WHERE id = ?",
                    (new_sheet, new_code, now, r["id"]),
                )
        else:
            unmatched += 1
            if not cur_sheet or cur_sheet.endswith(_AUTO_SHEET_SUFFIXES):
                if cur_sheet != "未归类":
                    conn.execute(
                        "UPDATE app_listings SET sheet_name = '未归类', updated_at = ? WHERE id = ?",
                        (now, r["id"]),
                    )

    # 同步回填 rectification_records 的品类与 AppCode
    for rr in conn.execute("SELECT id, source_sheet, app_code, app_name, package_name FROM rectification_records").fetchall():
        pkg_low = (rr["package_name"] or "").strip().lower()
        hit = pkg_cat_cache.get(pkg_low) or idx["pkg_map"].get(pkg_low)
        if not hit and rr["app_name"]:
            for nv in extract_app_name_variants(rr["app_name"]):
                if nv in idx["name_map"]:
                    hit = idx["name_map"][nv]
                    break
        if hit:
            new_sheet, new_code = hit
            final_code = new_code or rr["app_code"] or ""
            if new_sheet != rr["source_sheet"] or final_code != rr["app_code"]:
                conn.execute(
                    "UPDATE rectification_records SET source_sheet = ?, app_code = ?, updated_at = ? WHERE id = ?",
                    (new_sheet, final_code, now, rr["id"]),
                )

    return {
        "catalog_rows": idx["total"],
        "packages_filled": pkgs_filled,
        "deduped": deduped,
        "matched": matched,
        "unmatched": unmatched,
        "code_updated": code_updated,
        "total_listings_after": matched + unmatched,
    }


def import_category_catalog_xlsx(conn: sqlite3.Connection, xlsx_path: Path) -> Dict[str, Any]:
    """导入品类字典 Excel 到 app_category_catalog，并全量重算 app_listings 品类与 AppCode。"""
    ensure_catalog_table(conn)
    records = parse_category_catalog_xlsx(xlsx_path)
    now = utcnow_iso()
    conn.execute("DELETE FROM app_category_catalog")
    conn.executemany(
        """
        INSERT INTO app_category_catalog (
            category_name, app_code, app_name, app_name_norm, package_name, company_short, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["category_name"],
                r["app_code"],
                r["app_name"],
                r["app_name_norm"],
                r["package_name"],
                r["company_short"],
                now,
            )
            for r in records
        ],
    )
    match_stats = apply_category_catalog_to_listings(conn)
    sheets_cnt = len({r["category_name"] for r in records})
    unique_pkgs = len({r["package_name"] for r in records if r["package_name"]})
    return {
        "parsed_rows": len(records),
        "sheets_count": sheets_cnt,
        "unique_packages": unique_pkgs,
        **match_stats,
    }
