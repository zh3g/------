"""Unit tests for pie chart payload validation (image geometry and slices)."""
import pytest

from backend.general_chart_reader import _validate_pie_payload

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
