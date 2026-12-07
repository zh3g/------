"""Configuration loader for ChartAudit v2.

Reads optional ``.env.local`` (without mutating os.environ or printing secrets)
and environment variables, supporting unified OpenAI-compatible settings as
well as separate overrides for Vision (VLM) and Text (LLM) roles.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-flash"


@dataclass(frozen=True)
class AIConfig:
    """Resolved OpenAI-compatible AI endpoint configuration for one role."""

    role: str
    api_key: str
    base_url: str
    model: str
    provider_id: str | None = None


def _parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _normalize_base_url(url: str) -> str:
    cleaned = str(url or "").strip().rstrip("/")
    return cleaned or DEFAULT_BASE_URL


def load_ai_config(
    role: str = "llm",
    overrides: Mapping[str, str | None] | None = None,
    *,
    env_file: Path | str | None = None,
) -> AIConfig:
    """Load AI config for ``role`` ('llm' or 'vlm').

    Precedence (highest to lowest):
      1. Explicit ``overrides`` mapping (e.g., CLI flags)
      2. Role-specific env vars (``CHARTAUDIT_VLM_*`` or ``CHARTAUDIT_LLM_*``)
      3. Unified env vars (``CHARTAUDIT_API_KEY``, ``CHARTAUDIT_BASE_URL``, ``CHARTAUDIT_MODEL``)
      4. Values from ``.env.local`` in repository root (same key precedence)
      5. Built-in defaults for base_url and model (api_key stays empty if unset)
    """
    norm_role = (role or "llm").strip().lower()
    if norm_role not in ("llm", "vlm"):
        raise ValueError(f"Unsupported AI role: {role!r}. Expected 'llm' or 'vlm'.")

    dotenv_path = Path(env_file) if env_file is not None else (REPO_ROOT / ".env.local")
    file_vars = _parse_env_file(dotenv_path)

    def _lookup(key: str) -> str:
        val = os.environ.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
        fval = file_vars.get(key)
        if fval is not None and str(fval).strip():
            return str(fval).strip()
        return ""

    prefix = "CHARTAUDIT_VLM_" if norm_role == "vlm" else "CHARTAUDIT_LLM_"
    ov = overrides or {}

    api_key = (
        str(ov.get("api_key") or "").strip()
        or _lookup(f"{prefix}API_KEY")
        or _lookup("CHARTAUDIT_API_KEY")
    )
    base_url = _normalize_base_url(
        str(ov.get("base_url") or "").strip()
        or _lookup(f"{prefix}BASE_URL")
        or _lookup("CHARTAUDIT_BASE_URL")
        or DEFAULT_BASE_URL
    )
    model = (
        str(ov.get("model") or "").strip()
        or _lookup(f"{prefix}MODEL")
        or _lookup("CHARTAUDIT_MODEL")
        or DEFAULT_MODEL
    )

    return AIConfig(
        role=norm_role,
        api_key=api_key,
        base_url=base_url,
        model=model,
    )


def mask_secret(key: str) -> str:
    """Return a masked representation of an API key, never exposing the full secret."""
    cleaned = str(key or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) >= 8:
        return f"{cleaned[:4]}***{cleaned[-2:]}"
    return "***"


def save_env_local(
    entries: Mapping[str, str],
    env_file: Path | str | None = None,
) -> Path:
    """Merge non-empty key-value entries into ``.env.local`` without exposing secrets."""
    target = Path(env_file) if env_file is not None else (REPO_ROOT / ".env.local")
    merged = _parse_env_file(target)
    for k, v in entries.items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if key and val:
            merged[key] = val

    lines = [
        "# ChartAudit v2 本地密钥配置（已在 .gitignore 中忽略，切勿提交到仓库）",
    ]
    ordered_keys = [
        "CHARTAUDIT_BASE_URL",
        "CHARTAUDIT_MODEL",
        "CHARTAUDIT_API_KEY",
        "CHARTAUDIT_LLM_BASE_URL",
        "CHARTAUDIT_LLM_MODEL",
        "CHARTAUDIT_LLM_API_KEY",
        "CHARTAUDIT_VLM_BASE_URL",
        "CHARTAUDIT_VLM_MODEL",
        "CHARTAUDIT_VLM_API_KEY",
    ]
    written: set[str] = set()
    for k in ordered_keys:
        if k in merged:
            lines.append(f"{k}={merged[k]}")
            written.add(k)
    for k in sorted(merged):
        if k not in written:
            lines.append(f"{k}={merged[k]}")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target
