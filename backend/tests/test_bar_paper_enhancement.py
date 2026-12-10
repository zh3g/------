"""Bar enhancement must preserve plot geometry and original evidence."""
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from backend.cwh_reader.chart_reader import refine_bar_y_ratios_with_cv
from backend.cwh_reader.enhance import _restore_faded_paper, enhance_image


@pytest.mark.parametrize(("kinds", "method"), [
    (["grouped_bar", "line"], "cwh-bar-paper-v2"),
    (["pie"], "cwh-chart-paper-v2"),
    (["scatter"], "cwh-chart-paper-v2"),
    (["line"], "cwh-chart-paper-v2"),
    (["unknown"], "cwh-auto"),
])
def test_candidate_preview_uses_only_its_chart_profile(tmp_path, monkeypatch, kinds, method):
    from backend import app, config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", True)
    raster = np.full((120, 180, 3), 246, np.uint8)
    raster[40:98, 60:75] = 165
    raster[55:98, 110:125] = 175
    image = Image.fromarray(raster)
    blob = BytesIO()
    image.save(blob, format="PNG")
    _, _, _, _, provenance, _ = app._render_candidate_crop_artifacts(
        image, [0, 0, 1, 1], blob.getvalue(), "F", chart_types=kinds, ocr_boxes=[])
    assert provenance["method"] == method
    assert ("paper_contrast" in {s["name"] for s in provenance["steps"]}) == (method != "cwh-auto")


def test_flat_dark_and_already_saturated_crops_skip_paper_stretch():
    for background, ink in [(240, 240), (35, 10), (248, 0)]:
        image = np.full((60, 80, 3), background, np.uint8)
        image[5:30, 8:30] = ink
        restored, step = _restore_faded_paper(image)
        assert step is None and restored is image
    # Mid-grey luminance alone would mistake this saturated series for faded ink.
    image[5:30, 8:30] = [180, 190, 0]
    restored, step = _restore_faded_paper(image)
    assert step is None and restored is image


def test_faded_plot_keeps_bar_edges_hue_and_raw_input(tmp_path):
    image = np.full((96, 160, 3), 246, np.uint8)
    image[20:77, 30:54] = [60, 120, 170]
    image[35:77, 75:99] = [130, 60, 150]
    image[77:79, 10:145] = 60
    # Simulate white haze. Restore continuous hue, not a grey threshold mask.
    faded = np.rint(.35 * image + 158).astype(np.uint8)
    restored, step = _restore_faded_paper(faded)
    assert step.startswith("paper_contrast(") and restored.shape == image.shape
    hue = lambda a: cv2.cvtColor(a, cv2.COLOR_BGR2HSV)[:, :, 0].astype(float)
    for x in (40, 85):
        assert abs(hue(restored)[50, x] - hue(faded)[50, x]) <= 2
    for x, first_y in ((40, 20), (85, 35)):
        assert np.flatnonzero(restored[:, x].min(axis=1) < 150)[0] == first_y
    path = tmp_path / "paper.png"
    Image.fromarray(faded).save(path)
    raw = path.read_bytes()
    legacy = enhance_image(path, tmp_path / "legacy", preset="auto")
    bar = enhance_image(path, tmp_path / "bar", preset="bar")
    assert bar["enhanced_size"] == legacy["enhanced_size"]
    assert bar["steps_applied"][0].startswith("paper_contrast")
    assert not any("paper_contrast" in s for s in legacy["steps_applied"])
    assert raw == path.read_bytes() == Path(bar["saved_original_path"]).read_bytes()


@pytest.mark.parametrize("panel", ["E", "F"])
@pytest.mark.parametrize("kind", ["clear", "faded", "grain"])
def test_publication_bar_tips_survive_low_contrast(panel, kind, tmp_path):
    figure = Path(__file__).resolve().parents[2] / "数据集" / "figures" / "642752v2_fig1.png"
    if not figure.is_file():
        pytest.skip("Publication sample is not installed")
    if panel == "F":
        box, xs, ys = (5, 419, 352, 868), [.37, .54, .70, .86], [.705, .713, .555, .66]
        values, ratios = [0, .5, 1, 1.5], [.736, .558, .378, .197]
        # Centers measured on the original plot at 2x.
        reference = [632, 639, 500, 595]
    else:
        box, xs, ys = (1232, 0, 1600, 444), [.27, .45, .63, .81], [.54, .55, .36, .48]
        values, ratios = [1.5, 1, .5, 0, -.5], [.125, .27, .415, .56, .705]
        # Original print, 2x; the near-zero bar shares a stroke with the zero line.
        reference = [488, 500, 323, 442]
    with Image.open(figure) as image:
        bgr = np.asarray(image.crop(box).convert("RGB"))[:, :, ::-1].copy()
    if kind != "clear":
        noise = np.random.default_rng(572).normal(0, 2.7, bgr.shape) if kind == "grain" else 0
        bgr = np.clip(np.rint(.30 * bgr + 170 + noise), 0, 255).astype(np.uint8)
    source = tmp_path / "input.png"
    Image.fromarray(bgr[:, :, ::-1]).save(source)
    meta = enhance_image(source, tmp_path / "bar", preset="bar")
    if kind == "clear":
        legacy = enhance_image(source, tmp_path / "legacy", preset="auto")
        assert Path(meta["enhanced_path"]).read_bytes() == Path(legacy["enhanced_path"]).read_bytes()
    else:
        assert meta["steps_applied"][0].startswith("paper_contrast")
    points = [dict(category=c, series="", value_source="axis_position", confidence="high",
                   review_status="ok", position_x_ratio=x, position_y_ratio=y)
              for c, x, y in zip(["+/+ sham", "-/- sham", "+/+ I/R", "-/- I/R"], xs, ys)]
    observation = dict(panel_label=panel, chart_type="bar", points=points,
                       y_axis=dict(scale="linear", ticks=[dict(value=v, y_ratio=y)
                                                          for v, y in zip(values, ratios)]))
    cv = refine_bar_y_ratios_with_cv(meta["enhanced_path"], observation)
    assert cv["ticks_refined"] == len(values) and cv["points_refined"] == 4
    height = meta["enhanced_size"]["height"]
    assert [p["cv_position_y_ratio"] * height for p in points] == pytest.approx(reference, abs=1.5)
