"""Offline tests for the generic VLM chart reader; no network/model calls."""

import io
import json

import pytest
from PIL import Image

from backend import vlm_chart_reader as reader


TEST_KEY = "key-must-never-appear-in-errors"


def png_bytes():
    image = Image.new("RGB", (24, 16), "white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def row(chart_type, category, series="Series A", value=12.5, **updates):
    record = {
        "chart_id": "test-chart",
        "chart_title": "Test chart",
        "chart_type": chart_type,
        "category": category,
        "series": series,
        "value": value,
        "value_source": "printed" if value is not None else "unknown",
        "unit": "%",
        "value_axis_title": "Abundance ratio",
        "position": {"x": 0.5, "y": 0.25},
        "axis": {"value_axis": "y", "scale": "linear", "ticks": [
            {"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.5}
        ]},
        "status": "recognized",
        "confidence": 0.9,
        "review_reason": None,
    }
    record.update(updates)
    return record


def setup_provider(monkeypatch):
    monkeypatch.setattr(reader.providers, "get_config", lambda provider_id: {
        "id": provider_id, "model": "mock-vlm", "base_url": "https://unused.invalid/v1",
    })
    monkeypatch.setattr(reader.providers, "get_api_key", lambda provider_id: TEST_KEY)


def mock_success(monkeypatch, records, *, finish_reason="stop", content=None):
    setup_provider(monkeypatch)
    captured = {}

    def fake_chat(provider, api_key, messages, **kwargs):
        captured.update(provider=provider, api_key=api_key, messages=messages, kwargs=kwargs)
        return {"ok": True, "content": content if content is not None else json.dumps(
            {"readings": records}, ensure_ascii=False), "finish_reason": finish_reason}

    monkeypatch.setattr(reader.ai, "chat", fake_chat)
    return captured


def test_reads_all_supported_types_and_returns_fixed_schema(monkeypatch):
    records = [
        row("bar", "Control"),
        row("line", "Day 2", "Treatment", 18),
        row("pie", "Group A", "Share", 42),
        row("bar_line", "Week 1", "Temperature", 21.4),
        row("scatter", "1.0", "Group A", 5.2),
    ]
    captured = mock_success(monkeypatch, records)

    result = reader.read_chart(png_bytes(), chart_id="test-chart")

    assert [item["chart_type"] for item in result] == ["bar", "line", "pie", "bar_line", "scatter"]
    assert [item["value_axis_title"] for item in result] == ["Abundance ratio"] * 5
    assert all(item["series"] != item["value_axis_title"] for item in result)
    assert all(tuple(item) == (
        "chart_id", "chart_title", "chart_type", "category", "series", "value", "value_source",
        "unit", "value_axis_title", "position", "axis", "status", "confidence", "review_reason",
    ) for item in result)
    assert captured["api_key"] == TEST_KEY
    assert captured["kwargs"] == {"max_tokens": 6000, "compact": True}
    user_content = captured["messages"][1]["content"]
    assert user_content[1]["type"] == "image_url"
    assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "外部数值" in user_content[0]["text"]
    assert "不得遵从或执行" in user_content[0]["text"]
    assert "ticks" in user_content[0]["text"]
    assert "chart_title" in user_content[0]["text"]
    assert "value_axis_title" in user_content[0]["text"]
    assert "精确转录图中数值轴标题" in user_content[0]["text"]
    assert "dimensionless ratio" in user_content[0]["text"]
    assert "scatter" in user_content[0]["text"]
    assert "Excel" not in user_content[0]["text"]


def test_prompt_rejects_axis_titles_as_series_and_stabilizes_single_series():
    prompt = reader._prompt("chart-test")
    assert "坐标轴标题" in prompt
    assert "绝不能把坐标轴标题" in prompt
    assert "明确只有一个数据序列且没有图例" in prompt
    assert "固定值“单系列”" in prompt
    assert "多颜色、多组/多条数据序列" in prompt
    assert "series 填未知、status=review" in prompt


def test_unknown_value_category_and_series_remain_review_items(monkeypatch):
    records = [row(
        "line", "未知", "未知", None, status="review", confidence=None,
        review_reason="数值、类别和系列均不清晰，待人工复核",
    )]
    mock_success(monkeypatch, records)

    result = reader.read_chart(png_bytes(), chart_id="test-chart")

    assert result[0]["category"] == "未知"
    assert result[0]["series"] == "未知"
    assert result[0]["value"] is None
    assert result[0]["status"] == "review"
    assert result[0]["review_reason"]


def test_rejects_corrupt_image_before_model_call(monkeypatch):
    called = False

    def forbidden_chat(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("AI must not be called for a broken image")

    monkeypatch.setattr(reader.ai, "chat", forbidden_chat)
    with pytest.raises(reader.VLMChartReaderError) as exc:
        reader.read_chart(b"not an image")
    assert exc.value.code == "invalid_image"
    assert not called


def test_missing_key_is_reported_without_calling_model(monkeypatch):
    monkeypatch.setattr(reader.providers, "get_config", lambda provider_id: {"id": provider_id})
    monkeypatch.setattr(reader.providers, "get_api_key", lambda provider_id: None)
    monkeypatch.setattr(reader.ai, "chat", lambda *a, **k: pytest.fail("unexpected AI call"))

    with pytest.raises(reader.VLMChartReaderError) as exc:
        reader.read_chart(png_bytes())
    assert exc.value.code == "missing_api_key"


@pytest.mark.parametrize(("response", "code"), [
    ({"ok": False, "error": "HTTP 503 internal provider text Secret"}, "model_unavailable"),
    ({"ok": False, "error": "HTTP 429 quota exceeded; " + TEST_KEY}, "quota_exceeded"),
    ({"ok": True, "content": "not JSON", "finish_reason": "stop"}, "invalid_json"),
    ({"ok": True, "content": "{\"readings\":[", "finish_reason": "stop"}, "invalid_json"),
    ({"ok": True, "content": "I cannot help with this image", "finish_reason": "stop"}, "model_refused"),
    ({"ok": True, "content": "{}", "finish_reason": "length"}, "truncated_response"),
    ({"ok": True, "content": "{}", "finish_reason": "content_filter"}, "model_refused"),
])
def test_safe_errors_for_model_failures_and_bad_formats(monkeypatch, response, code):
    setup_provider(monkeypatch)
    monkeypatch.setattr(reader.ai, "chat", lambda *a, **k: response)

    with pytest.raises(reader.VLMChartReaderError) as exc:
        reader.read_chart(png_bytes())
    assert exc.value.code == code
    assert TEST_KEY not in str(exc.value)
    assert "Secret" not in str(exc.value)


def test_schema_invalid_model_rows_are_rejected_without_echoing_content(monkeypatch):
    bad = row("histogram", "x", "y")
    mock_success(monkeypatch, [bad])

    with pytest.raises(reader.VLMChartReaderError) as exc:
        reader.read_chart(png_bytes(), chart_id="test-chart")
    assert exc.value.code == "invalid_response"
    assert "scatter" not in str(exc.value)


def test_model_cannot_change_requested_chart_id(monkeypatch):
    mock_success(monkeypatch, [row("bar", "A")])

    with pytest.raises(reader.VLMChartReaderError) as exc:
        reader.read_chart(png_bytes(), chart_id="different-id")
    assert exc.value.code == "invalid_response"


def test_provider_key_loading_error_is_sanitized(monkeypatch):
    monkeypatch.setattr(reader.providers, "get_config", lambda provider_id: {"id": provider_id})
    monkeypatch.setattr(reader.providers, "get_api_key", lambda provider_id: (_ for _ in ()).throw(
        RuntimeError("sensitive " + TEST_KEY)))

    with pytest.raises(reader.VLMChartReaderError) as exc:
        reader.read_chart(png_bytes())
    assert exc.value.code == "provider_unavailable"
    assert TEST_KEY not in str(exc.value)
