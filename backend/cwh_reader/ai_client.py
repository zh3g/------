"""OpenAI-compatible Chat Completions client for ChartAudit v2."""

from __future__ import annotations

import base64
import mimetypes
import re
from pathlib import Path
from typing import Any

from .. import ai

from .config import AIConfig

def redact_secrets(text: str, api_key: str = "") -> str:
    """Remove API keys and sk-* tokens from logs or error messages."""
    out = str(text or "")
    if api_key:
        out = out.replace(api_key, "***")
    out = re.sub(r"sk-[A-Za-z0-9_\-]{6,}", "sk-***", out)
    return out[:600]


def encode_image_data_url(image_path: str | Path) -> dict[str, Any]:
    """Read an image file and format it as an OpenAI image_url content part."""
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")
    mime, _ = mimetypes.guess_type(str(path))
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    raw = path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime};base64,{b64}"},
    }


def extract_json_object(
    text: str,
    required_keys: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """Extract the first valid top-level JSON object from model output text."""
    try:
        obj = ai.model_object(text)
    except ValueError:
        return None
    return obj if all(key in obj for key in required_keys or ()) else None


def chat_json(
    ai_config: AIConfig,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 2500,
    timeout: int = 120,
    required_keys: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Call OpenAI-compatible /chat/completions and parse a JSON object response.

    Returns dict with keys:
      ok (bool), parsed (dict | None), content (str), error (str | None), model (str)
    """
    provider = {"id": ai_config.provider_id, "base_url": ai_config.base_url, "model": ai_config.model}
    response = ai.chat(provider, ai_config.api_key, messages, max_tokens=max_tokens,
                       timeout=timeout, compact=True)
    if not response.get("ok"):
        return {**response, "parsed": None}
    parsed = extract_json_object(response.get("content", ""), required_keys)
    if parsed is None or response.get("finish_reason") in {"length", "content_filter", "refusal"}:
        return {**response, "ok": False, "parsed": None, "error": "模型未返回完整的有效 JSON 对象"}
    return {**response, "parsed": parsed}
