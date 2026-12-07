"""Provider registry: the built-in ecloud preset plus user-defined providers."""

from __future__ import annotations

import os
import uuid

from . import config, db, netguard, security


class ProviderError(ValueError):
    pass


BUILTIN_ID = config.ECLOUD_PROVIDER_ID


def _ecloud_key():
    row = db.get_provider(BUILTIN_ID)
    if row and row.get("key_enc"):
        return security.decrypt_api_key(row["key_enc"])
    key = os.environ.get("CHARTAUDIT_AI_KEY", "").strip()
    return key or None


def list_public():
    preset = db.get_provider(BUILTIN_ID) or {}
    items = [{
        "id": BUILTIN_ID,
        "name": preset.get("name", config.ECLOUD_NAME),
        "base_url": preset.get("base_url", config.ECLOUD_BASE_URL),
        "model": preset.get("model", config.ECLOUD_MODEL),
        "has_key": _ecloud_key() is not None,
        "builtin": True,
    }]
    for row in db.list_providers():
        if row["id"] == BUILTIN_ID:
            continue
        items.append({
            "id": row["id"],
            "name": row["name"],
            "base_url": row["base_url"],
            "model": row["model"],
            "has_key": bool(row.get("has_key")),
            "builtin": False,
        })
    return {"providers": items, "default_id": default_provider_id()}


def default_provider_id():
    if _ecloud_key():
        return BUILTIN_ID
    for row in db.list_providers():
        if row.get("has_key"):
            return row["id"]
    return BUILTIN_ID


def get_config(provider_id):
    pid = (provider_id or "").strip() or default_provider_id()
    if pid == BUILTIN_ID:
        row = db.get_provider(BUILTIN_ID) or {}
        return {
            "id": BUILTIN_ID,
            "name": row.get("name", config.ECLOUD_NAME),
            "base_url": row.get("base_url", config.ECLOUD_BASE_URL),
            "model": row.get("model", config.ECLOUD_MODEL),
            "has_key": _ecloud_key() is not None,
        }
    row = db.get_provider(pid)
    if not row:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "base_url": row["base_url"],
        "model": row["model"],
        "has_key": bool(row.get("has_key")),
    }


def get_api_key(provider_id):
    if provider_id == BUILTIN_ID:
        return _ecloud_key()
    row = db.get_provider(provider_id)
    if not row or not row.get("key_enc"):
        return None
    return security.decrypt_api_key(row["key_enc"])


def add_provider(payload):
    name = str(payload.get("name") or "").strip()
    base_url = str(payload.get("base_url") or "").strip()
    model = str(payload.get("model") or "").strip()
    api_key = str(payload.get("api_key") or "").strip()
    if not name:
        raise ProviderError("name 不能为空")
    if len(name) > 80:
        raise ProviderError("name 过长")
    if not model:
        raise ProviderError("model 不能为空")
    if len(model) > 120:
        raise ProviderError("model 过长")
    if not api_key:
        raise ProviderError("api_key 不能为空")
    if len(api_key) > 4096:
        raise ProviderError("api_key 过长")
    try:
        clean_url = netguard.validate_base_url(base_url)
    except netguard.UnsafeURLError as exc:
        raise ProviderError(f"base_url 不安全: {exc}") from exc
    provider_id = "p-" + uuid.uuid4().hex[:12]
    db.insert_provider(provider_id, name, clean_url, model,
                       security.encrypt_api_key(api_key))
    return {
        "id": provider_id,
        "name": name,
        "base_url": clean_url,
        "model": model,
        "has_key": True,
    }


def delete_provider(provider_id):
    if provider_id == BUILTIN_ID:
        raise ProviderError("预配置供应商不能删除")
    return db.delete_provider(provider_id)


def update_provider(provider_id, payload):
    existing = get_config(provider_id)
    if not existing:
        raise ProviderError("供应商不存在")
    name = str(payload.get("name") or "").strip()
    model = str(payload.get("model") or "").strip()
    key = str(payload.get("api_key") or "").strip()
    if not name or len(name) > 80:
        raise ProviderError("名称不能为空且不能超过 80 字")
    if not model or len(model) > 120:
        raise ProviderError("模型不能为空且不能超过 120 字")
    if len(key) > 4096:
        raise ProviderError("api_key 过长")
    try:
        url = netguard.validate_base_url(str(payload.get("base_url") or "").strip())
    except netguard.UnsafeURLError as exc:
        raise ProviderError(f"base_url 不安全: {exc}") from exc
    row = db.get_provider(provider_id)
    key_enc = security.encrypt_api_key(key) if key else (row.get("key_enc") if row else None)
    if not key_enc and provider_id == BUILTIN_ID and _ecloud_key():
        key_enc = security.encrypt_api_key(_ecloud_key())
    if not key_enc:
        raise ProviderError("首次配置请填写 API 密钥")
    with db.write_tx() as conn:
        conn.execute("INSERT INTO providers (id,name,base_url,model,key_enc,created_at) VALUES (?,?,?,?,?,?) "
                     "ON CONFLICT(id) DO UPDATE SET name=excluded.name,base_url=excluded.base_url,model=excluded.model,key_enc=excluded.key_enc",
                     (provider_id, name, url, model, key_enc, db.utc_now()))
    return get_config(provider_id)
