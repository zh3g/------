"""Unit tests for pie chart payload validation (image geometry and slices)."""
import io
import json

import pytest
from PIL import Image

from backend.general_chart_reader import _validate_pie_payload
from backend.vlm_chart_reader import VLMChartReaderError

WIDTH, HEIGHT = 200, 200


def _payload():
    return {
        "chart_title": "测试饼图",
        "value_name": "占比",
        "value_unit": "%",
        "geometry": {
            "center": {"x": 100, "y": 100},
            "radius": 80,
            "start_angle": 0,
            "direction": "clockwise",
            "angle_convention": "12点钟为0度，顺时针",
        },
        "slices": [
            {"label": "1 gene", "printed_value": 25.0,
             "label_position": {"x": 100, "y": 40},
             "start_angle": 0, "end_angle": 90, "confidence": 0.9},
            {"label": "2 genes", "printed_value": 75.0,
             "label_position": {"x": 100, "y": 160},
             "start_angle": 90, "end_angle": 360, "confidence": None},
        ],
    }


def test_valid_payload_returns_pie_chart():
    chart = _validate_pie_payload(_payload(), WIDTH, HEIGHT, "panel-1")
    assert chart["chart_type"] == "pie"
    assert chart["chart_id"] == "panel-1"
    assert chart["geometry"]["center"] == {"x": 100.0, "y": 100.0}
    assert len(chart["points"]) == 2
    first = chart["points"][0]
    assert first["category"] == "1 gene"
    assert first["value"] == 25.0
    assert first["value_source"] == "printed"
    assert first["status"] == "recognized"
    assert first["slice"] == {"start_angle": 0.0, "end_angle": 90.0}
    assert first["position"] == {"x": 100.0, "y": 40.0}


def test_missing_geometry_rejected():
    payload = _payload()
    del payload["geometry"]
    with pytest.raises(ValueError):
        _validate_pie_payload(payload, WIDTH, HEIGHT, "c")


def test_counterclockwise_rejected():
    payload = _payload()
    payload["geometry"]["direction"] = "counterclockwise"
    with pytest.raises(ValueError):
        _validate_pie_payload(payload, WIDTH, HEIGHT, "c")


def test_duplicate_label_rejected():
    payload = _payload()
    payload["slices"][1]["label"] = "1 gene"
    with pytest.raises(ValueError):
        _validate_pie_payload(payload, WIDTH, HEIGHT, "c")


def test_inverted_angles_rejected():
    payload = _payload()
    payload["slices"][0]["end_angle"] = 10
    payload["slices"][0]["start_angle"] = 90
    with pytest.raises(ValueError):
        _validate_pie_payload(payload, WIDTH, HEIGHT, "c")


def test_label_position_out_of_range_rejected():
    payload = _payload()
    payload["slices"][0]["label_position"]["x"] = 999
    with pytest.raises(ValueError):
        _validate_pie_payload(payload, WIDTH, HEIGHT, "c")


def test_percent_string_value_parsed():
    payload = _payload()
    payload["slices"][0]["printed_value"] = "25.16 %"
    chart = _validate_pie_payload(payload, WIDTH, HEIGHT, "c")
    point = chart["points"][0]
    assert point["value"] == 25.16
    assert point["value_source"] == "printed"
    assert point["status"] == "recognized"


def test_unparseable_value_marks_review():
    payload = _payload()
    payload["slices"][0]["printed_value"] = "未知"
    chart = _validate_pie_payload(payload, WIDTH, HEIGHT, "c")
    point = chart["points"][0]
    assert point["value"] is None
    assert point["status"] == "review"
    assert point["review_reason"]


def test_null_printed_value_marks_review():
    payload = _payload()
    payload["slices"][0]["printed_value"] = None
    chart = _validate_pie_payload(payload, WIDTH, HEIGHT, "c")
    point = chart["points"][0]
    assert point["value"] is None
    assert point["value_source"] == "unknown"
    assert point["status"] == "review"


def test_empty_slices_rejected():
    payload = _payload()
    payload["slices"] = []
    with pytest.raises(ValueError):
        _validate_pie_payload(payload, WIDTH, HEIGHT, "c")


# --- read_pie_chart 自动重试 ---

def _png_bytes():
    image = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(image, format="PNG")
    return image.getvalue()


def _chat_payload():
    return {
        "chart_title": "测试",
        "value_name": "占比",
        "value_unit": "%",
        "geometry": {
            "center": {"x": 50, "y": 50},
            "radius": 40,
            "start_angle": 0,
            "direction": "clockwise",
            "angle_convention": "12点钟为0度，顺时针",
        },
        "slices": [
            {"label": "NA1", "printed_value": 25.0,
             "label_position": {"x": 50, "y": 20},
             "start_angle": 0, "end_angle": 90, "confidence": 0.9},
            {"label": "NA2", "printed_value": 75.0,
             "label_position": {"x": 50, "y": 80},
             "start_angle": 90, "end_angle": 360, "confidence": None},
        ],
    }


def _patch_provider(monkeypatch):
    from backend import general_chart_reader
    monkeypatch.setattr(general_chart_reader.providers, "get_config", lambda _: {"id": "ecloud"})
    monkeypatch.setattr(general_chart_reader.providers, "get_api_key", lambda _: "test-key")
    return general_chart_reader


def test_read_pie_retries_until_valid(monkeypatch):
    reader = _patch_provider(monkeypatch)
    calls = {"n": 0}

    def fake_chat(provider, key, messages, **kwargs):
        calls["n"] += 1
        payload = _chat_payload()
        if calls["n"] < 3:  # 前两次第二个扇区缺标签
            payload["slices"][1]["label"] = ""
        return {"ok": True, "content": json.dumps(payload)}

    monkeypatch.setattr(reader.ai, "chat", fake_chat)
    chart = reader.read_pie_chart(_png_bytes(), chart_id="panel-B")
    assert calls["n"] == 3
    assert len(chart["points"]) == 2
    assert chart["points"][1]["category"] == "NA2"


def test_read_pie_hard_error_not_retried(monkeypatch):
    reader = _patch_provider(monkeypatch)
    calls = {"n": 0}

    def fake_chat(provider, key, messages, **kwargs):
        calls["n"] += 1
        return {"ok": False, "error": "500 boom"}

    monkeypatch.setattr(reader.ai, "chat", fake_chat)
    with pytest.raises(VLMChartReaderError):
        reader.read_pie_chart(_png_bytes(), chart_id="panel-B")
    assert calls["n"] == 1


def test_read_pie_exhausts_retries_raises(monkeypatch):
    reader = _patch_provider(monkeypatch)
    calls = {"n": 0}

    def fake_chat(provider, key, messages, **kwargs):
        calls["n"] += 1
        payload = _chat_payload()
        payload["slices"][1]["label"] = ""
        return {"ok": True, "content": json.dumps(payload)}

    monkeypatch.setattr(reader.ai, "chat", fake_chat)
    with pytest.raises(VLMChartReaderError):
        reader.read_pie_chart(_png_bytes(), chart_id="panel-B")
    assert calls["n"] == 3
