# App Status Dashboard — Multi-Platform App Listing & Entity Health Console

[English](#overview) | [中文说明](#中文说明)

## Overview

**App Status Dashboard** is a FastAPI + SQLite + modular vanilla JavaScript management console designed to track mobile app listing status, developer entity health, rectification/freeze ledgers, email alert ingestion, and ad-spend OAuth synchronization.

### Key Features
- **Entity & App Health Ledger**: Centralized status normalization across major mobile distribution channels with Excel multi-sheet import/export (`backend/services/excel_io.py`).
- **Encrypted Credential Storage**: Application secrets and OAuth tokens are encrypted at rest using Fernet (`cryptography`) with PBKDF2-SHA256 admin authentication (`backend/security.py`).
- **Automated Email & Channel Sync**: Configurable IMAP alert parsing (`backend/services/email_parser.py`) and OAuth 2.0 ad-spend sync connectors (`backend/services/vivo_spend.py`).
- **Audit Logging & RBAC**: Role-based access control and full audit trail for status changes.

### Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# IMPORTANT: set a strong APP_ADMIN_PASSWORD in .env before starting

uvicorn backend.main:app --host 127.0.0.1 --port 8780
```

### 中文说明

**APP 状态管理台**基于 FastAPI + SQLite + 原生模块化前端构建，用于统一管理多渠道 App 上架状态、开发者主体健康度、整改与冻结台账、邮箱告警解析及投放消耗数据同步。

- **安全设计**：所有敏感凭证（邮箱授权码、OAuth Secret/Token）均经 Fernet 静态加密落库，管理员密码采用 PBKDF2-SHA256 加盐哈希。
- **可配置主体映射**：企业简称映射与 OAuth 参数全部支持通过环境变量与外部 JSON 文件注入（见 `data/entity_aliases.example.json` 与 `.env.example`）。

## License

MIT License — see [LICENSE](./LICENSE).
