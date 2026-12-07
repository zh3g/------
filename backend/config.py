"""Runtime configuration for the ChartAudit backend.

All paths are resolved once at import time so the application has a single,
predictable data root.  Environment variables:

CHARTAUDIT_DATA_DIR       data root (default: <repo>/.runtime)
CHARTAUDIT_FRONTEND_DIST  built frontend directory (default: <repo>/frontend/dist)
CHARTAUDIT_ADMIN_TOKEN    admin token for write endpoints
CHARTAUDIT_AI_KEY         preconfigured ecloud API key
CHARTAUDIT_HOST/PORT      bind address (default 127.0.0.1:8765)
"""

from __future__ import annotations

import os
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent


def _expand(raw, default: Path) -> Path:
    if raw is None or not str(raw).strip():
        return default
    p = Path(os.path.expandvars(str(raw).strip())).expanduser()
    if not p.is_absolute():
        p = (REPO_ROOT / p).resolve()
    return p


DATA_DIR = _expand(os.environ.get("CHARTAUDIT_DATA_DIR"), REPO_ROOT / ".runtime")
AUDITS_DIR = DATA_DIR / "audits"
MASTER_KEY_PATH = DATA_DIR / "master.key"
ADMIN_TOKEN_PATH = DATA_DIR / "admin-token"
DB_PATH = DATA_DIR / "chartaudit.sqlite3"
FRONTEND_DIST = _expand(
    os.environ.get("CHARTAUDIT_FRONTEND_DIST"), REPO_ROOT / "frontend" / "dist"
)

HOST = os.environ.get("CHARTAUDIT_HOST", "127.0.0.1")
PORT = int(os.environ.get("CHARTAUDIT_PORT", "8765"))

MAX_UPLOAD_BYTES = int(os.environ.get("CHARTAUDIT_MAX_UPLOAD_BYTES", str(128 * 1024 * 1024)))
MAX_SOURCE_BYTES = int(os.environ.get("CHARTAUDIT_MAX_SOURCE_BYTES", str(100 * 1024 * 1024)))
# History snapshots include the source files plus saved recognition/crop results.
# Keep a separate, larger cap so ordinary API upload limits do not reject a
# resumable workflow snapshot after analysis has added its preview data.
MAX_HISTORY_BYTES = int(os.environ.get("CHARTAUDIT_MAX_HISTORY_BYTES", str(512 * 1024 * 1024)))
MAX_SOURCE_ROWS = int(os.environ.get("CHARTAUDIT_MAX_SOURCE_ROWS", "20000"))
MAX_PDF_PAGES = int(os.environ.get("CHARTAUDIT_MAX_PDF_PAGES", "200"))
CHART_CROP_ENHANCEMENT_ENABLED = os.environ.get("CHARTAUDIT_CROP_ENHANCEMENT_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}

# Preconfigured China Mobile Cloud provider.  The API key is never stored here.
ECLOUD_PROVIDER_ID = "ecloud"
ECLOUD_NAME = "中国移动云 ecloud（预配置）"
ECLOUD_BASE_URL = os.environ.get(
    "CHARTAUDIT_ECLOUD_BASE_URL", "https://zhenze-huhehaote.cmecloud.cn/v1"
).rstrip("/")
ECLOUD_MODEL = os.environ.get("CHARTAUDIT_ECLOUD_MODEL", "deepseek-v4.1-flash")

# Network policy for outbound AI calls.
AI_CONNECT_TIMEOUT = float(os.environ.get("CHARTAUDIT_AI_CONNECT_TIMEOUT", "5"))
AI_READ_TIMEOUT = float(os.environ.get("CHARTAUDIT_AI_READ_TIMEOUT", "45"))
ALLOW_INSECURE_HTTP = os.environ.get("CHARTAUDIT_ALLOW_INSECURE_HTTP", "") == "1"
ALLOW_LOOPBACK_AI = os.environ.get("CHARTAUDIT_ALLOW_LOOPBACK_AI", "") == "1"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDITS_DIR.mkdir(parents=True, exist_ok=True)


def audit_dir(audit_id: str) -> Path:
    p = AUDITS_DIR / audit_id
    p.mkdir(parents=True, exist_ok=True)
    return p
