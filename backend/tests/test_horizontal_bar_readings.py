import csv
from io import BytesIO, StringIO

import pytest
from openpyxl import Workbook
from PIL import Image, ImageDraw

from backend import chart_upload, cwh_integration, workbook_candidates
from backend.app import _graphics_continuing_at_crop_edges


def picture():
    img = Image.new("RGB", (400, 170), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 119, 56), fill="#758ea4")
    draw.rectangle((240, 90, 319, 106), fill="#758ea4")
    stream = BytesIO()
    img.save(stream, format="PNG")
    return stream.getvalue()


def test_horizontal_endpoints_use_their_own_x_ticks_and_original_display_coordinates():
    def axis(left, right, upper):
        return {"scale":"linear", "ticks":[{"value":0,"x_ratio":left},{"value":upper,"x_ratio":right}]}
    def point(key, x, y):
        return {"axis_id":key, "category":"Group", "series":key, "value_source":"axis_position",
                "position_x_ratio":x, "position_y_ratio":y, "review_status":"ok","confidence":"high"}
    observation = {"chart_type":"bar","bar_orientation":"horizontal","x_unit":"%",
                   "y_label":"Methods","x_axes":{"ARI":axis(.1,.45,70),"NMI":axis(.6,.95,35)},
                   "points":[point("ARI",.31,.28),point("NMI",.79,.58),point("absent",.3,.6)]}
    rows, _, result = cwh_integration.read_observation(picture(), "B", observation)
    assert result["cv_refinement"]["points_refined"] == 2
    for row, x, value, title in zip(rows, [.3,.8], [40,20], ["ARI","NMI"]):
        assert row["chart_value"] == pytest.approx(value)
        assert row["position"]["x"] == x
        assert row["axis"]["value_axis"] == "x"
        assert row["value_axis_title"] == title and row["unit"] == "%"
    assert rows[2]["chart_value"] is None


def test_horizontal_facet_id_does_not_hide_shared_proportion_axis():
    title = "Proportion of Phenotypic Variance Explained"
    axis = {"scale": "linear", "ticks": [{"value": 0, "x_ratio": .1}, {"value": 1, "x_ratio": .45}]}
    point = {"axis_id": "Moisture", "category": "Env", "series": "Moisture",
             "position_x_ratio": .3, "position_y_ratio": .28, "value_source": "axis_position",
             "confidence": "high", "review_status": "ok"}
    observation = {"chart_type": "bar", "bar_orientation": "horizontal", "x_label": title,
                   "x_axes": {"Moisture": axis}, "points": [point]}
    rows, readings, obs = cwh_integration.read_observation(picture(), "B", observation)
    chart, points = chart_upload._package_chart_readings(picture(), "B", rows, readings, obs)
    assert chart["value_axis_title"] == title
    assert chart["image_unit"] == points[0]["unit"] == "proportion"
    assert points[0]["axis"]["axis_id"] == "Moisture"


def test_horizontal_tip_outside_ticks_uses_its_own_scale_unless_invalid():
    axis = {"scale":"Linear","ticks":[{"value":0,"x_ratio":.1},{"value":1,"x_ratio":.25}]}
    pt = {"value_source":"axis_position","category":"one","position_y_ratio":.28,"position_x_ratio":.31,
          "review_status":"ok","confidence":"medium"}
    observation = {"chart_type":"bar","bar_orientation":"horizontal","x_axis":axis,"points":[pt]}
    rows, _, _ = cwh_integration.read_observation(picture(), "B", observation)
    # The bar extends from pixel 40 to 120. Its last labelled tick is at pixel 100.
    assert rows[0]["position"]["x"] == pytest.approx(.3)
    assert rows[0]["chart_value"] == pytest.approx(4 / 3)
    assert rows[0]["tick_extrapolated"] and rows[0]["status"] == "recognized"
    exported = next(csv.DictReader(StringIO(chart_upload.chart_data_csv(rows))))
    assert exported["tick_extrapolated"] == "true"
    axis["ticks"].append({"value":1.001,"x_ratio":.25})
    rows, _, _ = cwh_integration.read_observation(picture(), "B", observation)
    assert rows[0]["chart_value"] is None
    assert not rows[0]["tick_extrapolated"]


def test_exact_zero_tick_is_zero_even_when_other_printed_ticks_have_pixel_roundoff():
    obs = {"chart_type":"bar","y_axis":{"scale":"linear","ticks":[{"value":0,"y_ratio":.8},
           {"value":50,"y_ratio":.501},{"value":100,"y_ratio":.2}]},"points":[
           {"category":"one","position_x_ratio":.5,"position_y_ratio":.8,"value_source":"axis_position",
            "confidence":"high","review_status":"ok"}]}
    rows, _, _ = cwh_integration.read_observation(picture(), "C", obs)
    assert rows[0]["chart_value"] == 0


