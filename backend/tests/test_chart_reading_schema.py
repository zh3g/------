"""Independent tests for the generic chart-reading schema."""

import math

import pytest

from backend.chart_reading_schema import (
    CHART_TYPES,
    FIELDS,
    ChartReadingValidationError,
    validate_reading,
    validate_readings,
)


def row(**updates):
    data = {
        "chart_id": "Figure 2B",
        "chart_title": "Example chart",
        "chart_type": "bar",
        "category": "Control",
        "series": "Day 1",
        "value": 12.5,
        "value_source": "printed",
        "unit": "%",
        "value_axis_title": "Relative abundance",
        "position": {"x": 0.5, "y": 0.25},
        "axis": {"value_axis": "y", "scale": "linear", "ticks": [
            {"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.5}
        ]},
        "status": "recognized",
        "confidence": 0.93,
        "review_reason": None,
    }
    data.update(updates)
    return data


def test_fixed_fields_and_numeric_normalization():
    normalized = validate_reading(row(value=12))
    assert tuple(normalized) == FIELDS
    assert normalized["value"] == 12.0
    assert normalized["confidence"] == 0.93
    assert normalized["chart_type"] == "bar"
    assert normalized["value_source"] == "printed"
    assert normalized["axis"]["ticks"][1] == {"value": 10.0, "coordinate": 0.5}


def test_value_axis_title_is_exact_separate_evidence_and_null_becomes_unknown():
    item = validate_reading(row(value_axis_title="  Abundance ratio  ", series="Treatment"))
    assert item["value_axis_title"] == "Abundance ratio"
    assert item["series"] == "Treatment"
    assert validate_reading(row(value_axis_title=None))["value_axis_title"] == "未知"
    with pytest.raises(ChartReadingValidationError, match="value_axis_title"):
        validate_reading(row(value_axis_title=17))


def test_all_supported_chart_types():
    assert CHART_TYPES == {"bar", "line", "pie", "bar_line", "scatter"}
    for chart_type in CHART_TYPES:
        assert validate_reading(row(chart_type=chart_type))["chart_type"] == chart_type


@pytest.mark.parametrize("missing", FIELDS)
def test_missing_required_field_is_rejected(missing):
    data = row()
    del data[missing]
    with pytest.raises(ChartReadingValidationError, match="缺少必填字段"):
        validate_reading(data)


@pytest.mark.parametrize("field,value", [
    ("chart_id", 2),
    ("chart_title", 2),
    ("chart_type", "histogram"),
    ("category", 5),
    ("series", None),
    ("value", "twelve"),
    ("value_source", "estimated"),
    ("unit", None),
    ("position", {"x": 2, "y": 0.5}),
    ("axis", {"value_axis": "z", "scale": "linear", "ticks": []}),
    ("status", "matched"),
    ("confidence", "high"),
    ("review_reason", 7),
])
def test_wrong_types_or_enum_values_are_rejected(field, value):
    with pytest.raises(ChartReadingValidationError):
        validate_reading(row(**{field: value}))


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, True])
def test_nonfinite_and_boolean_numeric_values_are_rejected(value):
    with pytest.raises(ChartReadingValidationError):
        validate_reading(row(value=value))


def test_unknown_or_unreadable_value_normalizes_to_none_without_guessing():
    for marker in (None, "未知", "看不清", "unknown"):
        normalized = validate_reading(row(
            value=marker, value_source="unknown",
            status="review",
            confidence=None,
            review_reason="图中标注不可辨认",
        ))
        assert normalized["value"] is None
        assert normalized["status"] == "review"
    with pytest.raises(ChartReadingValidationError, match="printed 必须有直接标注数值"):
        validate_reading(row(value="看不清"))
    geometry_only = validate_reading(row(
        value=None, value_source="unknown", status="recognized", review_reason=None,
    ))
    assert geometry_only["status"] == "recognized"
    with pytest.raises(ChartReadingValidationError, match="review_reason"):
        validate_reading(row(value=None, status="review", review_reason=None))


def test_unknown_category_and_series_require_review_not_inference():
    unknown = validate_reading(row(
        category="未知", series="未知", status="review",
        confidence=0.2, review_reason="横轴及图例均无法辨认",
    ))
    assert unknown["category"] == "未知"
    assert unknown["series"] == "未知"
    normalized = validate_reading(row(series="未知"))
    assert normalized["status"] == "review"
    assert normalized["review_reason"] == "类别或系列无法确认"


def test_untrusted_unhashable_enum_values_are_rejected_cleanly():
    for field, value in (("value_source", []), ("status", [])):
        candidate = row()
        candidate[field] = value
        with pytest.raises(ChartReadingValidationError):
            validate_reading(candidate)
    for axis_field in ("value_axis", "scale"):
        candidate = row()
        candidate["axis"][axis_field] = []
        with pytest.raises(ChartReadingValidationError):
            validate_reading(candidate)


def test_confidence_must_be_finite_and_in_range():
    for confidence in (-0.01, 1.01, math.nan, math.inf):
        with pytest.raises(ChartReadingValidationError, match="confidence"):
            validate_reading(row(confidence=confidence))
    assert validate_reading(row(confidence=None))["confidence"] is None


def test_empty_collection_and_empty_labels_are_rejected():
    with pytest.raises(ChartReadingValidationError, match="不能为空"):
        validate_readings([])
    with pytest.raises(ChartReadingValidationError, match="series 不能为空"):
        validate_reading(row(series="  "))


def test_duplicate_point_key_rejected_but_repeated_dimensions_are_valid():
    rows = [row(category="A", series="S1"), row(category="A", series="S2"),
            row(category="B", series="S1")]
    normalized = validate_readings(rows)
    assert len(normalized) == 3  # categories and series may recur independently
    with pytest.raises(ChartReadingValidationError, match="类别/系列重复"):
        validate_readings(rows + [row(category="A", series="S1", value=13)])


def test_multiple_unresolved_points_with_unknown_labels_are_preserved_for_review():
    unknown = row(category="未知", series="未知", value=None, value_source="unknown",
                  status="review", confidence=None, review_reason="图中标签无法辨认")
    normalized = validate_readings([unknown, {**unknown, "position": {"x": 0.7, "y": 0.3}}])
    assert len(normalized) == 2
    assert all(item["status"] == "review" for item in normalized)


def test_unknown_keys_are_rejected_to_keep_schema_fixed():
    with pytest.raises(ChartReadingValidationError, match="schema未定义字段"):
        validate_reading(row(extra="not part of v1"))
