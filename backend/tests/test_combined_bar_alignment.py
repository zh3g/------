"""A shaded six-bar panel with the crop geometry and model hints reported for 642752."""
import io
from copy import deepcopy

import numpy as np
import pytest
from openpyxl import Workbook
from PIL import Image

from backend import chart_upload, cwh_integration, workbook_candidates
from backend.cwh_reader import chart_reader


CATEGORIES = ["AON/LV", "AON/AAR", "AAR/LV"]
SERIES = ["SCoR2+/+", "SCoR2-/-"]
VALUES = [20.1, 8.1, 50.1, 14.1, 44.1, 38.1]
CENTERS = [101, 132, 190, 221, 279, 310]
Y_HINTS = [.69, .78, .50, .73, .54, .55]
X_HINTS = [.27, .36, .53, .61, .78, .87]


def padded_panel():
    gray = np.full((520, 352), 255, dtype=np.uint8)
    gray[82:319, 62:64] = 0
    gray[317:319, 62:334] = 0
    for y in (83, 130, 177, 224, 270, 317):
        gray[y:y+2, 55:64] = 0
    for x, value in zip(CENTERS, VALUES):
        first_row = round(317.5 - 234 * value / 100 + .5)
        gray[first_row:317, x-10:x+11] = 70
    gray[457:460, 39:52] = 0  # fragment of the following panel
    out = io.BytesIO()
    Image.fromarray(gray).save(out, format="PNG")
    return out.getvalue()


def model_ticks():
    return [{"value": value, "y_ratio": ratio} for value, ratio in
            zip(range(100, -1, -20), [.17, .30, .43, .56, .69, .82])]


