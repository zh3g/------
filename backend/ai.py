"""Minimal OpenAI-compatible Chat Completions client used for the AI fallback.

Only called when the program path is ambiguous and the operator supplied a key.
No key is ever logged; failures are returned as short, non-sensitive reasons.
"""

from __future__ import annotations

import base64
import json
import os
import re
import requests

from . import config, netguard

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class AIError(RuntimeError):
    pass


def _endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _redact(text, api_key):
    out = str(text or "")
    if api_key:
        out = out.replace(api_key, "***")
    out = re.sub(r"sk-[A-Za-z0-9_\\-]{8,}", "sk-***", out)
    return out[:500]


def chat(provider, api_key, messages, max_tokens=900, timeout=None, *, compact=False,
         thinking=None, response_format=None):
    """Send one chat completion request. Returns {ok, content, error, model}."""
    if provider.get("id") == "codex-session":
        from .codex_session import complete
        return complete(messages, timeout=max(timeout or 0, 240))
    model = provider.get("model")
    if not api_key:
        return {"ok": False, "content": "", "error": "未配置 API Key", "model": model}
    url = _endpoint(provider["base_url"])
    try:
        netguard.validate_request_url(url)
    except netguard.UnsafeURLError as exc:
        return {"ok": False, "content": "",
                "error": "供应商地址被安全策略拒绝: %s" % exc, "model": model}
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    # Compact structured extraction must not spend the token budget on hidden
    # reasoning. Apply the same protocol to a local profile pointed at a
    # DeepSeek-compatible endpoint; unrelated OpenAI-compatible providers keep
    # their original payload and can still opt in through `thinking`.
    compact_provider = provider.get("id") == config.ECLOUD_PROVIDER_ID
    compact_model = str(provider.get("model") or "").strip().lower().startswith("deepseek")
    if compact and (compact_provider or compact_model):
        payload["thinking"] = {"type": "disabled"}
    if thinking is not None:
        payload["thinking"] = thinking
    if response_format is not None:
        payload["response_format"] = response_format
    read_timeout = timeout or config.AI_READ_TIMEOUT
    try:
        with requests.Session() as session:
            session.trust_env = os.getenv("CHARTAUDIT_TRUST_ENV_PROXY") == "1"
            resp = session.post(
                url,
                json=payload,
                headers={
                    "Authorization": "Bearer " + api_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=(config.AI_CONNECT_TIMEOUT, read_timeout),
                allow_redirects=False,
                stream=True,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                return {"ok": False, "content": "",
                        "error": "供应商响应了重定向，已拒绝跟随", "model": model}
            chunks, total = [], 0
            for chunk in resp.iter_content(8192):
                total += len(chunk)
                if total > _MAX_RESPONSE_BYTES:
                    return {"ok": False, "content": "", "error": "供应商响应过大，已中断",
                            "model": model}
                chunks.append(chunk)
            body = b"".join(chunks)
            if resp.status_code >= 400:
                snippet = _redact(body.decode("utf-8", "replace"), api_key)
                return {"ok": False, "content": "",
                        "error": "供应商返回 HTTP %s: %s" % (resp.status_code, snippet),
                        "model": model}
            data = json.loads(body.decode("utf-8", "replace") or "{}")
    except requests.Timeout:
        return {"ok": False, "content": "", "error": "调用 AI 超时", "model": model}
    except requests.RequestException as exc:
        return {"ok": False, "content": "",
                "error": _redact("调用 AI 失败: " + exc.__class__.__name__, api_key),
                "model": model}
    except (ValueError, json.JSONDecodeError):
        return {"ok": False, "content": "", "error": "AI 返回内容不是合法 JSON",
                "model": model}

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return {"ok": False, "content": "", "error": "AI 返回结构无法解析", "model": model}
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return {"ok": True, "content": str(content or ""), "error": None,
            "model": data.get("model") or model,
            "finish_reason": data["choices"][0].get("finish_reason")}


def unsupported_parameter(error, parameter):
    text = str(error or "").casefold()
    return parameter in text and any(marker in text for marker in (
        "unsupported", "not support", "unknown parameter", "unrecognized",
        "invalid parameter", "extra_forbidden", "not permitted",
    ))


def structure_chat(provider, key, messages, max_tokens):
    options = {"thinking": {"type": "disabled"}} if provider["id"] == config.ECLOUD_PROVIDER_ID else {}
    response = chat(provider, key, messages, max_tokens=max_tokens,
                    response_format={"type": "json_object"}, **options)
    if not response.get("ok") and (
        unsupported_parameter(response.get("error"), "response_format") or
        (not options and unsupported_parameter(response.get("error"), "thinking"))
    ):
        response = chat(provider, key, messages, max_tokens=max_tokens, **options)
    return response


def model_object(text):
    """Decode one JSON object, permitting model prose and Markdown fences."""
    if not isinstance(text, str):
        raise ValueError("缺少模型 JSON")
    start = text.find("{")
    if start < 0 or text[:start].rstrip().endswith("["):
        raise ValueError("模型未返回 JSON 对象")
    obj, end = json.JSONDecoder().raw_decode(text, start)
    if "{" in text[end:] or "}" in text[end:]:
        raise ValueError("模型返回多个或不完整 JSON 对象")
    return obj


def extract_json(text):
    if not text:
        return None
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            parsed, _ = decoder.raw_decode(text[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and any(k in parsed for k in ("choice", "reason", "evidence", "candidates")): 
            return parsed
    return None

def image_part(png_bytes):
    return {
        "type": "image_url",
        "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        },
    }
