import pytest

from backend.axis_truncation_audit import (
    CONFIRMED_TRUNCATED,
    NOT_TRUNCATED,
    REVIEW,
    audit_axis_truncation,
)


def axis(tick_values=(90, 95, 100), baseline=90, **overrides):
    # Tick records are supplied bottom-to-top; image y decreases toward the top.
    result = {
        "ticks": [
            {"value": value, "coord": coord}
            for value, coord in zip(tick_values, (300, 200, 100))
        ],
        "direction": "increasing_up",
        "scale_type": "linear",
        "unit": "kg",
        "baseline_value": baseline,
    }
    result.update(overrides)
    return result


def test_nonzero_axis_reports_computable_visual_amplification():
    result = audit_axis_truncation(
        axis(),
        [{"label": "treatment", "value": 100}, {"label": "control", "value": 95}],
    )

    assert result["status"] == CONFIRMED_TRUNCATED
    assert result["axis_truncated"] is True
    assert result["axis_start"] == 90
    pair, = result["visual_amplification"]
    assert pair["visible_heights"] == [10, 5]
    assert pair["data_gap_percent"] == pytest.approx(100 / 19)
    assert pair["visible_gap_percent"] == pytest.approx(100)
    assert pair["amplification_factor"] == pytest.approx(19)
    assert pair["computable"] is True
    assert any("放大" in item for item in result["evidence"])
    assert any("不证明欺诈" in item for item in result["limitations"])


def test_zero_start_is_not_truncated_and_shows_no_exaggeration():
    result = audit_axis_truncation(
        axis((0, 50, 100), baseline=0),
        [{"value": 100}, {"value": 95}],
    )

    assert result["status"] == NOT_TRUNCATED
    assert result["axis_truncated"] is False
    pair, = result["visual_amplification"]
    assert pair["amplification_factor"] == pytest.approx(1)


def test_zero_boundary_is_not_mistaken_for_truncation():
    result = audit_axis_truncation(
        axis((0, 1, 2), baseline=0), [{"value": 2}, {"value": 1}]
    )
    assert result["status"] == NOT_TRUNCATED
    assert result["axis_start"] == 0


def test_cross_zero_pair_keeps_axis_result_but_marks_ratio_uncomputable():
    result = audit_axis_truncation(
        axis((-10, 0, 10), baseline=-10), [{"value": 5}, {"value": -5}]
    )
    assert result["status"] == CONFIRMED_TRUNCATED
    pair, = result["visual_amplification"]
    assert pair["computable"] is False
    assert pair["amplification_factor"] is None
    assert pair["reason"]


def test_unclear_direction_returns_review_not_a_truncation_claim():
    result = audit_axis_truncation(
        axis(direction=None), [{"value": 100}, {"value": 95}]
    )
    assert result["status"] == REVIEW
    assert result["axis_truncated"] is None
    assert result["review_reasons"]


def test_missing_unit_and_non_linear_ticks_require_review():
    missing_unit = axis(unit=None)
    nonlinear = axis((90, 94, 100))
    first = audit_axis_truncation(missing_unit, [{"value": 100}, {"value": 95}])
    second = audit_axis_truncation(nonlinear, [{"value": 100}, {"value": 95}])
    assert first["status"] == REVIEW
    assert second["status"] == REVIEW


def test_too_few_ticks_or_unknown_scale_require_review():
    few_ticks = axis(ticks=[{"value": 90, "coord": 300}, {"value": 100, "coord": 100}])
    unknown_scale = axis(scale_type="log")
    bars = [{"value": 100}, {"value": 95}]
    assert audit_axis_truncation(few_ticks, bars)["status"] == REVIEW
    assert audit_axis_truncation(unknown_scale, bars)["status"] == REVIEW


def test_baseline_mismatch_and_unit_mismatch_require_review():
    bars = [{"value": 100}, {"value": 95}]
    mismatch_baseline = audit_axis_truncation(axis(baseline=89), bars)
    mismatch_unit = audit_axis_truncation(
        axis(), [{"value": 100, "unit": "kg"}, {"value": 95, "unit": "g"}]
    )
    assert mismatch_baseline["status"] == REVIEW
    assert mismatch_unit["status"] == REVIEW


def test_equal_values_have_no_defined_amplification_ratio():
    result = audit_axis_truncation(axis(), [{"value": 100}, {"value": 100}])
    pair, = result["visual_amplification"]
    assert result["status"] == CONFIRMED_TRUNCATED
    assert pair["computable"] is False
    assert pair["amplification_factor"] is None
