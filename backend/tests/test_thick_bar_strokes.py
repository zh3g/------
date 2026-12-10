"""Pixel-level regressions for an enlarged chart with a thick axis stroke."""
import numpy as np
import pytest
from PIL import Image

from backend.cwh_reader import chart_reader as reader
from backend.cwh_reader.bar_rectangles import refine_outline_centers


def thick_panel(height=972, hollow=False):
    image = np.full((height, 704, 3), 255, dtype=np.uint8)
    image[164:640, 157:167] = 0
    # The horizontal stroke has ten black rows and a grey antialiased upper edge.
    image[629, 157:686] = 210
    image[630:640, 157:686] = 0
    # The black stroke is slightly lighter in the gutter: the wall gradients
    # persist inside the stroke, even though there is only paper above it.
    image[630:640, 226:240] = 40
    for y in (168, 261, 354, 448, 541, 634):
        image[y-4:y+6, 145:162] = 0
    for left, right, top in ((180, 225, 544), (240, 285, 603)):
        image[top:630, left:right+1] = 0
        image[top+4:630, left+6:right-5] = 255 if hollow else 180
    # Dark markers cut the bottom strip into several apparent wall pairs.
    image[614:629, 250:255] = 0
    image[618:629, 272:276] = 0
    return image


def test_outline_center_for_short_bar_with_overlapping_markers():
    image = np.full((180, 250, 3), 255, dtype=np.uint8)
    points = []
    for i, top in enumerate((80,133,60,114,75,90)):
        x = 30+i*36
        rim, fill = ((20,20,20),(155,155,155)) if i%2==0 else ((70,30,205),(170,160,240))
        image[top:152,x-12:x+13] = rim
        image[top+6:152,x-6:x+7] = fill
        if i==1:
            image[top:152,x-7:x+8] = rim
            image[top-7:top+1,x-4:x+5] = rim
        points.append(dict(series=str(i%2), value_source="axis_position", position_x_ratio=x/250,
                           cv_position_y_ratio=(top-.5)/180))
    refine_outline_centers(image,points,{"y_baseline_top":152})
    assert points[1]["outline_stroke_px"] == pytest.approx(6)
    assert points[1]["position_y_ratio"]*180 == pytest.approx(135.5, abs=.2)
    assert points[3]["position_y_ratio"]*180 == pytest.approx(116.5, abs=.2)
    # Plain solid bars have no distinct outer border or measurable pen width.
    image[:] = 255
    for p in points:
        x = round(p["position_x_ratio"]*250)
        y = round(p["cv_position_y_ratio"]*180)
        image[y:152,x-12:x+13] = 100
        p.pop("outline_stroke_px", None)
    refine_outline_centers(image,points,{"y_baseline_top":152})
    assert all("outline_stroke_px" not in p for p in points)


def test_thick_spine_and_ticks_are_detected_without_bottom_crop_fallback(monkeypatch):
    monkeypatch.setattr(reader, "_detect_axes_and_ticks",
                        lambda *_: pytest.fail("thick spine should be detected directly"))
    axis, = reader._bar_axes(thick_panel(height=1040)[:, :, 0])
    assert 157 <= axis["x_spine"] <= 166
    assert axis["y_baseline"] == pytest.approx(634.5, abs=.5)
    assert axis["y_baseline"] / 1040 < .65
    assert axis["y_baseline_top"] == 629
    assert axis["tick_ys"] == pytest.approx([168.5, 261.5, 354.5, 448.5, 541.5, 634.5], abs=1)


def test_legacy_axis_reports_the_upper_edge_separately():
    axis = reader._detect_axes_and_ticks(thick_panel(height=920)[:, :, 0])
    assert axis["ok"] and axis["y_baseline_top"] == 629
    assert axis["y_baseline_top"] < axis["y_baseline"]