def test_six_composite_labels_across_image_csv_workbook_and_diagnostics():
    points = [dict(category=CATEGORIES[i//2], series=SERIES[i%2], value_source="axis_position",
                   position_x_ratio=x, position_y_ratio=y, review_status="ok", confidence="high")
              for i, (x, y) in enumerate(zip(X_HINTS, Y_HINTS))]
    obs = dict(chart_type="grouped_bar", y_axis=dict(scale="linear", ticks=model_ticks()),
               y_unit="%", points=points)
    chart_rows, _, refined = cwh_integration.read_observation(padded_panel(), "B", obs)
    info = refined["cv_refinement"]
    assert (info["ticks_refined"], info["points_refined"], info["points_skipped"]) == (6, 6, 0)
    ticks = refined["y_axis"]["ticks"]
    assert [t["vlm_y_ratio"] for t in ticks] == [t["y_ratio"] for t in model_ticks()]
    assert [t["y_ratio"] * 520 for t in ticks] == pytest.approx([83.5, 130.5, 177.5, 224.5, 270.5, 317.5], abs=1)
    assert all(p["review_status"] == "ok" for p in points)
    assert all(r["status"] == "recognized" for r in chart_rows)
    assert [p["vlm_position_x_ratio"] for p in points] == X_HINTS
    assert [r["position"]["x"] * 352 for r in chart_rows] == pytest.approx(CENTERS, abs=.1)
    assert [r["chart_value"] for r in chart_rows] == pytest.approx(VALUES, rel=.02)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sheet1"
    sheet.append([None, None, "Group", "Value"])
    for point, value in zip(points, VALUES):
        sheet.append([None, None, f"{point['category']} {point['series']}", value])
    out = io.BytesIO()
    workbook.save(out)
    workbook.close()
    blob = out.getvalue()
    rule = dict(sheet="Sheet1", header_row=1, data_start_row=2, data_end_row=7,
                category_col="C", value_col="D", unit="%", reason="")
    result = chart_upload._complete_workbook({"chart_types": ["bar"]}, chart_rows, blob, rule,
                                             workbook_candidates.inspect_workbook(blob), None, "用户确认候选")
    metric = result["metric"]
    assert (metric["state"], metric["numerator"], metric["denominator"]) == ("complete", 6, 6)
    assert len(result["comparison"]) == 6
    cells = {}
    for i, row in enumerate(result["comparison"]):
        category, series = CATEGORIES[i//2], SERIES[i%2]
        assert row["category"] == f"{category} {series}" and row["series"] == ""
        assert (row["chart_category"], row["chart_series_original"]) == (category, series)
        assert row["series_match_basis"] == "combined_category_series" and "1 对 1" in row["series_match_evidence"]
        assert row["comparison_status"] == "matched"
        delta = abs(chart_rows[i]["chart_value"] - VALUES[i])
        assert (row["absolute_error"], row["relative_error"]) == (round(delta, 4), round(delta / VALUES[i], 6))
        cells[category, series] = f"D{i+2}"
    swap = result["diagnostics"]["group_swap"]
    assert swap["status"] == "no_issue"
    evidence = swap["pairs"][0]["evidence"]
    assert len(evidence) == 6
    for item in evidence:
        assert item["source_sheet"] == "Sheet1"
        assert item["source_cell"] == cells[item["category"], item["original"]["excel_series"]]
    axis = result["diagnostics"]["axis_truncation"]
    assert axis["status"] == "not_truncated"
    assert [pair["source_cells"] for pair in axis["visual_amplification"]] == [
        ["D2", "D3"], ["D4", "D5"], ["D6", "D7"]]


def compare(labels, chart_keys, **rule):
    sources = [dict(category=name, series="", value=5, unit="%", status="ready") for name in labels]
    readings = [dict(category=c, series=s, chart_type="bar", chart_value=5, unit="%", image_unit="%",
                     status="recognized", value_source="printed") for c, s in chart_keys]
    result, _ = chart_upload._compare_rows(readings, sources, {"unit": "%", **rule}, True)
    return result[:len(labels)]


def test_combined_matching_requires_unique_keys_and_keeps_polarity():
    assert compare(["AON/LV SCoR2+/+"], [("AON/LV", "SCoR2-/-")])[0]["comparison_status"] == "not_read"
    row, = compare(["ABC"], [("A", "BC"), ("AB", "C")])
    assert row["comparison_status"] == "review" and row["absolute_error"] is None
    rows = compare(["A X", "AX", "B X"], [("A", "X"), ("B", "X")])
    assert all(row["absolute_error"] is None for row in rows)


def test_reverse_order_is_only_used_when_forward_matches_nothing():
    readings = [("A", "X"), ("B", "Y")]
    assert all(row["series_match_basis"] == "combined_category_series"
               for row in compare(["X A", "Y B"], readings))
    assert [r["comparison_status"] for r in compare(["A X", "Y B"], readings)] == ["matched", "not_read"]


@pytest.mark.parametrize("rule", [
    {"groups": [{"category": "A X", "series": ""}]}, {"category_aliases": {"AX": "A X"}},
    {"series_aliases": {"X": "treated"}}, {"series_col": "B"}, {"value_cols": ["D"]},
])
def test_explicit_source_structure_disables_combined_fallback(rule):
    assert compare(["A X"], [("A", "X")], **rule)[0]["absolute_error"] is None


@pytest.mark.parametrize("key", [("未知", "Y"), ("B", "单系列"), ("B", "")])
def test_missing_image_labels_disable_combined_fallback(key):
    assert compare(["A X"], [("A", "X"), key])[0]["absolute_error"] is None


@pytest.mark.parametrize(("hint_x", "center", "delta_y"), [
    (.20, 58, 0),       # close to the hint, but left of the detected spine
    (.30, 160, 0),      # inside this plot but too far from the hint
    (.30, 110, .09),    # plausible center of a rejected bar top
])
def test_uncorroborated_centers_leave_image_x_unchanged(tmp_path, monkeypatch, hint_x, center, delta_y):
    path = tmp_path / "panel.png"
    path.write_bytes(padded_panel())
    point = dict(category="A", series="B", value_source="axis_position",
                 position_x_ratio=hint_x, position_y_ratio=.5, review_status="ok")
    observation = dict(chart_type="bar", y_axis=dict(scale="linear", ticks=model_ticks()), points=[point])
    monkeypatch.setattr(chart_reader, "_detect_bar_top_and_center",
                        lambda img, x, baseline, y, axis_top, neighbors: (y + delta_y * img.shape[0], center))
    info = chart_reader.refine_bar_y_ratios_with_cv(path, observation)
    assert info["points_refined"] == (0 if delta_y else 1)
    assert point["position_x_ratio"] == hint_x and "vlm_position_x_ratio" not in point


@pytest.mark.parametrize("invalid", ["top", "bottom", "no_spine", "nonlinear_values",
                                     "nonlinear_hints", "reversed_hints", "slope", "duplicate"])
def test_large_offset_tick_snap_requires_both_anchors_and_two_linear_fits(invalid):
    ticks = model_ticks()
    axes = dict(y_top_spine=82, y_baseline=317.5, tick_ys=[83.5, 130, 177, 224, 270.5, 317.5])
    if invalid == "top":
        axes["y_top_spine"] = 40
    elif invalid == "bottom":
        axes["y_baseline"] = 345
    elif invalid == "no_spine":
        del axes["y_top_spine"]
    elif invalid == "nonlinear_values":
        ticks[2]["value"] = 72
    elif invalid == "nonlinear_hints":
        ticks[1]["y_ratio"] = .405
    elif invalid == "reversed_hints":
        ticks[1]["y_ratio"] = .46
    elif invalid == "slope":
        for i, tick in enumerate(ticks):
            tick["y_ratio"] = .65 + .02*i
    else:
        axes["tick_ys"][2] = axes["tick_ys"][1]
    initial = deepcopy(ticks)
    assert chart_reader._refine_ticks_with_cv({"ticks": ticks}, axes, 520) == 0
    assert ticks == initial
