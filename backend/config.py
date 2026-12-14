# -*- coding: utf-8 -*-
"""全局配置与路径常量。"""

import os
from pathlib import Path

BASE_DIR: Path = Path(__file__).resolve().parent.parent
DATA_DIR: Path = Path(os.environ.get("APP_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH: Path = Path(os.environ.get("APP_DB_PATH", str(DATA_DIR / "app_status.db")))
SECRET_KEY_PATH: Path = Path(os.environ.get("APP_SECRET_KEY_PATH", str(DATA_DIR / ".secret.key")))
DEFAULT_EXCEL_PATH: Path = Path(
    os.environ.get("APP_DEFAULT_EXCEL_PATH", str(DATA_DIR / "app_records.xlsx"))
)
FRONTEND_DIR: Path = BASE_DIR / "frontend"

APP_PORT: int = int(os.environ.get("APP_PORT", "8780"))
APP_HOST: str = os.environ.get("APP_HOST", "127.0.0.1")
APP_ADMIN_USER: str = os.environ.get("APP_ADMIN_USER", "admin")
APP_ADMIN_PASSWORD: str = os.environ.get("APP_ADMIN_PASSWORD", "CHANGE_ME_BEFORE_DEPLOY")
APP_DISABLE_SCHEDULER: bool = os.environ.get("APP_DISABLE_SCHEDULER", "0") == "1"

SESSION_COOKIE_NAME: str = "app_status_session"
SESSION_TTL_SECONDS: int = 7 * 24 * 3600

MAIN_PLATFORMS = ("vivo", "oppo", "rongyao", "huawei", "harmony", "xiaomi")
PLATFORM_LABELS = {
    "xiaomi": "小米",
    "oppo": "OPPO",
    "vivo": "vivo",
    "rongyao": "荣耀",
    "huawei": "华为",
    "xxl_baidu": "百度信息流",
    "xxl_huawei": "华为信息流",
    "xxl_oppo": "OPPO信息流",
    "xxl_vivo1": "vivo信息流1",
    "xxl_vivo2": "vivo信息流2",
    "xxl_vivo3": "vivo信息流3",
    "xxl_vivo4": "vivo信息流4",
    "yingyongbao": "应用宝",
    "chuanyin": "传音",
    "harmony": "鸿蒙",
}
