"""Secrets: provider encryption key, admin token, constant-time checks.

The provider encryption key lives in its own file (master.key) and never in the
database, so a leaked database copy is not enough to decrypt stored API keys.
Key material is never returned by the API and never written to logs.
"""

from __future__ import annotations

import base64
import hmac
import os
import secrets
import stat
import threading
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import config

_HKDF_INFO = b"chartaudit/provider-key/v1"


def _secure_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _load_or_create_master_key() -> bytes:
    path = config.MASTER_KEY_PATH
    if path.exists():
        raw = path.read_bytes().strip()
        if len(raw) >= 32:
            return raw
    raw = base64.urlsafe_b64encode(secrets.token_bytes(32))
    _secure_write(path, raw)
    return raw


_MASTER: bytes | None = None
_FERNET: Fernet | None = None
_master_lock = threading.Lock()


def _master_key() -> bytes:
    global _MASTER
    with _master_lock:
        if _MASTER is None:
            _MASTER = _load_or_create_master_key()
        return _MASTER


def fernet() -> Fernet:
    global _FERNET
    if _FERNET is None:
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"chartaudit-static-salt",
            info=_HKDF_INFO,
        ).derive(_master_key())
        _FERNET = Fernet(base64.urlsafe_b64encode(derived))
    return _FERNET


def encrypt_api_key(api_key: str) -> bytes:
    return fernet().encrypt(api_key.encode("utf-8"))


def decrypt_api_key(token: bytes) -> str | None:
    try:
        return fernet().decrypt(token).decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        return None


_ADMIN_CACHE: str | None = None


def admin_token() -> str:
    """Token from CHARTAUDIT_ADMIN_TOKEN, else a generated .runtime/admin-token."""
    global _ADMIN_CACHE
    if _ADMIN_CACHE:
        return _ADMIN_CACHE
    env = os.environ.get("CHARTAUDIT_ADMIN_TOKEN", "").strip()
    if env:
        _ADMIN_CACHE = env
        return env
    path = config.ADMIN_TOKEN_PATH
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            _ADMIN_CACHE = token
            return token
    token = secrets.token_urlsafe(32)
    _secure_write(path, token.encode("utf-8"))
    _ADMIN_CACHE = token
    return token


def admin_token_source() -> str:
    return "env" if os.environ.get("CHARTAUDIT_ADMIN_TOKEN", "").strip() else "file"


def check_admin_token(provided: str | None) -> bool:
    if not provided:
        return False
    expected = admin_token()
    return hmac.compare_digest(provided.strip().encode("utf-8"), expected.encode("utf-8"))
