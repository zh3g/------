"""Acceptance tests for the VLM-first chart-reading boundary."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import chart_upload, vlm_chart_reader, workbook_candidates, csv_candidates  # noqa: E402
from backend.vlm_chart_reader import VLMChartReaderError  # noqa: E402


def png_bytes():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def xlsx_bytes():
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "PrivateAnswers"
    ws.append(["Category", "Value"])
    ws.append(["A", 867530912345])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def reading(*, chart_id="chart-test", chart_type="bar", category="A", series="Series 1",
            value=None, value_source="unknown", position=None, axis=None, status=None,
            reason=None, unit="items", value_axis_title="未知"): 
    if position is None:
        position = {"x": 0.5, "y": 0.5}
    if axis is None:
        axis = {"value_axis": "y", "scale": "linear", "ticks": [
            {"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.5}
        ]}
    if status is None:
        status = "recognized" if value_source == "printed" else "review"
    if reason is None and status == "review":
        reason = "未提供直接印刷读数"
    return {
        "chart_id": chart_id, "chart_title": "Example chart",
        "chart_type": chart_type, "category": category,
        "series": series, "value": value, "value_source": value_source,
        "unit": unit, "value_axis_title": value_axis_title, "position": position, "axis": axis, "status": status,
        "confidence": 0.91, "review_reason": reason,
    }


def _ratio_compare(axis_title, header, source_unit="ratio", chart_unit="ratio"):
    chart_rows = [{
        "chart_id": "ratio-chart", "chart_type": "bar", "category": "A",
        "series": "Series 1", "chart_value": 0.8, "value_source": "printed",
        "unit": chart_unit, "image_unit": chart_unit,
        "value_axis_title": axis_title, "status": "recognized", "reason": "",
    }]
    standard = [{"category": "A", "series": "Series 1", "value": 0.8,
                 "unit": source_unit, "source_cell": "C2", "status": "ready", "reason": ""}]
    candidate = {"series_col": "B", "value_cols": None, "unit": source_unit,
                 "headers": {"value": header, "value_columns": {"C": header}}}
    return chart_upload._compare_rows(chart_rows, standard, candidate, True)[0][0]


def test_selected_provider_reads_then_confirms_signed_image_snapshot(monkeypatch):
    from backend import ai, providers
    calls = []
    profile = {"id": "p-custom", "model": "local-vision", "base_url": "https://example.invalid/v1"}
    monkeypatch.setattr(providers, "get_config", lambda pid: profile if pid == profile["id"] else None)
    monkeypatch.setattr(providers, "get_api_key", lambda pid: "test-token" if pid == profile["id"] else None)
    candidate = {"sheet": "PrivateAnswers", "header_row": 1, "data_start_row": 2,
                 "data_end_row": 2, "category_col": "A", "value_col": "B",
                 "series_col": None, "unit": "items", "reason": "表头匹配"}

    def respond(provider, key, messages, **options):
        assert provider == profile and key == "test-token"
        assert "thinking" not in options
        calls.append(options)
        if len(calls) == 1:
            assert "PrivateAnswers" not in str(messages)
            row = reading(chart_id="panel", series="单系列", value=1, value_source="printed")
            return {"ok": True, "content": "观察如下\n```json\n" + json.dumps({"readings": [row]}) + "\n```"}
        assert "867530912345" not in str(messages)
        if "response_format" in options:
            return {"ok": False, "error": "unsupported parameter response_format"}
        return {"ok": True, "content": json.dumps({"candidates": [candidate], "review_reason": "请选择"})}

    monkeypatch.setattr(ai, "chat", respond)
    args = (png_bytes(), xlsx_bytes(), profile["id"])
    first = chart_upload.analyze_structured(*args, chart_id="panel")
    assert first["status"] == "awaiting_selection" and len(calls) == 3
    image_reading = {"chart": first["chart"], "points": first["chart_rows"]}
    assert first["intermediate_json"] == {
        "chart_reading": image_reading, "source_rule": None,
        "source_rule_candidates": [item["candidate"] for item in first["candidates"]],
    }
    assert "867530912345" not in json.dumps(first["intermediate_json"])
    result = chart_upload.analyze_structured(*args, chart_id="panel", candidate=candidate,
                                             chart_snapshot=first["chart_snapshot"])
    assert result["chart_rows"] == first["chart_rows"]
    assert result["standard_rows"][0]["source_cell"] == "B2"
    assert result["status"] == "ready"
    assert result["intermediate_json"] == {
        "chart_reading": image_reading, "source_rule": result["candidate"], "source_rule_candidates": [],
    }
    assert "867530912345" not in json.dumps(result["intermediate_json"])
    with pytest.raises(chart_upload.ChartUploadError, match="快照"):
        chart_upload.analyze_structured(*args, chart_id="other-panel", candidate=candidate,
                                        chart_snapshot=first["chart_snapshot"])
    assert len(calls) == 3


def test_chart_unit_normalization_uses_only_explicit_axis_semantics():
    assert chart_upload._normalized_chart_unit("", "Percentage") == "%"
    assert chart_upload._normalized_chart_unit("", "Abundance ratio") == "ratio"
    assert chart_upload._normalized_chart_unit("", "Relative abundance") == ""
    assert chart_upload._normalized_chart_unit("mg/L", "Abundance ratio") == "mg/L"


def test_dimensionless_ratio_normalization_requires_explicit_evidence_on_both_sides():
    matched = _ratio_compare("Abundance ratio", "Abundance ratio_mean")
    assert _ratio_compare("Abundance ratio", "Abundance ratio_mean", source_unit=None)["comparison_status"] == "matched"
    assert matched["comparison_status"] == "matched"
    assert matched["unit_normalization_evidence"]["rule"].startswith("ratio-v1")
    assert matched["unit_normalization_evidence"]["normalized_unit"] == "ratio"

    axis_missing = _ratio_compare("未知", "Abundance ratio_mean")
    assert axis_missing["comparison_status"] == "review"
    assert "双方明确含 ratio" in axis_missing["comparison_reason"]
    header_missing = _ratio_compare("Abundance ratio", "Mean", source_unit="cells")
    assert header_missing["comparison_status"] == "review"
    assert "双方明确含 ratio" in header_missing["comparison_reason"]


def test_ratio_evidence_uses_only_the_selected_wide_value_header():
    chart_rows = [
        {"chart_id": "wide", "chart_type": "bar", "category": "A",
         "series": "ratio_mean", "chart_value": 0.8, "value_source": "printed",
         "unit": "ratio", "image_unit": "ratio", "value_axis_title": "Abundance ratio",
         "status": "recognized", "reason": ""},
        {"chart_id": "wide", "chart_type": "bar", "category": "B",
         "series": "Mean", "chart_value": 12, "value_source": "printed",
         "unit": "ratio", "image_unit": "ratio", "value_axis_title": "Abundance ratio",
         "status": "recognized", "reason": ""},
    ]
    standard = [
        {"category": "A", "series": "ratio_mean", "value": 0.8, "unit": None,
         "source_cell": "B2", "status": "ready", "reason": ""},
        {"category": "B", "series": "Mean", "value": 12, "unit": None,
         "source_cell": "C2", "status": "ready", "reason": ""},
    ]
    candidate = {"series_col": None, "value_cols": ["B", "C"], "unit": None,
                 "headers": {"value": None,
                             "value_columns": {"B": "ratio_mean", "C": "Mean"}}}
    comparison, _ = chart_upload._compare_rows(chart_rows, standard, candidate, True)
    assert comparison[0]["comparison_status"] == "matched"
    assert comparison[0]["unit_normalization_evidence"]["source_value_header"] == "ratio_mean"
    assert comparison[1]["comparison_status"] == "review"
    assert comparison[1]["unit_normalization_evidence"]["source_value_header"] == "Mean"


def test_python_estimates_only_from_linear_geometry_and_printed_value_wins():
    geometric = reading(position={"x": 0.5, "y": 0.5}, status="recognized", reason=None)
    printed = reading(value=7.25, value_source="printed", position={"x": 0.2, "y": 0.1},
                       status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[geometric, printed]):
        result = chart_upload.analyze_structured(png_bytes(), None, chart_id="chart-geometry")

    first, second = result["chart_rows"]
    assert result["status"] == "image_only"
    assert result["intermediate_json"] == {
        "chart_reading": {"chart": result["chart"], "points": result["chart_rows"]},
        "source_rule": None, "source_rule_candidates": [],
    }
    assert first["chart_value"] == 10.0
    assert first["value_source"] == "estimated"
    assert first["status"] == "recognized"
    assert "线性坐标几何估算" in first["reason"]
    assert second["chart_value"] == 7.25
    assert second["value_source"] == "printed"
    assert second["status"] == "recognized"


def test_chart_csv_and_comparison_preserve_position_and_axis_evidence():
    geometry = reading(position={"x": 0.2, "y": 0.5}, status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[geometry]):
        result = chart_upload.analyze_structured(png_bytes(), None)
    exported = next(csv.DictReader(io.StringIO(result["chart_csv"])))
    assert json.loads(exported["position"]) == {"x": 0.2, "y": 0.5}
    assert json.loads(exported["axis"]) == geometry["axis"]
    assert exported["value_axis_title"] == "未知"
    assert exported["confidence"] == "0.91"
    assert exported["status"] == "recognized"

    standard = [{"category": "A", "series": "Series 1", "value": 10.0,
                 "unit": "items", "status": "ready", "reason": ""}]
    comparison, _ = chart_upload._compare_rows(
        result["chart_rows"], standard,
        {"series_col": "B", "value_cols": None, "unit": "items"}, True)
    assert comparison[0]["chart_position"] == {"x": 0.2, "y": 0.5}
    assert comparison[0]["chart_axis"] == geometry["axis"]


def test_partial_unit_substring_is_not_treated_as_unit_equivalence():
    assert chart_upload._unit_conflict("mg", "mg/dL")
    chart = reading(value=5.0, value_source="printed", unit="mg",
                    status="recognized", reason=None)
    chart_rows = chart_upload._chart_rows_from_vlm([chart])
    standard_rows = [{"category": "A", "series": "Series 1", "value": 5.0,
                      "unit": "mg/dL", "status": "ready", "reason": ""}]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": "B", "value_cols": None, "unit": "mg/dL"}, True)
    assert comparison[0]["comparison_status"] == "review"
    assert "单位不一致" in comparison[0]["comparison_reason"]
    assert metric["state"] == "review"
    assert metric["numerator"] == 0


@pytest.mark.parametrize(("source_value", "chart_value", "expected_status"), [
    (10.0, 10.5, "matched"),       # exactly 5% relative error
    (10.0, 10.51, "different"),   # over 5% relative error
    (0.5, 0.54, "matched"),       # under 0.05 absolute near-zero tolerance
    (0.5, 0.56, "different"),    # over 0.05 absolute near-zero tolerance
])
def test_comparison_applies_declared_five_percent_and_near_zero_tolerance(
        source_value, chart_value, expected_status):
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(value=chart_value, value_source="printed", unit="items",
                status="recognized", reason=None),
    ])
    standard_rows = [{
        "category": "A", "series": "Series 1", "value": source_value,
        "unit": "items", "status": "ready", "reason": "",
    }]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": "B", "value_cols": None, "unit": "items"}, True)

    assert comparison[0]["comparison_status"] == expected_status
    assert metric["state"] == "complete"
    assert metric["denominator"] == 1
    assert metric["numerator"] == int(expected_status == "matched")


def test_each_matched_reading_must_agree_with_standard_unit():
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(category="A", value=5.0, value_source="printed", unit="mg/dL",
                status="recognized", reason=None),
        reading(category="B", value=6.0, value_source="printed", unit="mg",
                status="recognized", reason=None),
    ])
    standard_rows = [
        {"category": category, "series": "Series 1", "value": value,
         "unit": "mg/dL", "status": "ready", "reason": ""}
        for category, value in (("A", 5.0), ("B", 6.0))
    ]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": "B", "value_cols": None, "unit": "mg/dL"}, True)
    assert comparison[0]["comparison_status"] == "matched"
    assert comparison[1]["comparison_status"] == "review"
    assert "单位不一致" in comparison[1]["comparison_reason"]
    assert metric["state"] == "review"


def test_unknown_chart_labels_never_align_to_literal_unknown_source_labels():
    unresolved = reading(
        category="未知", series="未知", value_source="unknown", status="review",
        reason="类别和系列不可读", position=None,
        axis={"value_axis": "unknown", "scale": "unknown", "ticks": []})
    chart_rows = chart_upload._chart_rows_from_vlm([unresolved])
    standard_rows = [{"category": "未知", "series": "", "value": 10.0,
                      "unit": "items", "status": "ready", "reason": ""}]
    comparison, _ = chart_upload._compare_rows(
        chart_rows, standard_rows, {"series_col": None, "value_cols": None, "unit": "items"}, True)
    assert comparison[0]["comparison_status"] == "not_read"
    assert comparison[0]["chart_value"] is None


@pytest.mark.parametrize(("chart_type", "value_axis", "reason_fragment"), [
    ("pie", "y", "饼图"),
    ("scatter", "x", "散点图读值对应 y 轴"),
])
def test_unsupported_chart_geometry_is_never_used_for_value_estimates(
        chart_type, value_axis, reason_fragment):
    uncertain = reading(chart_type=chart_type, value=None, value_source="unknown",
                        position={"x": 0.5, "y": 0.5}, axis={"value_axis": value_axis,
                        "scale": "linear", "ticks": [
                            {"value": 0, "coordinate": 0.9},
                            {"value": 10, "coordinate": 0.1}]},
                        status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[uncertain]):
        result = chart_upload.analyze_structured(png_bytes(), None)
    row = result["chart_rows"][0]
    assert row["chart_value"] is None
    assert row["value_source"] == "unknown"
    assert row["status"] == "review"
    assert reason_fragment in row["reason"]


def test_scatter_geometry_estimates_only_y_value_from_y_axis():
    scatter = reading(chart_type="scatter", category="1.5", value=None,
                      value_source="unknown", position={"x": 0.5, "y": 0.5},
                      axis={"value_axis": "y", "scale": "linear", "ticks": [
                          {"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.1}]},
                      status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[scatter]):
        result = chart_upload.analyze_structured(png_bytes(), None)
    row = result["chart_rows"][0]
    assert row["chart_value"] == 5.0
    assert row["value_source"] == "estimated"
    assert row["status"] == "recognized"


def test_non_linear_or_missing_geometry_remains_unknown_review():
    log_axis = reading(axis={"value_axis": "y", "scale": "log", "ticks": [
        {"value": 1, "coordinate": 0.9}, {"value": 100, "coordinate": 0.1}
    ]})
    missing = reading(category="未知", series="未知")
    missing["position"] = None
    missing["axis"] = None
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[log_axis, missing]):
        result = chart_upload.analyze_structured(png_bytes(), None)
    assert all(row["chart_value"] is None for row in result["chart_rows"])
    assert all(row["value_source"] == "unknown" for row in result["chart_rows"])
    assert all(row["status"] == "review" and row["reason"] for row in result["chart_rows"])


@pytest.mark.parametrize(("position", "ticks", "reason_fragment"), [
    ({"x": 0.5, "y": 1.05},
     [{"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.1}], "超出已标定刻度范围"),
    ({"x": 0.5, "y": 0.5},
     [{"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.9}], "刻度位置重复"),
    ({"x": 0.5, "y": 0.5},
     [{"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.5},
      {"value": 5, "coordinate": 0.1}], "刻度值不单调"),
])
def test_unreliable_axis_geometry_stays_unknown_without_extrapolation(
        position, ticks, reason_fragment):
    uncertain = reading(value=None, value_source="unknown", position=position,
                        axis={"value_axis": "y", "scale": "linear", "ticks": ticks},
                        status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[uncertain]):
        result = chart_upload.analyze_structured(png_bytes(), None)
    row = result["chart_rows"][0]
    assert row["chart_value"] is None
    assert row["value_source"] == "unknown"
    assert row["status"] == "review"
    assert reason_fragment in row["reason"]


def test_vlm_gets_only_canonical_image_and_runs_before_workbook_inspection():
    image = png_bytes()
    workbook = xlsx_bytes()
    events = []
    captured = {}

    def image_reader(image_data, *, chart_id="chart-1", provider_id=None):
        events.append("vlm")
        captured["image"] = image_data
        captured["chart_id"] = chart_id
        return [reading(chart_id=chart_id, value=5, value_source="printed",
                        status="recognized", reason=None)]

    original_inspect = workbook_candidates.inspect_workbook
    sheets_for_proposal = original_inspect(workbook)

    def inspect(blob):
        events.append("xlsx")
        return original_inspect(blob)

    def propose(blob, labels, unit, provider_id, *, chart_title, chart_series, chart_types, value_axis_title, chart_keys):
        assert chart_keys == list(zip(labels, [chart_series[0]] * len(labels)))
        events.append("xlsx-proposal")
        captured.update(chart_title=chart_title, chart_series=chart_series,
                        chart_types=chart_types, labels=labels, unit=unit,
                        value_axis_title=value_axis_title)
        return sheets_for_proposal, [
            {"sheet": "PrivateAnswers", "header_row": 1,
             "data_start_row": 2, "data_end_row": 2,
             "category_col": "A", "series_col": None,
             "value_col": "B", "unit": "items", "reason": "test"}
        ], None

    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=image_reader), \
         mock.patch.object(workbook_candidates, "inspect_workbook", side_effect=inspect), \
         mock.patch.object(workbook_candidates, "propose_candidates", side_effect=propose):
        result = chart_upload.analyze_structured(image, workbook, chart_id="panel-1")

    assert events[0] == "vlm" and events[1] == "xlsx-proposal"
    assert captured["chart_id"] == "panel-1"
    assert captured["chart_title"] == "Example chart"
    assert captured["chart_series"] == ["Series 1"]
    assert captured["chart_types"] == ["bar"]
    assert captured["value_axis_title"] == "未知"
    assert b"PrivateAnswers" not in captured["image"]
    assert b"867530912345" not in captured["image"]
    assert result["chart"]["image_input"]["model_input_sha256"]


def test_chart_info_aggregates_distinct_axis_titles_without_dropping_evidence(monkeypatch):
    monkeypatch.setattr("backend.providers.get_config", lambda _: {"id": "test", "model": "test"})
    readings = [
        reading(category="A", value=0.4, value_source="printed", status="recognized", reason=None,
                value_axis_title="Abundance ratio", unit=""),
        reading(category="B", value=1.2, value_source="printed", status="recognized", reason=None,
                value_axis_title="Fold change", unit="x"),
        reading(category="C", value=2.0, value_source="printed", status="recognized", reason=None,
                value_axis_title="未知", unit="items"),
    ]
    captured = {}
    def propose(blob, labels, unit, provider_id, **kwargs):
        captured.update(kwargs)
        return [], [], "needs review"
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=readings), \
         mock.patch.object(workbook_candidates, "propose_candidates", side_effect=propose):
        result = chart_upload.analyze_structured(png_bytes(), xlsx_bytes())
    assert result["chart"]["value_axis_title"] == ["Abundance ratio", "Fold change", "未知"]
    assert captured["value_axis_title"] == ["Abundance ratio", "Fold change", "未知"]


def test_default_chart_id_is_stable_for_same_image():
    image = png_bytes()

    def image_reader(image_data, *, chart_id="chart-1", provider_id=None):
        return [reading(chart_id=chart_id, chart_type="bar_line", value=1,
                        value_source="printed", status="recognized", reason=None)]

    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=image_reader):
        first = chart_upload.analyze_structured(image, None)
        second = chart_upload.analyze_structured(image, None)
    expected = "chart-" + hashlib.sha256(image).hexdigest()[:12]
    assert first["chart"]["chart_id"] == expected
    assert second["chart"]["chart_id"] == expected
    assert first["chart_rows"][0]["chart_type"] == "bar_line"


def test_vlm_failure_never_falls_back_to_legacy_pixel_reader():
    with mock.patch.object(vlm_chart_reader, "read_chart",
                           side_effect=VLMChartReaderError("provider_unavailable", "safe failure")), \
         mock.patch.object(chart_upload, "read_chart") as legacy_reader:
        with pytest.raises(VLMChartReaderError, match="safe failure"):
            chart_upload.analyze_structured(png_bytes(), None)
    legacy_reader.assert_not_called()


def test_single_series_without_legend_aligns_only_to_explicit_single_source_structure():
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(category=category, series="单系列", value=value,
                value_source="printed", status="recognized", reason=None)
        for category, value in (("A", 10.0), ("B", 20.0))
    ])
    standard_rows = [
        {"category": category, "series": "", "value": value, "unit": "items",
         "status": "ready", "reason": ""}
        for category, value in (("A", 10.0), ("B", 20.0))
    ]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": None, "value_cols": None, "unit": "items"}, True)

    assert [row["comparison_status"] for row in comparison] == ["matched", "matched"]
    assert all(row["chart_series_original"] == "单系列" for row in comparison)
    assert all(row["series_match_basis"] == "single_series_structure" for row in comparison)
    assert all("非系列字符串等价" in row["comparison_reason"] for row in comparison)
    assert metric["state"] == "complete"
    assert "不是系列字符串等价" in metric["note"]


def test_explicit_single_series_can_map_to_one_wide_value_column():
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(category="A", series="单系列", value=10,
                value_source="printed", status="recognized", reason=None)
    ])
    standard_rows = [{"category": "A", "series": "Treatment", "value": 10,
                      "unit": "items", "status": "ready", "reason": ""}]
    comparison, _ = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": None, "value_cols": ["B"], "unit": "items"}, True)
    assert comparison[0]["comparison_status"] == "matched"
    assert comparison[0]["series_match_basis"] == "single_series_structure"
    assert comparison[0]["chart_series"] == "单系列"
    assert comparison[0]["series"] == "Treatment"


@pytest.mark.parametrize("candidate,source_series", [
    ({"category_aliases": {"CyA +": "treated", "CyA -": "control"}}, ""),
    ({"groups": [{"category": label, "series": ""} for label in ("CyA +", "CyA -")]}, ""),
    ({"groups": [{"category": label, "series": "单系列"} for label in ("CyA +", "CyA -")]}, "单系列"),
])
def test_single_series_alignment_with_declared_signed_labels(candidate, source_series):
    labels = [("CyA +", 12), ("CyA -", 9)]
    chart = chart_upload._chart_rows_from_vlm([
        reading(category=c, series="单系列", value=v, value_source="printed") for c, v in labels])
    source = [dict(category=c, series=source_series, value=v, status="ready") for c, v in reversed(labels)]
    rows, metric = chart_upload._compare_rows(chart, source, dict(candidate, unit="items"), True)
    assert metric["state"] == "complete" and metric["numerator"] == 2
    assert [r["chart_value"] for r in rows] == [9, 12]
    assert all(r["series_match_basis"] == "single_series_structure" for r in rows)


def test_duplicate_single_series_source_category_leaves_unique_rows_matchable():
    labels = [("Mouse", 14), ("Zebrafish", 4), ("Killifish", 7)]
    chart = chart_upload._chart_rows_from_vlm([
        reading(category=c, series="单系列", value=v, value_source="printed") for c, v in labels])
    source = [dict(category=c, series="", value=v, status="ready") for c, v in [*labels, ("Killifish", 11)]]
    rows, metric = chart_upload._compare_rows(chart, source, {"unit": "items"}, True)
    assert [r["comparison_status"] for r in rows[:4]] == ["matched", "matched", "review", "review"]
    assert all("键重复" in r["comparison_reason"] for r in rows[2:4])
    assert metric["state"] == "review" and metric["numerator"] == 2


@pytest.mark.parametrize("signed_field", ["category", "series"])
def test_signed_genotype_collision_preserves_distinct_keys(signed_field):
    chart, source = [], []
    for genotype, value in [("AON/LV SCoR2+/+", 1), ("AON/LV SCoR2-/-", 9)]:
        labels = {"category": "Condition", "series": "Group", signed_field: genotype}
        source.append(dict(labels, value=value, status="ready"))
        labels[signed_field] = genotype.lower().replace("-", "−")
        chart.append(reading(**labels, value=value, value_source="printed"))
    rows, metric = chart_upload._compare_rows(chart_upload._chart_rows_from_vlm(chart), source,
                                             {"unit": "items", "series_col": "B"}, True)
    assert [r["comparison_status"] for r in rows] == ["matched", "matched"]
    assert metric["value"] == 1


def test_explicit_single_series_can_map_to_one_unique_series_column():
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(category="A", series="单系列", value=10,
                value_source="printed", status="recognized", reason=None)
    ])
    standard_rows = [{"category": "A", "series": "Treatment", "value": 10,
                      "unit": "items", "status": "ready", "reason": ""}]
    comparison, _ = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": "B", "value_cols": None, "unit": "items"}, True)
    assert comparison[0]["comparison_status"] == "matched"
    assert comparison[0]["series_match_basis"] == "single_series_structure"
    assert "唯一系列=treatment" in comparison[0]["series_match_evidence"]


def test_unclear_chart_series_never_aligns_to_ambiguous_excel_multiseries():
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(category="A", series="未知", value=10, value_source="printed",
                status="review", reason="图例无法辨认")
    ])
    standard_rows = [
        {"category": "A", "series": series, "value": value, "unit": "items",
         "status": "ready", "reason": ""}
        for series, value in (("Control", 10), ("Treatment", 12))
    ]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": "B", "value_cols": None, "unit": "items"}, True)
    source_comparisons = [row for row in comparison if row.get("series") in {"Control", "Treatment"}]
    assert all(row["comparison_status"] in {"not_read", "review"} for row in source_comparisons)
    assert all(row["chart_value"] is None for row in source_comparisons)
    assert any(row["comparison_status"] == "unmatched_chart" for row in comparison)
    assert metric["state"] == "review"


def test_normal_multiseries_legend_matches_exact_series_labels():
    chart_rows = chart_upload._chart_rows_from_vlm([
        reading(category="A", series=series, value=value,
                value_source="printed", status="recognized", reason=None)
        for series, value in (("Control", 10), ("Treatment", 12))
    ])
    standard_rows = [
        {"category": "A", "series": series, "value": value, "unit": "items",
         "status": "ready", "reason": ""}
        for series, value in (("Control", 10), ("Treatment", 12))
    ]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows,
        {"series_col": "B", "value_cols": None, "unit": "items"}, True)
    assert all(row["comparison_status"] == "matched" for row in comparison)
    assert all(row["series_match_basis"] == "exact_category_series" for row in comparison)
    assert all(row["chart_series_original"] == row["series"] for row in comparison)
    assert metric["state"] == "complete"
    assert "结构对齐" not in metric["note"]


def test_bar_line_keeps_one_stable_chart_id_and_chart_csv_excludes_answers():
    row = reading(chart_id="page1-panelA", chart_type="bar_line", value=123456.0,
                  value_source="printed", status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[row]) as reader:
        result = chart_upload.analyze_structured(png_bytes(), None, chart_id="page1-panelA")
    reader.assert_called_once()
    assert reader.call_args.kwargs["chart_id"] == "page1-panelA"
    assert result["chart_rows"][0]["chart_type"] == "bar_line"
    assert result["chart_rows"][0]["chart_id"] == "page1-panelA"
    exported = list(csv.DictReader(io.StringIO(result["chart_csv"])))
    assert exported[0]["chart_type"] == "bar_line"
    assert not {"source_value", "source_cell", "standard_value", "answer"}.intersection(exported[0])
    assert "867530912345" not in result["chart_csv"]


def _csv_blob(rows):
    return ("\r\n".join(",".join('"%s"' % str(value).replace('"', '""')
                                  if "," in str(value) else str(value)
                                  for value in row) for row in rows) + "\r\n").encode("utf-8")


def _csv_proposal(value_col=2, end=2, unit="items"):
    return {"header_row": 1, "data_start_row": 2, "data_end_row": end,
            "category_col": 1, "series_col": None, "value_col": value_col,
            "unit": unit, "reason": ""}



def test_csv_ai_gets_only_masked_structure_then_python_extracts_and_compares():
    from backend import providers, ai
    source = _csv_blob([["Category", "Value"], ["A", "71358.246"]])
    chart = reading(category="A", series="单系列", value=71358.0, value_source="printed",
                    status="recognized", reason=None, unit="items")
    response = json.dumps({"candidates": [_csv_proposal()]})
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[chart]), \
         mock.patch.object(providers, "get_config", return_value={"id": "ecloud", "model": "configured-model"}), \
         mock.patch.object(providers, "get_api_key", return_value="test-only-key"), \
         mock.patch.object(ai, "chat", return_value={"ok": True, "content": response}) as ai_chat:
        result = chart_upload.analyze_structured(png_bytes(), source, "ecloud", source_name="study.csv")

    prompt = ai_chat.call_args.args[2][1]["content"]
    assert "71358.246" not in prompt
    assert "<numeric>" in prompt
    assert result["status"] == "ready"
    assert result["standard_rows"][0]["numeric_value"] == 71358.246
    assert result["standard_rows"][0]["value"] == "71358.246"
    assert result["standard_rows"][0]["raw_value"] == "71358.246"
    assert result["comparison"][0]["comparison_status"] == "matched"
    assert result["metric"]["state"] == "complete"
    source_row = result["comparison"][0]
    assert source_row["source_file"] == "study.csv"
    assert source_row["source_location_type"] == "csv_record"
    assert source_row["source_record"] == 2
    assert source_row["source_column"] == 2
    assert source_row["source_column_name"] == "Value"
    assert "CSV 记录 2" in source_row["source_cell"]
    assert source_row["source_cell"] != "B2"


def test_csv_multiple_candidates_wait_and_confirm_route_revalidates_without_ai():
    from flask import Flask
    from backend.app import _register_routes
    from backend import providers, ai

    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    client = app.test_client()
    source = _csv_blob([["Category", "Value", "Rate"], ["A", "12.0", "0.5"]])
    chart = reading(category="A", series="单系列", value=12, value_source="printed",
                    status="recognized", reason=None, unit="items")
    proposals = [_csv_proposal(2, unit="items"), _csv_proposal(3, unit="ratio")]
    response = json.dumps({"candidates": proposals})
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[chart]), \
         mock.patch.object(providers, "get_config", return_value={"id": "ecloud", "model": "configured-model"}), \
         mock.patch.object(providers, "get_api_key", return_value="test-only-key"), \
         mock.patch.object(ai, "chat", return_value={"ok": True, "content": response}):
        pending = client.post("/api/chart-upload/analyze", data={
            "image": (io.BytesIO(png_bytes()), "chart.png"),
            "source": (io.BytesIO(source), "study.csv"),
            "provider_id": "ecloud"})
    assert pending.status_code == 200, pending.get_json()
    proposal_payload = pending.get_json()
    assert proposal_payload["status"] == "awaiting_selection"
    assert proposal_payload["candidate_count"] == 2
    assert len(proposal_payload["candidates"]) == 2
    assert proposal_payload["selection_source"] is None

    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[chart]), \
         mock.patch.object(ai, "chat", side_effect=AssertionError("confirmation does not call AI")):
        confirmed = client.post("/api/chart-upload/confirm", data={
            "image": (io.BytesIO(png_bytes()), "chart.png"),
            "source": (io.BytesIO(source), "study.csv"),
            "candidate": json.dumps(proposal_payload["candidates"][0]["candidate"])})
    assert confirmed.status_code == 200, confirmed.get_json()
    payload = confirmed.get_json()
    assert payload["selection_source"] == "用户确认候选"
    assert payload["comparison"][0]["comparison_status"] == "matched"
    assert payload["comparison"][0]["source_location_type"] == "csv_record"
    assert payload["comparison"][0]["source_record"] == 2


def test_csv_no_source_exports_only_chart_rows_and_uses_generic_source_wording():
    chart = reading(value=4.0, value_source="printed", status="recognized", reason=None)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=[chart]), \
         mock.patch.object(csv_candidates.ai, "chat", side_effect=AssertionError("no source means no AI table call")):
        result = chart_upload.analyze_structured(png_bytes(), None)
    assert result["status"] == "image_only"
    assert result["standard_csv"] is None
    assert result["chart_csv"]
    assert "未上传 XLSX" not in result["metric"]["display"]
    assert "标准源文件" in result["metric"]["display"]
    assert "4.0" in result["chart_csv"]
    assert "source_value" not in result["chart_csv"]
