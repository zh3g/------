"""OpenAI-compatible Chat Completions client for ChartAudit v2."""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from .config import AIConfig

_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _endpoint(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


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
    if not text:
        return None
    cleaned = str(text).strip()
    # Prefer fenced ```json ... ``` blocks if present.
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    candidates = list(fenced) + [cleaned]
    for block in candidates:
        try:
            parsed = json.loads(block)
        except ValueError:
            continue
        if isinstance(parsed, dict) and all(k in parsed for k in required_keys or ()):
            return parsed
    return None


def _is_multimodal_unsupported(status_code: int, body_text: str) -> bool:
    if status_code not in (400, 415, 422):
        return False
    lower = body_text.lower()
    markers = (
        "image_url",
        "multimodal",
        "vision",
        "unknown variant",
        "expected `text`",
        "does not support image",
        "unsupported content type",
        "invalid content type",
    )
    return any(m in lower for m in markers)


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
    if not ai_config.api_key:
        env_hint = (
            "CHARTAUDIT_VLM_API_KEY 或 CHARTAUDIT_API_KEY"
            if ai_config.role == "vlm"
            else "CHARTAUDIT_LLM_API_KEY 或 CHARTAUDIT_API_KEY"
        )
        return {
            "ok": False,
            "parsed": None,
            "content": "",
            "error": f"未配置 API Key，请设置 {env_hint}（或写入 .env.local）",
            "model": ai_config.model,
        }

    url = _endpoint(ai_config.base_url)
    payload = {
        "model": ai_config.model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {ai_config.api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if urlsplit(url).hostname == "api.deepseek.com" and ai_config.model == "deepseek-flash":
        payload["thinking"] = {"type": "disabled"}

    try:
        with requests.Session() as session:
            resp = session.post(
                url,
                json=payload,
                headers=headers,
                timeout=(10, timeout),
                allow_redirects=False,
                stream=True,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                return {
                    "ok": False,
                    "parsed": None,
                    "content": "",
                    "error": "AI 接口返回了重定向，已拒绝跟随",
                    "model": ai_config.model,
                }
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(8192):
                total += len(chunk)
                if total > _MAX_RESPONSE_BYTES:
                    return {
                        "ok": False,
                        "parsed": None,
                        "content": "",
                        "error": "AI 接口响应过大，已中断",
                        "model": ai_config.model,
                    }
                chunks.append(chunk)
            raw_body = b"".join(chunks).decode("utf-8", "replace")
            if resp.status_code >= 400:
                snippet = redact_secrets(raw_body, ai_config.api_key)
                if ai_config.role == "vlm" and _is_multimodal_unsupported(resp.status_code, raw_body):
                    return {
                        "ok": False,
                        "parsed": None,
                        "content": "",
                        "error": (
                            f"当前视觉模型接口 ({ai_config.model} @ {ai_config.base_url}) 不支持图片输入（纯文本模型）。"
                            "请单独配置支持视觉的多模态接口：设置环境变量 CHARTAUDIT_VLM_BASE_URL、"
                            "CHARTAUDIT_VLM_MODEL 和 CHARTAUDIT_VLM_API_KEY（例如 ecloud 的 deepseek-v4.1-flash）。"
                            f" 原始响应: HTTP {resp.status_code}: {snippet}"
                        ),
                        "model": ai_config.model,
                    }
                return {
                    "ok": False,
                    "parsed": None,
                    "content": "",
                    "error": f"AI 接口返回 HTTP {resp.status_code}: {snippet}",
                    "model": ai_config.model,
                }
            data = json.loads(raw_body or "{}")
    except requests.Timeout:
        return {
            "ok": False,
            "parsed": None,
            "content": "",
            "error": "调用 AI 接口超时",
            "model": ai_config.model,
        }
    except requests.RequestException as exc:
        return {
            "ok": False,
            "parsed": None,
            "content": "",
            "error": redact_secrets(f"调用 AI 接口失败: {exc}", ai_config.api_key),
            "model": ai_config.model,
        }
    except (ValueError, json.JSONDecodeError):
        return {
            "ok": False,
            "parsed": None,
            "content": "",
            "error": "AI 接口返回体不是合法 JSON",
            "model": ai_config.model,
        }

    try:
        choice0 = data["choices"][0]
        content = choice0["message"]["content"]
        finish_reason = choice0.get("finish_reason")
    except (KeyError, IndexError, TypeError):
        return {
            "ok": False,
            "parsed": None,
            "content": "",
            "error": "AI 返回结构缺少 choices[0].message.content",
            "model": ai_config.model,
            "finish_reason": None,
        }
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    text_out = str(content or "")
    parsed = extract_json_object(text_out, required_keys=required_keys)
    if parsed is None or finish_reason == "length":
        err_msg = (
            "AI 输出被 max_tokens 截断，请增大 max_tokens 或拆分单张子图"
            if finish_reason == "length"
            else "AI 返回内容未能解析出合法 JSON 对象"
        )
        return {
            "ok": False,
            "parsed": None,
            "content": text_out,
            "error": err_msg,
            "model": data.get("model") or ai_config.model,
            "finish_reason": finish_reason,
        }
    return {
        "ok": True,
        "parsed": parsed,
        "content": text_out,
        "error": None,
        "model": data.get("model") or ai_config.model,
        "finish_reason": finish_reason,
    }
