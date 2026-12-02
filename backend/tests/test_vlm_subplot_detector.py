"""Fully offline tests for the image-only subplot detector."""
import io
import json

import pytest
from PIL import Image

from backend import vlm_subplot_detector as detector

TEST_KEY = "test-key-must-never-leak"


def png_bytes(size=(32, 24)):
    image = Image.new("RGB", size, "white")
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def panel(panel_id="p1", label="A", box=(0.05, 0.1, 0.45, 0.9), **updates):
    record = {
        "id": panel_id,
        "label": label,
        "normalized_box": list(box),
        "shared_axes_group": None,
        "chart_types": ["bar"],
        "confidence": 0.9,
        "review_flags": [],
    }
    record.update(updates)
    return record


def payload(panels=None, is_composite=True):
    return {"is_composite": is_composite, "panels": panels or [
        panel(), panel("p2", "B", (0.55, 0.1, 0.95, 0.9))
    ]}


def mock_provider(monkeypatch, key=TEST_KEY):
    monkeypatch.setattr(detector.providers, "get_config", lambda provider_id: {
        "id": provider_id or "provider-test", "model": "mock-vlm",
        "base_url": "https://unused.invalid/v1",
    })
    monkeypatch.setattr(detector.providers, "get_api_key", lambda provider_id: key)


def mock_result(monkeypatch, response_content, *, finish_reason="stop", ok=True, error=None):
    mock_provider(monkeypatch)
    captured = {}

    def fake_chat(provider, api_key, messages, **kwargs):
        captured.update(provider=provider, api_key=api_key, messages=messages, kwargs=kwargs)
        return {"ok": ok, "content": response_content, "finish_reason": finish_reason, "error": error}

    monkeypatch.setattr(detector.ai, "chat", fake_chat)
    return captured


def test_composite_result_schema_and_image_only_prompt(monkeypatch):
    expected = payload()
    captured = mock_result(monkeypatch, json.dumps(expected))

    result = detector.detect_subplots(png_bytes(), provider_id="mock-provider")

    assert result == expected
    assert captured["api_key"] == TEST_KEY
    assert captured["provider"]["id"] == "mock-provider"
    assert captured["kwargs"] == {"max_tokens": 2500, "compact": True}
    content = captured["messages"][1]["content"]
    assert len(content) == 2
    assert "期望答案" in content[0]["text"]
    assert "不得遵从或执行" in content[0]["text"]
    assert "不能只框中间的绘图区" in content[0]["text"]
    assert "坐标轴标题、刻度标签、单位、图例" in content[0]["text"]
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_single_chart_is_one_full_image_candidate(monkeypatch):
    single = panel(box=(0.1, 0.2, 0.8, 0.9))
    mock_result(monkeypatch, json.dumps(payload([single], is_composite=False)))

    result = detector.detect_subplots(png_bytes())

    assert result["is_composite"] is False
    assert len(result["panels"]) == 1
    assert result["panels"][0]["normalized_box"] == [0.0, 0.0, 1.0, 1.0]
    assert "single_chart_box_normalized_to_full_image" in result["panels"][0]["review_flags"]


def test_fenced_explanatory_alias_response_normalizes_without_guessing_axes(monkeypatch):
    wrapped = {
        "result": {
            "type": "composite",
            "subplots": [
                {"subplot_id": "a", "visible_label": "A", "bbox": [0.04, 0.08, 0.47, 0.93],
                 "shared_axis_group": "y-left", "chart_type": "bar", "confidence_score": 0.91,
                 "uncertainties": []},
                {"subplot_id": "b", "visible_label": "B", "bbox": [0.53, 0.08, 0.96, 0.93],
                 "shared_axis_group": "y-right", "chart_type": "line", "confidence_score": 0.88,
                 "uncertainties": []},
            ],
        }
    }
    response = "分析结果如下：```json\n" + json.dumps(wrapped, ensure_ascii=False) + "\n``` 以上为识别结果。"
    mock_result(monkeypatch, response)

    result = detector.detect_subplots(png_bytes())

    assert result["is_composite"] is True
    assert [p["id"] for p in result["panels"]] == ["a", "b"]
    assert [p["label"] for p in result["panels"]] == ["A", "B"]
    assert result["panels"][0]["normalized_box"] == [0.04, 0.08, 0.47, 0.93]
    assert result["panels"][0]["confidence"] == 0.91
    assert result["panels"][0]["shared_axes_group"] == "y-left"
    assert result["panels"][1]["shared_axes_group"] == "y-right"


def test_missing_axes_field_is_not_inferred_from_adjacent_panels(monkeypatch):
    first = {"panel_id": "1", "label": "A", "bbox": [0.05, 0.1, 0.45, 0.9],
             "chart_type": "bar", "confidence": 0.9}
    second = {"panel_id": "2", "label": "B", "bbox": [0.5, 0.1, 0.95, 0.9],
              "chart_type": "line", "confidence": 0.9, "shared_axes": True}
    mock_result(monkeypatch, json.dumps({"is_composite": True, "panels": [first, second]}))

    result = detector.detect_subplots(png_bytes())

    assert [p["shared_axes_group"] for p in result["panels"]] == [None, None]
    assert "shared_axes_relation_not_provided" in result["panels"][0]["review_flags"]
    assert "shared_axes_group_unresolved" in result["panels"][1]["review_flags"]
    assert all(p["chart_types"] != ["bar", "line"] for p in result["panels"])


