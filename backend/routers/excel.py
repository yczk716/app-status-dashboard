# -*- coding: utf-8 -*-
"""Excel 增量导入（预览+合并）与标准多 Sheet 导出路由。"""

import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, Tuple

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from backend.db import write_audit_log
from backend.deps import get_db, get_optional_user, require_permission
from backend.permissions import user_has_permission
from backend.services.category_catalog import import_category_catalog_xlsx
from backend.services.excel_io import ParsedWorkbook, apply_import, export_workbook, parse_workbook, preview_import

router = APIRouter(prefix="/api/excel", tags=["excel"])

# 内存暂存已解析待确认导入的 Workbook（键为 token -> (expire_ts, ParsedWorkbook, filename)）
_PREVIEW_CACHE: Dict[str, Tuple[float, ParsedWorkbook, str]] = {}


class ImportConfirmReq(BaseModel):
    token: str
    mode: str = "merge"  # merge（增量合并） | replace（全量覆盖重建，清除表外旧数据）


def _cleanup_cache() -> None:
    now = time.time()
    expired = [k for k, (exp, _, _) in _PREVIEW_CACHE.items() if exp < now]
    for k in expired:
        _PREVIEW_CACHE.pop(k, None)


@router.post("/preview")
async def excel_preview(
    file: UploadFile = File(...),
    user: dict = Depends(require_permission("apps_edit")),
    conn=Depends(get_db),
):
    _cleanup_cache()
    if not file.filename or not file.filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="请上传 .xlsx 或 .xlsm 格式的 Excel 文件")
    raw = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
        tmp.write(raw)
        tmp_path = Path(tmp.name)
    try:
        parsed = parse_workbook(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    diff = preview_import(conn, parsed)
    token = uuid.uuid4().hex
    _PREVIEW_CACHE[token] = (time.time() + 1800, parsed, file.filename)
    return {"token": token, "filename": file.filename, **diff}


@router.post("/import")
def excel_import_confirm(payload: ImportConfirmReq, user: dict = Depends(require_permission("apps_edit")), conn=Depends(get_db)):
    admin = user["username"]
    _cleanup_cache()
    item = _PREVIEW_CACHE.pop(payload.token, None)
    if not item:
        raise HTTPException(status_code=400, detail="预览凭证已过期或不存在，请重新上传文件预览")
    _, parsed, filename = item
    replace_all = (payload.mode or "").strip().lower() == "replace"
    stats = apply_import(conn, parsed, actor=f"excel:{admin}", replace_all=replace_all)
    return {"ok": True, "filename": filename, "mode": "replace" if replace_all else "merge", "stats": stats}


@router.get("/export")
def excel_export(
    include_secrets: int = Query(0),
    user: dict | None = Depends(get_optional_user),
    conn=Depends(get_db),
):
    # 仅具备台账编辑权限且明确要求时允许导出明文凭据
    allow_secrets = user_has_permission(user, "apps_edit") and bool(include_secrets)
    content = export_workbook(conn, include_secrets=allow_secrets)
    suffix = "全量备份(含凭证)" if allow_secrets else "公开脱敏版"
    suffix_ascii = "full_secrets" if allow_secrets else "public"
    from urllib.parse import quote
    fname = quote(f"APP与主体状态导出_{suffix}.xlsx")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="app_status_export_{suffix_ascii}.xlsx"; filename*=UTF-8\'\'{fname}'},
    )


@router.post("/import-category-catalog")
async def excel_import_category_catalog(
    file: UploadFile = File(...),
    user: dict = Depends(require_permission("apps_edit")),
    conn=Depends(get_db),
):
    admin = user["username"]
    """上传新版品类表（仅含 AppCode/App名称/公司/包名 映射）并全量匹配所有应用品类与 AppCode。"""
    if not file.filename or not file.filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="请上传 .xlsx 或 .xlsm 格式的品类表 Excel 文件")
    raw = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
        tmp.write(raw)
        tmp_path = Path(tmp.name)
    try:
        stats = import_category_catalog_xlsx(conn, tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    write_audit_log(
        conn,
        admin,
        "category_catalog",
        None,
        file.filename,
        "import_category_catalog",
        {},
        stats,
        summary=(
            f"导入品类字典 {file.filename}（{stats.get('sheets_count', 0)} 个品类，"
            f"{stats.get('unique_packages', 0)} 个包名），命中 {stats.get('matched', 0)} 条台账"
        ),
    )
    conn.commit()
    return {"ok": True, "filename": file.filename, "stats": stats}
