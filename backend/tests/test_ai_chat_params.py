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