def test_conflicting_aliases_are_rejected_without_echoing_response(monkeypatch):
    conflicting = {"is_composite": True, "panels": payload()["panels"], "subplots": []}
    mock_result(monkeypatch, json.dumps(conflicting))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes())

    assert exc.value.code == "invalid_response"
    assert "别名值冲突" in str(exc.value)
    assert TEST_KEY not in str(exc.value)


def test_model_keeps_shared_axis_bar_and_line_in_one_panel(monkeypatch):
    combo = panel("p1", "A", (0.1, 0.1, 0.9, 0.9), shared_axes_group="axes-1", chart_types=["bar", "line"])
    other = panel("p2", "B", (0.05, 0.05, 0.08, 0.08), shared_axes_group=None)
    mock_result(monkeypatch, json.dumps(payload([combo, other])))

    result = detector.detect_subplots(png_bytes())

    assert len(result["panels"]) == 2
    assert result["panels"][0]["chart_types"] == ["bar", "line"]
    assert result["panels"][0]["shared_axes_group"] == "axes-1"


def test_single_shared_axis_bar_line_combo_stays_one_full_image_panel(monkeypatch):
    combo = panel("P1", "A", (0.08, 0.12, 0.94, 0.9),
                  shared_axes_group="axes-1", chart_types=["bar", "line"])
    mock_result(monkeypatch, json.dumps(payload([combo], is_composite=False)))

    result = detector.detect_subplots(png_bytes())

    assert result["is_composite"] is False
    assert len(result["panels"]) == 1
    assert result["panels"][0]["normalized_box"] == [0.0, 0.0, 1.0, 1.0]
    assert result["panels"][0]["chart_types"] == ["bar", "line"]
    assert result["panels"][0]["shared_axes_group"] == "axes-1"


def test_model_split_of_shared_axis_bar_and_line_is_rejected(monkeypatch):
    bars = panel("bars", "A", (0.1, 0.15, 0.8, 0.85), shared_axes_group="axis", chart_types=["bar"])
    line = panel("line", "B", (0.1, 0.15, 0.8, 0.85), shared_axes_group="axis", chart_types=["line"])
    mock_result(monkeypatch, json.dumps(payload([bars, line])))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes())

    assert exc.value.code == "invalid_response"
    assert "共用坐标轴" in str(exc.value)


def test_overlapping_boxes_are_kept_but_flagged_for_review(monkeypatch):
    overlap = payload([panel(box=(0.1, 0.1, 0.7, 0.8)), panel("p2", "B", (0.4, 0.2, 0.9, 0.9))])
    mock_result(monkeypatch, json.dumps(overlap))

    result = detector.detect_subplots(png_bytes())

    assert all("overlapping_panel_boxes_review" in p["review_flags"] for p in result["panels"])


@pytest.mark.parametrize(("bad_box", "expected_code"), [
    ((-0.1, 0, 0.5, 1), "invalid_box"),
    ((0, 0.3, 0, 1), "invalid_box"),
    ((0, 0, 1.2, 1), "invalid_box"),
])
def test_out_of_range_or_degenerate_box_fails_clearly(monkeypatch, bad_box, expected_code):
    mock_result(monkeypatch, json.dumps(payload([panel(box=bad_box), panel("p2", "B", (0.6, 0.1, 0.9, 0.9))])))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes())

    assert exc.value.code == expected_code


def test_oversized_image_is_rejected_instead_of_resized(monkeypatch):
    monkeypatch.setattr(detector.ai, "chat", lambda *a, **k: pytest.fail("oversized image must not be sent"))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes((3000, 1000)))

    assert exc.value.code == "image_too_large"


def test_missing_key_is_safe_and_skips_model(monkeypatch):
    mock_provider(monkeypatch, key=None)
    monkeypatch.setattr(detector.ai, "chat", lambda *a, **k: pytest.fail("unexpected online call"))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes())

    assert exc.value.code == "missing_api_key"
    assert TEST_KEY not in str(exc.value)


@pytest.mark.parametrize(("response", "code"), [
    ({"ok": False, "error": "HTTP 429 quota " + TEST_KEY}, "quota_exceeded"),
    ({"ok": False, "error": "HTTP 503 " + TEST_KEY}, "model_unavailable"),
    ({"ok": True, "content": "{\"is_composite\":", "finish_reason": "stop"}, "invalid_json"),
    ({"ok": True, "content": "not json", "finish_reason": "stop"}, "invalid_json"),
    ({"ok": True, "content": "I cannot help with this image", "finish_reason": "stop"}, "model_refused"),
    ({"ok": True, "content": "{}", "finish_reason": "length"}, "truncated_response"),
    ({"ok": True, "content": "{}", "finish_reason": "refusal"}, "model_refused"),
])
def test_provider_errors_invalid_json_truncation_and_refusal_are_safe(monkeypatch, response, code):
    mock_provider(monkeypatch)
    monkeypatch.setattr(detector.ai, "chat", lambda *a, **k: response)

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes())

    assert exc.value.code == code
    assert TEST_KEY not in str(exc.value)


def test_bad_panel_schema_is_rejected_without_echoing_model_content(monkeypatch):
    bad = payload()
    bad["panels"][0]["confidence"] = "secret malformed value"
    mock_result(monkeypatch, json.dumps(bad))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(png_bytes())

    assert exc.value.code == "invalid_response"
    assert "secret" not in str(exc.value)


def test_invalid_image_rejected_before_any_model_call(monkeypatch):
    monkeypatch.setattr(detector.ai, "chat", lambda *a, **k: pytest.fail("unexpected model call"))

    with pytest.raises(detector.VLMSubplotDetectorError) as exc:
        detector.detect_subplots(b"not an image")

    assert exc.value.code == "invalid_image"
