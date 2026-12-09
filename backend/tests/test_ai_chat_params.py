"""Regression tests for opt-in OpenAI-compatible request parameters."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import ai  # noqa: E402


class FakeResponse:
    status_code = 200

    def iter_content(self, chunk_size):
        yield json.dumps({"choices": [{"message": {"content": "{}"},
                                     "finish_reason": "stop"}]}).encode()


class FakeSession:
    def __init__(self, captured):
        self.captured = captured
        self.trust_env = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, **kwargs):
        self.captured.update(kwargs)
        return FakeResponse()


def _chat_payload(**options):
    captured = {}
    provider = {"id": "ecloud", "model": "deepseek-v4.1-flash",
                "base_url": "https://example.invalid/v1"}
    with mock.patch.object(ai.netguard, "validate_request_url"), \
         mock.patch.object(ai.requests, "Session", side_effect=lambda: FakeSession(captured)):
        result = ai.chat(provider, "test-key", [{"role": "user", "content": "hello"}],
                         max_tokens=321, **options)
    assert result["ok"] is True
    return captured["json"]


def test_default_chat_payload_is_unchanged():
    assert _chat_payload() == {
        "model": "deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0,
        "max_tokens": 321,
        "stream": False,
    }


def test_local_entry_loads_profile_without_changing_ecloud(monkeypatch, tmp_path):
    import run_local
    from backend import config, providers
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(providers, "_local_config", None)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "providers.sqlite3")
    providers.db.init_db()
    for name in ("AI_KEY", "API_KEY", "BASE_URL", "MODEL", "VLM_API_KEY", "VLM_BASE_URL", "VLM_MODEL"):
        monkeypatch.delenv("CHARTAUDIT_" + name, raising=False)
    (tmp_path / ".env.local").write_text("CHARTAUDIT_API_KEY=test-local\nCHARTAUDIT_VLM_MODEL=vision\n"
                                        "CHARTAUDIT_BASE_URL=https://example.invalid/v1\n", encoding="utf8")
    assert providers.get_config(None)["id"] == "ecloud"
    assert not providers.get_config("ecloud")["has_key"]
    run_local.load_model_key()
    provider = providers.get_config(None)
    assert provider["model"] == "vision" and provider["base_url"] == "https://example.invalid/v1"
    assert providers.get_api_key(provider["id"]) == "test-local"
    assert not providers.get_config("ecloud")["has_key"]
    assert "test-local" not in str(providers.list_public())


def test_local_deepseek_profile_disables_thinking_for_compact_json():
    captured = {}
    provider = {"id": "local-env", "model": "deepseek-v4.1-flash",
                "base_url": "https://example.invalid/v1"}
    with mock.patch.object(ai.netguard, "validate_request_url"), \
         mock.patch.object(ai.requests, "Session", side_effect=lambda: FakeSession(captured)):
        result = ai.chat(provider, "test-key", [{"role": "user", "content": "json"}],
                         max_tokens=321, compact=True)
    assert result["ok"] is True
    assert captured["json"]["thinking"] == {"type": "disabled"}


def test_explicit_thinking_and_json_mode_are_added_only_when_requested():
    assert _chat_payload(thinking={"type": "disabled"},
                         response_format={"type": "json_object"}) == {
        "model": "deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0,
        "max_tokens": 321,
        "stream": False,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }
