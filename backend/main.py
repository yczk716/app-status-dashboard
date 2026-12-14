# -*- coding: utf-8 -*-
"""FastAPI 应用主入口：初始化数据库、自动冷启动导入默认 Excel、挂载 API 与静态前端。"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.config import APP_DISABLE_SCHEDULER, DEFAULT_EXCEL_PATH, FRONTEND_DIR
from backend.db import get_connection, init_db
from backend.routers import apps, auth, dashboard, entities, entity_sync, excel, oppo_sync, rectifications, spend, sync, users
from backend.services.excel_io import apply_import, parse_workbook
from backend.services.email_sync import email_realtime_loop
from backend.services.scheduler import scheduler_loop


def bootstrap_data() -> None:
    """确保数据库已创建表结构，并在空库时自动全量导入默认 Excel。"""
    init_db()
    conn = get_connection()
    try:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM entities").fetchone()["c"]
        if cnt == 0 and DEFAULT_EXCEL_PATH.exists():
            parsed = parse_workbook(DEFAULT_EXCEL_PATH)
            apply_import(conn, parsed, actor="initial_bootstrap")
    finally:
        conn.close()


async def _warmup_caches_bg() -> None:
    try:
        def _warm():
            conn = get_connection()
            try:
                spend.warmup_default_spend_cache(conn)
            finally:
                conn.close()
        await asyncio.to_thread(_warm)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    bootstrap_data()
    stop_event = asyncio.Event()
    tasks = []
    if not APP_DISABLE_SCHEDULER:
        tasks.append(asyncio.create_task(_warmup_caches_bg()))
        tasks.append(asyncio.create_task(scheduler_loop(stop_event)))
        tasks.append(asyncio.create_task(email_realtime_loop(stop_event)))
    try:
        yield
    finally:
        stop_event.set()
        for t in tasks:
            try:
                await asyncio.wait_for(t, timeout=2.5)
            except Exception:
                pass


app = FastAPI(title="APP与主体状态统计及实时修改平台", version="1.0.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def no_cache_static(request, call_next):
    """首页与静态资源始终回源校验（etag 未变走 304），避免部署后浏览器继续用旧 JS/CSS。"""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path == "/index.html" or path.startswith("/assets/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

app.include_router(auth.router)
app.include_router(users.router)
app.include_router(dashboard.router)
app.include_router(entities.router)
app.include_router(apps.router)
app.include_router(rectifications.router)
app.include_router(sync.router)
app.include_router(oppo_sync.router)
app.include_router(entity_sync.router)
app.include_router(spend.router)
app.include_router(excel.router)


@app.get("/api/health")
def health_check():
    return {"status": "ok"}


if FRONTEND_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR / "assets")), name="assets")

    @app.get("/")
    def index_page():
        return FileResponse(str(FRONTEND_DIR / "index.html"))
