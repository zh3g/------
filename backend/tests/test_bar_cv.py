"""Image-only regression tests. Coordinates are annotated on the original crop."""
import csv
import json
import random
from pathlib import Path
from statistics import median

import numpy as np
import pytest
from PIL import Image

from backend.cwh_reader import chart_reader


SAMPLES = Path(__file__).resolve().parents[2] / "cwh" / "bar_csv_test"


def sample_file(sample, name):
    path = SAMPLES / sample / name
    if not path.is_file():
        pytest.skip(f"Missing local sample: {path}")
    return path


def observation_folder(sample):
    chart = sample_file(sample, "chart.json")
    sample_file(sample, json.loads(chart.read_text(encoding="utf-8"))["image"])
    return sample_file(sample, "panel.png").parent


@pytest.mark.parametrize("sample,n", [("611953_fig4c", 48), ("613419_fig2C", 4)])
def test_pixel_refinement_on_jittered_real_bars(sample, n):
    path = sample_file(sample, "panel.png")
    spec = json.loads(sample_file(sample, "chart.json").read_text(encoding="utf-8"))
    with Image.open(path) as im:
        w, h = im.size
    rng = random.Random(42)
    axes = {k: {"scale": "linear", "ticks": [{"value": v, "y_ratio": y/h} for y, v in ticks]}
            for k, ticks in spec["ticks"].items()}
    points = []
    for p in spec["points"]:
        x = round(p["x"]) + rng.randint(-5, 5)
        y = round(p["y"]) + rng.randint(-5, 5)
        points.append({"category": p["category"], "series": p["series"], "value_source": "axis_position",
                       "position_x_ratio": x/(w-1), "position_y_ratio": y/h})
    chart = {"chart_type": "grouped_bar", "points": points}
    if len(axes) > 1:
        chart["y_axes"] = axes
    else:
        chart["y_axis"] = next(iter(axes.values()))
    info = chart_reader.refine_bar_y_ratios_with_cv(path, chart)
    assert info["points_refined"] == n and info["points_skipped"] == 0
    errors = [abs(p["cv_position_y_ratio"]*h-ref["y"]) for p, ref in zip(points, spec["points"])]
    assert median(errors) <= 1
    assert max(errors) <= 1.5
    if n == 4:
        assert [p["axis_id"] for p in points] == [p["axis"] for p in spec["points"]]
        assert all(axis["baseline_value"] == 0 for axis in axes.values())
        assert axes["T0"]["ticks"] != axes["T60"]["ticks"]


def test_outline_top_anchored_to_two_walls_not_whisker():
    im = np.full((160, 150, 3), 255, dtype=np.uint8)
    im[120, 10:135] = 0
    im[70:120, 35] = 0
    im[70:120, 60] = 0
    im[70, 35:61] = 0
    im[65, 39:57] = 0
    im[65:78, 48] = 0
    assert chart_reader._detect_bar_top_y(im, 48, 120, 65) == pytest.approx(70, abs=1)


def test_enlarged_grouped_panel_preserves_both_axis_spines():
    with Image.open(sample_file("613419_fig2C", "panel.png")) as source:
        gray = np.asarray(source.convert("L").resize((1326, 900), Image.Resampling.LANCZOS))
    axes = chart_reader._bar_axes(gray)
    assert len(axes) == 2 and all(len(axis["tick_ys"]) == 3 for axis in axes)


def test_short_bars_keep_numeric_reading_and_pixel_uncertainty_without_model_review():
    from backend.bar_benchmark import fixture_observation
    from backend.cwh_integration import read_observation
    folder = observation_folder("611953_fig4c")
    raw, _ = fixture_observation(folder)
    for point in raw["points"]:
        point["review_status"] = "ok"
        point["confidence"] = "high"
    rows, _, _ = read_observation((folder / "panel.png").read_bytes(), "test", raw)
    short = [r for r in rows if r["status"] == "review"]
    assert {(r["category"], r["series"]) for r in short} == {
        ("GU", "MaxE"), ("PERI", "MeanIJ"), ("PERI", "MedQP"), ("PERI", "MaxE")}
    assert all(r["chart_value"] is not None and "半像素" in r["reason"] for r in short)


@pytest.mark.parametrize("sample", ["611953_fig4c", "613419_fig2C"])
def test_plot_relative_observations_align_to_physical_bars(sample):
    from backend.bar_benchmark import fixture_observation
    folder = observation_folder(sample)
    raw, reference = fixture_observation(folder)
    w, h = Image.open(folder / "panel.png").size
    axes = raw.get("y_axes") or {"main": raw["y_axis"]}
    for name, axis in axes.items():
        ratios = [tick["y_ratio"] for tick in axis["ticks"]]
        top, bottom = min(ratios), max(ratios)
        for tick in axis["ticks"]:
            tick["y_ratio"] = (tick["y_ratio"]-top)/(bottom-top)
        for point in raw["points"]:
            if point["axis_id"] == name:
                point["position_y_ratio"] = (point["position_y_ratio"]-top)/(bottom-top)
    ordered = sorted(raw["points"], key=lambda point: point["position_x_ratio"])
    for i, point in enumerate(ordered):
        point["position_x_ratio"] = i/(len(ordered)-1)
    info = chart_reader.refine_bar_y_ratios_with_cv(folder/"panel.png", raw)
    assert info["ticks_refined"] == sum(len(a["ticks"]) for a in axes.values())
    assert info["points_refined"] == len(reference)
    errors = [abs(pt["cv_position_y_ratio"]*h-ref["y"])
              for pt, ref in zip(raw["points"], reference, strict=True)]
    assert np.mean(errors) < 1 and max(errors) < 3


def test_per_axis_conversion_and_missing_axis(tmp_path):
    points = [{"category": "A", "series": axis, "axis_id": axis, "value_source": "axis_position",
               "position_y_ratio": 0.5, "confidence": "high", "review_status": "ok"}
              for axis in ["left", "right", "unresolved"]]
    chart = {"chart_type": "bar", "points": points, "y_axes": [
        {"axis_id": k, "scale": "linear", "ticks": [{"value": 0, "y_ratio": .8},
                                                     {"value": v, "y_ratio": .2}]}
        for k, v in [("left", 10), ("right", 100)]]}
    out = tmp_path / "chart.csv"
    chart_reader.chart_json_to_csv(chart, out)
    with out.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [float(r["value"]) for r in rows[:2]] == pytest.approx([5, 50])
    assert rows[2]["value"] == "" and rows[2]["review_status"] == "review"


def test_single_axis_works_with_and_without_explicit_main_id():
    from backend.cwh_integration import read_observation

    image = sample_file("611953_fig4c", "panel.png").read_bytes()
    spec = {"chart_type": "bar", "y_axis": {"scale": "linear",
            "ticks": [{"value": 0, "y_ratio": .856}, {"value": .3, "y_ratio": .1004}]},
            "points": [{"category": key or "default", "axis_id": key, "value_source": "axis_position",
                        "position_y_ratio": .5, "confidence": "high", "review_status": "ok"}
                       for key in ("main", "", "other")]}
    rows, _, _ = read_observation(image, "single", spec)
    assert [r["status"] for r in rows] == ["recognized", "recognized", "review"]
    assert rows[0]["axis"] == rows[1]["axis"]
    assert rows[0]["axis"]["image_height"] == 538
    assert rows[2]["chart_value"] is None
