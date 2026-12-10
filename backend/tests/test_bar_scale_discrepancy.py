import copy

import pytest

from backend.chart_diagnostics import bar_scale_discrepancy


def panel_f():
    rows = []
    for i, (label, reading, mean, median) in enumerate([
        ("+/+ sham", .0878866700776149, 1, .9369), ("-/- sham", .0661142990428554, .7676, .7305),
        ("+/+ I/R", .498451341117593, 5.147, 4.356), ("-/- I/R", .202969282492323, 2.164, 1.838)
    ], 18):
        rows.append(dict(chart_category=label, chart_series_original="单系列", chart_id="F",
                         chart_read_status="recognized", status="ready", series_match_basis="single_series_structure",
                         chart_unit="U/mL", unit="U/mL", chart_value=reading, chart_value_source="estimated",
                         chart_axis=dict(axis_id="main", scale="linear", value_axis="y", image_height=898,
                                         ticks=[dict(value=v, coordinate=y) for v, y in [
                                             (1.5, .1971047), (1, .3786192), (.5, .5567929), (0, .7344098)]]),
                         comparison_status="review", source_alternatives=[
                             dict(statistic="mean", value=mean, source_sheet="Sheet1", source_cell=f"D{i}"),
                             dict(statistic="median", value=median, source_sheet="Sheet1", source_cell=f"F{i}")]))
    return rows


def test_two_statistics_for_panel_f_report_actual_factors_and_unique_control():
    rows = panel_f()
    previous = copy.deepcopy(rows)
    result = bar_scale_discrepancy(rows)
    assert rows == previous
    assert result["groups"] == 4 and result["direction"] == "source_larger"
    assert result["reference"] == dict(label="+/+ sham", cell="Sheet1!D18", statistic="mean")
    assert [r["statistic"] for r in result["ranges"]] == ["mean", "median"]
    assert [(round(r["min"], 2), round(r["max"], 2)) for r in result["ranges"]] == [(10.33, 11.61), (8.74, 11.05)]
    rows[0]["chart_category"] = "Treatment A"
    assert bar_scale_discrepancy(rows)["reference"] is None


def test_singles_and_larger_chart_values_reverse_the_reported_ratio():
    rows = panel_f()[:3]
    for i, row in enumerate(rows, 1):
        row.pop("source_alternatives")
        row.update(chart_id="yield", chart_category=f"sample {i}", chart_value=.2*i, value=.02*i,
                   source_cell=f"B{i}", source_sheet="yield", comparison_status="different",
                   unit="mg", chart_unit="mg")
    result = bar_scale_discrepancy(rows)
    assert result["direction"] == "chart_larger" and result["reference"] is None
    assert result["ranges"][0]["statistic"] == "value"
    assert result["ranges"][0]["min"] == pytest.approx(10)
    assert result["ranges"][0]["max"] == pytest.approx(10)
    rows[1]["tolerance"] = dict(absolute_limit=.3)
    assert bar_scale_discrepancy(rows) is None


@pytest.mark.parametrize("change", [
    lambda r: r.pop("chart_value"), lambda r: r.update(chart_value=0), lambda r: r.update(chart_value=.0002),
    lambda r: r.update(chart_value=-r["chart_value"]), lambda r: r.update(chart_category="+/+ sham"),
    lambda r: r.update(chart_unit="g"), lambda r: r["chart_axis"].update(axis_id="other"),
    lambda r: r["chart_axis"].update(scale="log"), lambda r: r.update(chart_read_status="review"),
    lambda r: r.update(comparison_status="not_read"), lambda r: r["chart_axis"].update(ticks=[]),
    lambda r: r["source_alternatives"][0].update(value=.066), lambda r: r["source_alternatives"][1].update(value=20),
    lambda r: r["source_alternatives"][0].update(source_cell="D18"), lambda r: r.update(chart_axis=[]),
])
def test_incomplete_incompatible_or_inconsistent_rows_have_no_common_factor(change):
    rows = panel_f()
    change(rows[1])
    assert bar_scale_discrepancy(rows) is None


def test_minimum_group_count_and_invalid_inputs():
    assert bar_scale_discrepancy(panel_f()[:2]) is None
    assert bar_scale_discrepancy({}) is None
    assert bar_scale_discrepancy([[], {}, None]) is None
