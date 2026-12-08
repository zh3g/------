"""Go through normal structured reads, selection, extraction and alignment."""
from io import BytesIO

from openpyxl import Workbook
import pytest

from backend import chart_upload, vlm_chart_reader
from backend.chart_diagnostics import _axis_diagnostic
from backend.chart_reading_schema import validate_readings
from backend.tests.test_chart_upload_vlm_integration import png_bytes, reading


def analyze(monkeypatch, *, swap=False, baseline=90, kind="bar", source="xlsx", offset=0,
            missing=False):
    wb = Workbook()
    sheet = wb.active
    sheet.append(["Category", "Series", "Value"])
    records = []
    axis = {"value_axis": "y", "scale": "linear", "baseline_value": baseline,
            "ticks": [{"coordinate": y, "value": v} for y, v in [(0.5, 100), (0.9, 90), (0.1, 110)]]}
    for category in ("A", "B", "C"):
        for series, value in [("Control", 95), ("Treatment", 106)]:
            sheet.append([category, series, value])
            if missing and (category, series) == ("B", "Treatment"):
                continue
            observed = (201 - value if swap else value) + (offset if series == "Treatment" else 0)
            records.append(reading(category=category, series=series, value=observed,
                                   value_source="printed", chart_type=kind, axis=axis))
    monkeypatch.setattr(vlm_chart_reader, "read_chart", lambda *a, **kw: validate_readings(records))
    candidate = dict(header_row=1, data_start_row=2, data_end_row=7, unit="items", reason="")
    if source == "xlsx":
        candidate.update(sheet=sheet.title, category_col="A", series_col="B", value_col="C")
        stream = BytesIO()
        wb.save(stream)
        blob = stream.getvalue()
    else:
        candidate.update(category_col=1, series_col=2, value_col=3)
        blob = "\n".join(",".join(map(str, r)) for r in sheet.values).encode()
    return chart_upload.analyze_structured(png_bytes(), blob, candidate=candidate, source_name=f"original.{source}")


@pytest.mark.parametrize("source", ["csv", "xlsx"])
@pytest.mark.parametrize(("swap", "status"), [(True, "suspect"), (False, "no_issue")])
def test_series_mapping_diagnostic(monkeypatch, swap, status, source):
    result = analyze(monkeypatch, swap=swap, source=source)
    swap_result = result["diagnostics"]["group_swap"]
    assert swap_result["status"] == status
    pair, = swap_result["pairs"]
    assert (pair["original"]["hits"], pair["swapped"]["hits"]) == ((0, 6) if swap else (6, 0))
    assert all(row["source_cell"] for row in pair["evidence"])
    assert pair["support_categories"] == (["A", "B", "C"] if swap else [])
    assert result["chart_rows"][0]["chart_value"] == (106 if swap else 95)
    assert result["standard_rows"][0].get("numeric_value", result["standard_rows"][0]["value"]) == 95


def test_axis_uses_chart_heights_and_independent_workbook_values(monkeypatch):
    axis = analyze(monkeypatch, offset=1)["diagnostics"]["axis_truncation"]
    assert axis["status"] == "confirmed_truncated" and axis["axis_start"] == 90
    pair = axis["visual_amplification"][0]
    assert len(axis["visual_amplification"]) == 3  # within-category contrasts only
    assert pair["source_cells"] == ["C2", "C3"]
    assert pair["source_sheets"] == ["Sheet", "Sheet"]
    assert pair["visible_heights"] == [5, 17]
    assert pair["data_gap_percent"] == pytest.approx(11 / 95 * 100)
    assert pair["visible_gap_percent"] == 240
    assert pair["amplification_factor"] == pytest.approx(240 / (11 / 95 * 100))


def test_numeric_mismatch_is_not_attributed_to_the_axis(monkeypatch):
    axis = analyze(monkeypatch, swap=True)["diagnostics"]["axis_truncation"]
    assert axis["status"] == "confirmed_truncated"
    assert all(p["amplification_factor"] is None and "超出容差" in p["reason"]
               for p in axis["visual_amplification"])


@pytest.mark.parametrize("series", ["", None])
def test_single_series_axis_labels_use_category(series):
    axis = {"value_axis": "y", "scale": "linear", "baseline_value": 90,
            "ticks": [{"coordinate": y, "value": v} for y, v in [(0.9, 90), (0.5, 100), (0.1, 110)]]}
    comparison = [dict(category=category, series=series, value=value, chart_value=value,
                       chart_unit="kg", comparison_status="matched") for category, value in [("A", 95), ("B", 105)]]
    result = _axis_diagnostic({"chart_types": ["bar"]}, [{"axis": axis}], comparison)
    assert result["status"] == "confirmed_truncated"
    pair, = result["visual_amplification"]
    assert pair["bars"] == ["A", "B"]


def test_axis_requires_independent_baseline_and_vertical_bars(monkeypatch):
    assert analyze(monkeypatch, baseline=None)["diagnostics"]["axis_truncation"]["status"] == "review"
    assert analyze(monkeypatch, kind="line")["diagnostics"]["axis_truncation"]["status"] == "not_applicable"


def test_unpaired_point_keeps_swap_in_review_but_identified_bars_can_be_compared(monkeypatch):
    diagnostics = analyze(monkeypatch, missing=True)["diagnostics"]
    assert diagnostics["group_swap"]["status"] == "review"
    axis = diagnostics["axis_truncation"]
    assert axis["status"] == "confirmed_truncated"
    assert len(axis["visual_amplification"]) == 2
    assert axis["excluded_points"][0]["source_cell"] == "C5"
