"""Focused tests for numeric, evidence-backed two-series swap auditing."""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend.group_swap_audit import audit_group_swap  # noqa: E402


def make_points(values_by_series, *, categories=("A", "B", "C"), unit="mg", status="ok"):
    return [
        {"category": category, "series": series, "value": values, "unit": unit, "status": status}
        for series, values in values_by_series.items()
        for category, values in zip(categories, values)
    ]


def audit(chart_points, excel_points, **kwargs):
    return audit_group_swap(
        chart_points, excel_points,
        {"blue": "Treatment", "orange": "Control"},
        swapped_series=("blue", "orange"), **kwargs,
    )


def test_numeric_reciprocal_swap_supported_across_categories_is_suspect():
    # No assumption that treatment is larger: chart series values simply match
    # the opposite Excel series at all three categories.
    excel = make_points({"Treatment": [20, 30, 40], "Control": [10, 15, 25]})
    chart = make_points({"blue": [10, 15, 25], "orange": [20, 30, 40]})
    result = audit(chart, excel)

    assert result["status"] == "suspect"
    assert (result["original"]["hits"], result["original"]["denominator"]) == (0, 6)
    assert (result["swapped"]["hits"], result["swapped"]["denominator"]) == (6, 6)
    assert result["swapped"]["support_categories"] == ["A", "B", "C"]
    assert "0/6" in result["reason"] and "6/6" in result["reason"]
    assert len(result["evidence"]) == 6
    assert all("absolute_error" in item["swapped"] for item in result["evidence"])


def test_aligned_mapping_is_no_issue_and_does_not_use_group_direction():
    excel = make_points({"Treatment": [10, 12, 9], "Control": [30, 28, 35]})
    chart = make_points({"blue": [10, 12, 9], "orange": [30, 28, 35]})
    result = audit(chart, excel)
    assert result["status"] == "no_issue"
    assert result["original"]["hits"] == 6
    assert result["swapped"]["hits"] == 0


def test_close_values_cannot_be_called_a_swap_even_if_both_match():
    excel = make_points({"Treatment": [10, 10.1, 9.9], "Control": [10.1, 10, 9.95]})
    chart = make_points({"blue": [10.05, 10.02, 9.92], "orange": [10.02, 10.04, 9.94]})
    result = audit(chart, excel)
    assert result["status"] == "review"
    assert result["original"]["hits"] == result["swapped"]["hits"]
    assert "无差异" in result["reason"] or "需人工复核" in result["reason"]


def test_no_material_improvement_is_not_suspect():
    excel = make_points({"Treatment": [10, 20, 30], "Control": [10.2, 20.2, 30.2]})
    chart = make_points({"blue": [10, 20, 30], "orange": [10.1, 20.1, 30.1]})
    result = audit(chart, excel)
    assert result["status"] != "suspect"
    assert result["original"]["hits"] == result["swapped"]["hits"]


def test_fewer_than_three_categories_requires_review():
    excel = make_points({"Treatment": [20, 30], "Control": [10, 15]}, categories=("A", "B"))
    chart = make_points({"blue": [10, 15], "orange": [20, 30]}, categories=("A", "B"))
    result = audit(chart, excel)
    assert result["status"] == "review"
    assert "少于3个" in result["reason"]


def test_missing_or_pending_point_requires_review_not_swap():
    excel = make_points({"Treatment": [20, 30, 40], "Control": [10, 15, 25]})
    chart = make_points({"blue": [10, 15, 25], "orange": [20, 30, 40]})
    chart = [point for point in chart if not (point["category"] == "B" and point["series"] == "blue")]
    result = audit(chart, excel)
    assert result["status"] == "review"
    assert "复核" in result["reason"]

    pending = make_points({"blue": [10, 15, 25], "orange": [20, 30, 40]})
    pending[0]["status"] = "review"
    result = audit(pending, excel)
    assert result["status"] == "review"


def test_different_units_require_review():
    excel = make_points({"Treatment": [20, 30, 40], "Control": [10, 15, 25]}, unit="mg")
    chart = make_points({"blue": [10, 15, 25], "orange": [20, 30, 40]}, unit="g")
    result = audit(chart, excel)
    assert result["status"] == "review"
    assert "单位不一致" in result["reason"]


def test_duplicate_or_non_bijective_mapping_is_ambiguous():
    chart = make_points({"blue": [10, 20, 30], "orange": [20, 30, 40]})
    excel = make_points({"Treatment": [10, 20, 30], "Control": [20, 30, 40]})
    result = audit_group_swap(chart, excel, {"blue": "Treatment", "orange": "Treatment"},
                              swapped_series=("blue", "orange"))
    assert result["status"] == "review"
    assert "一一对应" in result["reason"]

    result = audit(chart, excel, category_mapping={"A": "X", "B": "X", "C": "Z"})
    assert result["status"] == "review"
    assert "类别映射" in result["reason"]


def test_relative_five_percent_boundary_is_inclusive():
    excel = make_points({"Treatment": [100, 200, 300], "Control": [50, 100, 150]})
    chart = make_points({"blue": [105, 210, 315], "orange": [52.5, 105, 157.5]})
    result = audit(chart, excel)
    assert result["original"]["hits"] == 6
    assert result["status"] == "no_issue"


def test_near_zero_uses_absolute_tolerance_in_same_declared_unit():
    excel = make_points({"Treatment": [0, 0.005, 1], "Control": [0.004, 0, 2]})
    chart = make_points({"blue": [0.009, 0.014, 1.04], "orange": [0.013, 0.009, 2.08]})
    result = audit(chart, excel, near_zero_tolerance=0.01)
    # First four are within 0.01 absolute tolerance; last two are within 5%.
    assert result["original"]["hits"] == 6
    assert result["status"] == "no_issue"
    zero_point = next(point for point in result["original"]["points"]
                      if point["expected"] == 0)
    assert zero_point["near_zero_rule"] is True
    assert zero_point["relative_error"] is None


def test_invalid_nonfinite_values_and_text_only_legacy_call_fail_closed():
    excel = make_points({"Treatment": [20, 30, 40], "Control": [10, 15, 25]})
    chart = make_points({"blue": [10, 15, 25], "orange": [20, 30, 40]})
    chart[0]["value"] = float("nan")
    result = audit(chart, excel)
    assert result["status"] == "review"
    assert "有限值" in result["reason"]

    # The former text-only interface is intentionally removed because it
    # cannot provide the numeric evidence required for this decision.
    import pytest
    with pytest.raises(TypeError):
        audit_group_swap({"实验组": "图例实验组"}, {"实验组": "处理组"}, {"实验组": "实验组"})
