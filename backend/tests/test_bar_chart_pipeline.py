"""Offline regression acceptance for the real grouped-bar pipeline."""
from __future__ import annotations

import csv
import io
import json
import shutil
from pathlib import Path

import pytest

from backend import bar_tolerance
from backend.bar_benchmark import CASES, SAMPLES, offline


@pytest.fixture
def compare_bars():
    return pytest.importorskip("cwh.bar_csv_test.compare_bars", exc_type=ModuleNotFoundError)


def sample_case(name):
    folder = SAMPLES / name
    required = ["panel.png"]
    if name != "623428_fig2_C":
        required.extend(["chart.json", "candidate.json"])
    for filename in required:
        if not (folder / filename).is_file():
            pytest.skip(f"Missing local sample: {folder / filename}")
    if "chart.json" in required:
        spec = json.loads((folder / "chart.json").read_text(encoding="utf-8"))
        if not (folder / spec["image"]).is_file():
            pytest.skip(f"Missing local chart image: {spec['image']}")
    if not any(path.is_file() for path in folder.glob("*.xlsx")):
        pytest.skip(f"Missing local workbook in {folder}")
    return folder


def csv_rows(value: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(value)))


@pytest.mark.parametrize("case", CASES)
def test_offline_pipeline_emits_independent_traceable_csvs_and_diagnostics(case):
    result = offline(sample_case(case))

    chart = csv_rows(result["chart_csv"])
    standard = csv_rows(result["standard_csv"])
    assert chart and standard
    assert result["chart_csv"] != result["standard_csv"]
    assert len(chart) == len(result["chart_rows"])
    assert len(standard) == len(result["standard_rows"])
    assert {"category", "series", "chart_value", "value_source"} <= chart[0].keys()
    assert {"category", "series", "value", "source_cell", "source_sheet"} <= standard[0].keys()

    # Source values must come only from the independently read workbook and
    # retain a concrete cell/range in both the normalized table and comparison.
    assert all(row.get("source_sheet") and row.get("source_cell") for row in standard)
    aligned = [row for row in result["comparison"]
               if row.get("comparison_status") in {"matched", "different"}]
    assert aligned
    assert all(row.get("source_sheet") and row.get("source_cell") for row in aligned)
    assert result["diagnostics"].keys() >= {"group_swap", "axis_truncation"}

    if case in {"613419_fig2C", "611953_fig4c"}:
        cv = result["cv_benchmark"]
        assert cv["found"] == cv["total"]
        assert cv["mean"] <= (1.5 if case == "613419_fig2C" else 1.0)
        assert cv["max"] <= (1.5 if case == "613419_fig2C" else 2.0)


def test_611953_keeps_the_four_verified_large_discrepancies_and_short_bars_in_review():
    result = offline(sample_case("611953_fig4c"))
    by_key = {(row["category"], row["series"]): row for row in result["comparison"]}

    real_differences = {
        ("ORB", "MeanIJ"), ("ORB", "MedQP"),
        ("VIS", "MeanIJ"), ("VIS", "MedQP"),
    }
    assert all(by_key[key]["comparison_status"] == "different" for key in real_differences)
    assert all(by_key[key]["comparison_reason"] for key in real_differences)

    # The tiny bars have uncertain tops; they must remain visibly reviewable,
    # rather than being silently counted as matches or false large differences.
    short_bars = {("PERI", "MeanIJ"), ("PERI", "MedQP"), ("PERI", "MaxE"),
                  ("GU", "MaxE")}
    assert all(by_key[key]["comparison_status"] == "review" for key in short_bars)
    assert not any(by_key[key]["comparison_status"] == "different" for key in short_bars)


def test_613419_retains_per_point_dual_axis_assignment():
    result = offline(sample_case("613419_fig2C"))
    observed = {(row["category"], row["series"]): row for row in result["chart_rows"]}
    assert observed[("T0", "CyA -")]["axis"]["axis_id"] == "T0"
    assert observed[("T0", "CyA +")]["axis"]["axis_id"] == "T0"
    assert observed[("T60", "CyA -")]["axis"]["axis_id"] == "T60"
    assert observed[("T60", "CyA +")]["axis"]["axis_id"] == "T60"
    assert result["chart"]["observation"]["y_axes"].keys() >= {"T0", "T60"}