@pytest.mark.parametrize("hollow", [False, True])
def test_outer_walls_recover_short_bar_with_internal_edges(hollow):
    image = thick_panel(hollow=hollow)
    top, center = reader._detect_bar_top_and_center(image, 258, 634.5, round(.6245 * 972))
    assert top == pytest.approx(604.5, abs=1.5)
    assert center == pytest.approx(262.5, abs=1)
    assert reader._detect_bar_top_y(image, 258, 634.5, 607) == top
    assert (634.5-top) / 466 * 100 == pytest.approx(6.318, abs=.35)


def test_three_floating_markers_do_not_extend_a_bar_above_its_top():
    image = thick_panel()
    image[429:630, 547:594] = 0
    image[433:630, 551:590] = 160
    y, x = np.ogrid[:image.shape[0], :image.shape[1]]
    for cx in (552, 570, 588):
        image[(x-cx)**2 + (y-415)**2 <= 10**2] = 0
    # The markers span both shoulders and the center, with three empty
    # rows (426..428) between the cluster and the actual horizontal border.
    top, center = reader._detect_bar_top_and_center(image, 570, 634.5, 429)
    assert top == pytest.approx(430.5, abs=1.5)
    assert center == pytest.approx(570, abs=1)


@pytest.mark.parametrize("hint_y", [607, 631])
def test_white_gap_cannot_become_a_bar_tip_or_join_neighbouring_bars(hint_y):
    image = thick_panel()
    found = reader._detect_bar_top_and_center(image, 232, 634.5, hint_y)
    assert found is None
    # Equal-height filled bars offer plausible top edges on BOTH shoulders.
    # The persistent white gap still rules out the putative wide body.
    image[603:629, 180:226] = 175
    image[500:603, 180:226] = 255
    assert reader._detect_bar_top_y(image, 232, 634.5, hint_y) is None


def test_white_gap_preserves_the_short_bar_model_estimate(tmp_path):
    path = tmp_path / "enlarged.png"
    image = thick_panel()
    Image.fromarray(image).save(path)
    ticks = [{"value": 100-i*20, "y_ratio": y/972} for i, y in enumerate(
        [168.5, 261.5, 354.5, 448.5, 541.5, 634.5])]
    point = dict(category="AON/LV", series="SCoR2-/-", value_source="axis_position",
                 position_x_ratio=232/704, position_y_ratio=.6245, review_status="ok")
    obs = dict(chart_type="grouped_bar", points=[point], y_axis=dict(scale="linear", ticks=ticks))
    info = reader.refine_bar_y_ratios_with_cv(path, obs)
    assert (info["ticks_refined"], info["points_skipped"]) == (6, 1)
    assert point["position_y_ratio"] == pytest.approx(.6245, abs=.0001)
    assert point["review_status"] == "ok" and "cv_position_y_ratio" not in point


@pytest.mark.parametrize("x_hint", [.80, None])
def test_small_axis_shift_is_kept_when_there_is_no_bar(tmp_path, x_hint):
    image = thick_panel(height=1040)
    path = tmp_path / "small-shift.png"
    Image.fromarray(image).save(path)
    axis, = reader._bar_axes(image[:, :, 0])
    ticks = [{"value": 100 - 20*i, "y_ratio": y/1040 + .015} for i, y in enumerate(axis["tick_ys"])]
    point = {"category": "A", "series": "B", "axis_id": "main", "value_source": "axis_position",
             "position_x_ratio": x_hint, "position_y_ratio": .59}
    obs = {"chart_type": "bar", "points": [point], "y_axis": {"scale": "linear", "ticks": ticks}}
    info = reader.refine_bar_y_ratios_with_cv(path, obs)
    assert (info["ticks_refined"], info["points_refined"], info["points_skipped"]) == (6, 0, 1)
    assert point["vlm_position_y_ratio"] == .59
    assert point["position_y_ratio"] == pytest.approx(.575, abs=.0001)
    assert "cv_position_y_ratio" not in point