def test_zero_height_follows_its_own_cv_tick_across_an_imperfect_affine_fit():
    image = Image.new("RGB", (240, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.line((40, 30, 40, 150), fill="black", width=2)
    draw.line((40, 150, 215, 150), fill="black", width=2)
    for y in (30, 70, 110, 150):
        draw.line((34, y, 40, y), fill="black", width=2)
    encoded = BytesIO()
    image.save(encoded, format="PNG")
    ratios = (.78, .565, .379, .17)
    obs = {"chart_type": "bar", "y_axis": {"scale": "linear", "ticks": [
        {"value": i * 20, "y_ratio": y} for i, y in enumerate(ratios)
    ]}, "points": [{"category": "None", "position_x_ratio": .5,
                    "position_y_ratio": ratios[0], "value_source": "axis_position",
                    "confidence": "high", "review_status": "ok"}]}
    rows, _, result = cwh_integration.read_observation(encoded.getvalue(), "C", obs)
    assert result["cv_refinement"]["ticks_refined"] == 4
    assert rows[0]["chart_value"] == 0
    assert rows[0]["position"]["y"] == pytest.approx(obs["y_axis"]["ticks"][0]["y_ratio"])


def test_auxiliary_numbers_inside_bars_are_checked_against_physical_caps():
    image = Image.new("RGB",(320,240),"white")
    d = ImageDraw.Draw(image)
    d.line((48,30,48,190),fill="black",width=2)
    d.line((48,190,285,190),fill="black",width=2)
    ys = [190,150,110,70,30]
    for y in ys:
        d.line((43,y,48,y),fill="black",width=2)
    for x,top in [(105,54),(193,102)]:
        d.rectangle((x-20,top,x+20,189),fill="#77a935",outline="black")
        d.rectangle((x-13,top+12,x+12,top+24),fill="white")
        d.text((x-11,top+12),"0.77",fill="black")
    buf = BytesIO()
    image.save(buf,format="PNG")
    points = [{"category":str(x), "printed_value":.77, "position_x_ratio":x/320,
               "position_y_ratio":y/240,"confidence":"high","review_status":"ok","value_source":"printed_label"}
              for x,y in [(105,71),(193,119)]]
    obs = {"chart_type":"bar","y_axis":{"scale":"linear",
           "ticks":[{"value":5*i,"y_ratio":y/240} for i,y in enumerate(ys)]},"points":points}
    rows,_,_ = cwh_integration.read_observation(buf.getvalue(),"B",obs)
    assert [r["chart_value"] for r in rows] == pytest.approx([17,11],abs=.15)
    assert [r["position"]["y"]*240 for r in rows] == pytest.approx([54,102],abs=1)
    assert all(r["value_source"] == "estimated" and r["status"] == "recognized" for r in rows)
    assert all(p["annotation_value"] == .77 for p in points)


def test_structural_preview_retains_chart_printed_treatment_only():
    wb = Workbook()
    ws = wb.active
    ws.append(["Spiol TMPAC 100 mM", "PhoX 2 mM + sample 765432"])
    ws.append([123.456, 3.14159])
    buf = BytesIO()
    wb.save(buf)
    sheets = workbook_candidates.inspect_workbook(buf.getvalue(), bar_labels={"TMPAC 100 mM","PhoX 2 mM"})
    text = str(sheets)
    assert "Spiol TMPAC 100 mM" in text and "PhoX 2 mM" in text
    assert all(x not in text for x in ("765432","123.456","3.14159"))


def test_large_panel_edge_check_reads_only_thin_strips_and_preserves_crossings(monkeypatch):
    img = Image.new("RGB", (2000, 1200), "white")
    draw = ImageDraw.Draw(img)
    draw.line((140, 280, 230, 280), fill="black", width=7)
    draw.line((900, 980, 900, 1030), fill="black", width=9)
    original = Image.Image.convert
    def check_extent(self, *args, **kwargs):
        assert min(self.size) <= 12
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Image.Image, "convert", check_extent)
    assert _graphics_continuing_at_crop_edges(img, (200,100,1800,1000)) == ["left","bottom"]
    assert _graphics_continuing_at_crop_edges(img, (0,0,2000,1200)) == []


def test_oversized_source_preserves_completed_image_reading(monkeypatch):
    def limited(*args, **kwargs):
        raise workbook_candidates.WorkbookSizeLimitError("工作表 Table S10 超过处理范围")
    monkeypatch.setattr(chart_upload, "_select_workbook", limited)
    chart = {"chart_title":"投票", "chart_type":"bar"}
    rows = [{"series":"单系列","category":"A","chart_value":4}]
    result = chart_upload._analyze_workbook(chart, rows, b"", None, None, None, True)
    assert result["status"] == "source_unresolved" and result["chart_rows"] == rows
    assert "Table S10" in result["metric"]["note"] and result["comparison"] == []


@pytest.mark.parametrize("total, valid", [(7, True), (9, False)])
def test_survey_response_percent_requires_same_question_total_and_exact_source_cells(total, valid):
    wb = Workbook()
    ws = wb.active
    for row in [["Q9. The visits made me more likely to apply"],["Options","Responses"],
                ["Agree",4],["Neither Agree nor Disagree",3],["Total",total]]:
        ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    labels = ["Agree","Neither"]
    blob = buf.getvalue()
    sheets = workbook_candidates.inspect_workbook(blob, bar_labels=set(labels))
    rules = workbook_candidates._response_rules(sheets, labels, "%", "The visits made me more likely to apply")
    assert len(rules) == 1
    assert not workbook_candidates._response_rules(sheets, labels, "%", "A different question")
    rule = next(iter(rules.values()))
    if valid:
        _, rows, complete = workbook_candidates.extract_standard_rows(blob, rule, sheets)
        assert complete and [r["category"] for r in rows] == labels
        assert [r["source_cell"] for r in rows] == ["B3 / B5","B4 / B5"]
        assert [r["value"] for r in rows] == pytest.approx([400/7,300/7])
    else:
        with pytest.raises(workbook_candidates.WorkbookCandidateError, match="合计不符"):
            workbook_candidates.extract_standard_rows(blob, rule, sheets)