def _compare_fixture(tmp_path: Path, header, *, review="ok", ticks=None):
    ticks = ticks or [[0, 0], [100, 1]]
    chart = dict(panel="p", category="A", series="S", unit="u", value=0.2,
                 confidence="high", review=review, evidence="crop pixel coordinates",
                 value_source="estimated", ticks_px=json.dumps(ticks))
    table = dict(panel="p", category="A", series="S", unit="u", value=0.21,
                 confidence="source", review="source", evidence="Sheet1!B2",
                 value_source="source", ticks_px="")
    chart_path, table_path = tmp_path / "chart.csv", tmp_path / "table.csv"
    for path, row in ((chart_path, chart), (table_path, table)):
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=header)
            writer.writeheader()
            writer.writerow(row)
    return chart_path, table_path


def test_compare_bars_honors_review_status(tmp_path, compare_bars):
    chart_path, table_path = _compare_fixture(tmp_path, compare_bars.FIELDS, review="check")
    [result] = list(compare_bars.compare(chart_path, table_path, 5.0))
    assert result["status"] == "review"


@pytest.mark.parametrize("ticks", [
    [[0, 0], [0, 1]],             # duplicate pixel coordinates
    [[0, 0], [100, 1], [200, 0.5]],  # non-monotonic values
    [[0, 0], [100, float("nan")]],
])
def test_compare_bars_rejects_invalid_axis_ticks(ticks, compare_bars):
    with pytest.raises(ValueError):
        compare_bars.linear_scale(ticks)


def test_chart_reconstruction_does_not_extrapolate_beyond_visible_ticks(tmp_path, compare_bars):
    source = SAMPLES / "611953_fig4c"
    if not (source / "chart.json").is_file():
        pytest.skip(f"Missing local chart.json in {source}")
    spec = json.loads((source / "chart.json").read_text(encoding="utf-8"))
    image_name = spec["image"]
    if not (source / image_name).is_file():
        pytest.skip(f"Missing local sample: {source / image_name}")
    shutil.copyfile(source / image_name, tmp_path / image_name)
    spec["points"] = [dict(spec["points"][0], y=999)]
    (tmp_path / "chart.json").write_text(json.dumps(spec), encoding="utf-8")
    [row] = list(compare_bars.chart_rows(tmp_path))
    assert row["value"] is None
    assert row["value_source"] == "estimated"


def test_printed_estimated_and_legacy_tolerances_remain_distinct():
    scale = bar_tolerance.linear_scale([(0, 0), (100, 1)])
    estimated = bar_tolerance.tolerance(0.2, "estimated", scale)
    printed = bar_tolerance.tolerance(0.2, "printed", scale)
    legacy = bar_tolerance.tolerance(0.2, "estimated")

    assert estimated["rule"] == "estimated_pixels"
    assert estimated["absolute_limit"] == pytest.approx(0.015)
    assert printed["rule"] == "printed"
    assert printed["absolute_limit"] == pytest.approx(0.01)
    assert printed["absolute_limit"] < estimated["absolute_limit"]
    assert legacy["rule"] == "legacy"
    assert legacy["absolute_limit"] == pytest.approx(0.05)


def test_website_model_stages_keep_image_and_source_observations_separate(monkeypatch):
    from backend import ai, bar_benchmark, chart_upload, providers
    folder = sample_case("613419_fig2C")
    stages = []
    monkeypatch.setattr(providers, "get_config", lambda _: {"id": "test", "model": "stub"})
    monkeypatch.setattr(providers, "get_api_key", lambda _: "test-key")

    def image_read(provider, key, messages, **options):
        parts = messages[1]["content"]
        assert [p["type"] for p in parts] == ["text", "image_url"]
        assert "Figure 2b" not in parts[0]["text"]
        stages.append("image")
        observation, _ = bar_benchmark.fixture_observation(folder)
        return {"ok": True, "content": json.dumps(observation)}

    def table_read(provider, key, messages, max_tokens):
        assert stages == ["image"]
        text = messages[1]["content"]
        assert "C5:C31" in text and "Figure 2b" in text
        assert "82.1138211382" not in text and "78.431372549" not in text
        assert "data:image" not in text
        stages.append("table")
        candidate = bar_benchmark.fixture_candidate(folder)
        return {"ok": True, "content": json.dumps({"candidates": [candidate], "review_reason": None})}

    monkeypatch.setattr(ai, "chat", image_read)
    monkeypatch.setattr(ai, "structure_chat", table_read)
    result = chart_upload.analyze_structured((folder / "panel.png").read_bytes(),
        next(folder.glob("*.xlsx")).read_bytes(), chart_id=folder.name, use_cwh=True)
    assert stages == ["image", "table"]
    assert result["selection_source"] == "AI唯一候选"
    assert result["metric"]["numerator"] == result["metric"]["denominator"] == 4



