"""Image geometry, inventory semantics and automatic source selection are independent."""
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook
from PIL import Image

from backend import app, chart_upload, cwh_integration, workbook_candidates as wc
from backend.cwh_reader.enhance import enhance_image


DATA = Path(__file__).resolve().parents[2] / "数据集"
CLASSES = ["Specialized metabolism", "Carbohydrates", "Fatty acids and lipids", "Amino acids",
           "Cofactors", "Hormones", "Energy metabolism", "Nucleotides", "Inorganic nutrients",
           "Detoxification", "Redox", "Amines and polyamines", "Intermediate metabolism", "Others"]
COUNTS = [242, 211, 198, 193, 168, 129, 128, 110, 55, 46, 37, 33, 31, 34]


def inventory_rule(labels, sheet="Table S5"):
    return dict(mode="count_distinct", sheet=sheet, header_row=2, category_col="C", id_col="A",
                filter_col="D", filter_equals="Y", categories=labels, reason="实验验证基因分类")


def chart_points(labels, values):
    return [dict(category=c, series="单系列", unit="genes", image_unit="genes", chart_value=v,
                 status="recognized", chart_type="bar", value_source="printed")
            for c, v in zip(labels, values)]


def test_auto_inventory_compares_selected_records_and_preserves_exact_cells(monkeypatch):
    book = Workbook()
    ws = book.active
    ws.title = "Table S5"
    ws.append(["Inventory"])
    ws.append(["Gene", "EC number", "Class", "With experimental evidence"])
    for row in [("a", 72591, "Redox, Hormones", "Y"), ("a", 72591, "Redox", "Y"),
                ("b", 57111, "Redox", "Y"), ("c", 31723, "Hormones", "N")]:
        ws.append(row)
    out = BytesIO()
    book.save(out)
    blob = out.getvalue()
    labels = ["Redox", "Hormones"]
    points = chart_points(labels, [2, 1])
    chart = dict(chart_title="Metabolism", image_unit="genes", chart_types=["bar"],
                 chart_legend_series=[], value_axis_title="Number of genes")
    monkeypatch.setattr(wc.providers, "get_config", lambda _: {"id": "codex-session"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda _: "")

    def proposal(_provider, _key, messages):
        prompt = messages[-1]["content"]
        assert "count_distinct" in prompt and "With experimental evidence" in prompt
        assert "72591" not in prompt and "57111" not in prompt and "31723" not in prompt
        return {"candidates": [inventory_rule(labels)], "review_reason": None}

    monkeypatch.setattr(wc, "_request_structure", proposal)
    def select():
        return chart_upload._analyze_workbook(chart, points, blob, None, None, None, True)

    result = select()
    assert result["selection_source"] == "AI自动匹配"
    assert [r["value"] for r in result["standard_rows"]] == [2, 1]
    assert [r["source_rows"] for r in result["standard_rows"]] == [[3, 5], [3]]
    assert result["metric"]["value"] == 1
    assert [r["source_cell"] for r in result["comparison"]] == ["A3, A5", "A3"]
    assert all(r["comparison_status"] == "matched" for r in result["comparison"])
    points[0]["chart_value"] = 7
    mismatch = select()
    assert mismatch["metric"]["numerator"] == 1
    assert mismatch["comparison"][0]["comparison_status"] == "different"
    points[0]["chart_value"] = 2
    chart["chart_title"] = "Genes with experimental evidence"
    assert select()["metric"]["display"].startswith("2/2")
    assert chart_upload._normalized_chart_unit("", "Number of genes") == "genes"

    rules = [dict(sheet=name, unit="genes", headers={"value": header})
             for name, header in (("wrong", "EC number"), ("one", "Count"), ("two", "Count"))]
    rows = result["standard_rows"]
    def extract(rule):
        return rule, [dict(r, value=100 if rule["sheet"] == "two" else r["value"]) for r in rows], True
    assert chart_upload._auto_source_rule(rules[:2], extract, chart, points, None)[0] == rules[1]
    assert chart_upload._auto_source_rule(rules, extract, chart, points, None)[0] is None


def local_sample(path):
    if not path.is_file():
        pytest.skip(f"Local publication sample unavailable: {path.name}")
    return path


@pytest.mark.parametrize("enhanced", [False, True])
@pytest.mark.parametrize("gene_panel", [True, False], ids=["617125-B", "642752-E"])
def test_real_panel_from_crop_through_csv(monkeypatch, tmp_path, gene_panel, enhanced):
    if gene_panel:
        code, raw = "617125", (16, 443, 803, 1072)
        siblings = [(0, 0, 650, 421), (689, 0, 1150, 990), (0, 975, 812, 1599)]
        xs = [.2 + i*.05 for i in range(14)]
        ys = [.029,.077,.104,.107,.149,.3,.3,.35,.7,.75,.78,.79,.79,.78]
        ticks, ratios = [0,50,100,150,200], [.85,.725,.6,.475,.35]
        labels, title, unit = CLASSES, "Number of genes", ""
    else:
        code, raw = "642752", (1151, 0, 1596, 366)
        siblings = [(880, 0, 1220, 380), (1200, 470, 1599, 866)]
        xs, ys = [.4,.555,.708,.86], [.61,.61,.39,.54]
        ticks, ratios = [1.5,1,.5,0,-.5], [.16,.30,.44,.59,.73]
        labels, title, unit = ["+/+ sham", "-/- sham", "+/+ I/R", "-/- I/R"], "Troponin-1", "ng/mL"
    monkeypatch.setattr(app, "_source_image_ocr_boxes", lambda _: [])
    with Image.open(local_sample(DATA / "figures" / f"{code}v2_fig1.png")) as image:
        def normalized(box):
            return [p / size for p, size in zip(box, image.size * 2)]
        crop, geometry = app._boundary_aware_crop(image, normalized(raw),
            [dict(id=str(i), box=normalized(b)) for i, b in enumerate(siblings)], "target", ["bar"])
    left, _, right, bottom = geometry["crop_pixel_box"]
    if gene_panel:
        assert 628 < right < 700 and 930 < bottom < 975
    else:
        assert 1205 < left < 1230 and bottom >= 427
    path = tmp_path / "crop.png"
    crop.save(path)
    if enhanced:
        path = Path(enhance_image(path, tmp_path / "enhanced")["enhanced_path"])
    points = [dict(category=c, series="", value_source="axis_position", confidence="high",
                   review_status="ok", position_x_ratio=x, position_y_ratio=y)
              for c, x, y in zip(labels, xs, ys)]
    observation = dict(chart_type="bar", points=points, y_unit=unit, y_label=title,
                       y_axis=dict(scale="linear", ticks=[dict(value=v, y_ratio=r) for v,r in zip(ticks, ratios)]))
    data = path.read_bytes()
    rows, readings, observation = cwh_integration.read_observation(data, "target", observation)
    info, rows = chart_upload._package_chart_readings(data, "target", rows, readings, observation)
    cv = observation["cv_refinement"]
    assert cv["ticks_refined"] == 5
    if gene_panel:
        assert cv["points_refined"] == 14 and all(r["status"] == "recognized" for r in rows)
        assert [r["chart_value"] for r in rows] == pytest.approx(COUNTS, abs=2)
        assert info["image_unit"] == "genes"
    else:
        assert cv["points_refined"] == 4 and observation["y_axis"]["baseline_value"] == 0
        assert observation["bar_statistic_evidence"] == "scatter_mean_and_symmetric_caps"
        assert rows[1]["chart_value"] == pytest.approx(.01181, abs=.004)
        assert rows[1]["status"] == "recognized" and rows[1]["position"] is not None
        assert [rows[i]["chart_value"] for i in (0, 2, 3)] == pytest.approx([.0617,.7063,.2429], abs=.015)
        blob = local_sample(DATA / "source" / "642752_file02.xlsx").read_bytes()
        sheets = wc.inspect_workbook(blob, chart_labels=labels, bar_labels=set(labels))
        rule = dict(sheet="Sheet1", header_row=1, data_start_row=14, data_end_row=17,
                    category_col="C", value_col="D", unit=unit, reason="Troponin-1",
                    category_aliases={label: "Troponin-1 SCoR2" + label for label in labels})
        rule = wc.validate_candidate(rule, sheets, blob=blob)
        extract = lambda item: wc.extract_standard_rows(blob, item, sheets)
        assert chart_upload._auto_source_rule([rule], extract, info, rows, None)[0] == rule
        result = chart_upload._complete_workbook(info, rows, blob, rule, sheets, None, "AI自动匹配")
        assert [r["source_cell"] for r in result["comparison"]] == ["D14", "D15", "D16", "D17"]
        assert [r["chart_category"] for r in result["comparison"]] == labels
        assert result["comparison"][1]["comparison_status"] == "matched"


def test_real_inventory_count_matches_audited_records():
    blob = local_sample(DATA / "source" / "617125_file31.xlsx").read_bytes()
    sheets = wc.inspect_workbook(blob, chart_labels=CLASSES, bar_labels=set(CLASSES))
    assert "count_distinct" in wc._prompt(sheets, CLASSES, "", value_axis_title="Number of genes")
    _, rows, complete = wc.extract_standard_rows(blob, inventory_rule(CLASSES), sheets)
    assert complete and [r["value"] for r in rows] == COUNTS
    assert all(len(set(r["source_rows"])) == r["value"] for r in rows)


def test_ldh_f_reads_its_four_bar_strokes_instead_of_the_scatter_marks(tmp_path):
    labels = ["+/+ sham", "-/- sham", "+/+ I/R", "-/- I/R"]
    with Image.open(local_sample(DATA / "figures" / "642752v2_fig1.png")) as image:
        path = tmp_path / "panel-f.png"
        image.crop((5, 419, 352, 868)).save(path)
    path = Path(enhance_image(path, tmp_path / "enhanced")["enhanced_path"])
    obs = dict(panel_label="F", chart_type="bar", y_label="LDH", y_unit="U/mL",
               y_axis=dict(scale="linear", ticks=[dict(value=v, y_ratio=y) for v, y in
                           [(0, .736), (.5, .558), (1, .378), (1.5, .197)]]),
               points=[dict(category=c, series="", value_source="axis_position", review_status="ok",
                            confidence="high", position_x_ratio=x, position_y_ratio=y) for c, x, y in
                       zip(labels, [.37, .54, .70, .86], [.705, .713, .555, .66])])
    rows, _, measured = cwh_integration.read_observation(path.read_bytes(), "F", obs)
    assert measured["cv_refinement"]["ticks_refined"] == 4
    assert measured["cv_refinement"]["image_size"] == {"width":694, "height":898}
    assert all(r["unit"] == "U/mL" and r["status"] == "recognized" for r in rows)
    # Centers of the printed horizontal strokes, measured on the 694 x 898 crop.
    assert [r["position"]["y"]*898 for r in rows] == pytest.approx([632, 639, 500, 595], abs=1.5)
    assert [r["position"]["x"]*694 for r in rows] == pytest.approx([258, 370, 482, 594], abs=1.5)
    assert [r["chart_value"] for r in rows] == pytest.approx([.088, .066, .498, .203], abs=.005)


def test_online_signed_axis_with_shifted_x_and_two_summary_columns(monkeypatch, tmp_path):
    from copy import deepcopy
    from PIL import ImageDraw
    from backend.cwh_reader.chart_reader import refine_bar_y_ratios_with_cv
    labels = ["+/+ sham", "-/- sham", "+/+ I/R", "-/- I/R"]
    path = tmp_path / "panel.png"
    with Image.open(local_sample(DATA / "figures" / "642752v2_fig1.png")) as image:
        image.crop((1232, 0, 1600, 444)).save(path)
    path = enhance_image(path, tmp_path / "enhanced")["enhanced_path"]
    points = [dict(category=c, series="", value_source="axis_position", confidence="high",
                   review_status="ok", position_x_ratio=x, position_y_ratio=y)
              for c,x,y in zip(labels, [.27,.45,.63,.81], [.54,.55,.36,.48])]
    payload = dict(chart_type="bar", points=points, y_axis=dict(scale="linear", ticks=[
        dict(value=v, y_ratio=r) for v,r in zip([1.5,1,.5,0,-.5],[.125,.27,.415,.56,.705])]))
    original = deepcopy(payload)
    cv = refine_bar_y_ratios_with_cv(path, payload)
    assert cv["ticks_refined"] == 5 and cv["points_refined"] == 4
    assert [p["position_x_ratio"] for p in points] == pytest.approx([.378,.537,.697,.858], abs=.01)
    assert points[0]["cv_position_y_ratio"] == pytest.approx((503-.0617*255)/888, abs=.004)
    assert points[1]["position_y_ratio"] == pytest.approx((503-.0118*255)/888, abs=.002)
    assert points[1]["review_status"] == "ok"

    blob = local_sample(DATA / "source" / "642752_file02.xlsx").read_bytes()
    info = dict(chart_title="未知", value_axis_title="Troponin-I", chart_types=["bar"],
                image_unit="ng/mL", chart_legend_series=[], observation={"panel_label": "E"})
    bars = [{**p,"unit":"ng/mL","image_unit":"ng/mL"} for p in chart_points(labels, [.06,None,.71,.25])]
    rule = dict(sheet="Sheet1", header_row=1, data_start_row=14, data_end_row=17, category_col="C",
                value_col="D", category_aliases={c:"Troponin-1 SCoR2"+c for c in labels}, unit="ng/mL", reason="面板E")
    monkeypatch.setattr(wc.providers, "get_config", lambda _: {"id":"codex-session"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda _: "")
    def propose(provider, key, messages):
        prompt = messages[-1]["content"]
        assert "图未标明统计量也要定位行" in prompt and "0.7063" not in prompt
        return {"candidates":[rule], "review_reason":None}
    monkeypatch.setattr(wc, "_request_structure", propose)
    result = chart_upload._analyze_workbook(info, bars, blob, None, None, None, True)
    assert result["metric"]["value"] is None and len(result["comparison"]) == 4
    for i, r in enumerate(result["comparison"],14):
        assert [a["source_cell"] for a in r["source_alternatives"]] == [f"D{i}", f"F{i}"]
        assert r["absolute_error"] is None and r["relative_error"] is None
    assert "statistic" in result["standard_csv"]

    info["observation"]["bar_statistic_evidence"] = payload["bar_statistic_evidence"]
    bars[1].update(chart_value=.01155, status="recognized")
    result = chart_upload._analyze_workbook(info, bars, blob, None, None, None, True)
    assert [r["source_cell"] for r in result["comparison"]] == ["D14", "D15", "D16", "D17"]
    assert all(r["comparison_status"] == "matched" for r in result["comparison"])

    # Move only the upper whisker cap. The three dots and zero line remain,
    # but their mean no longer agrees with the asymmetric whisker midpoint.
    with Image.open(path) as picture:
        changed = picture.convert("RGB")
    x = round(points[1]["position_x_ratio"] * changed.width)
    y = round(points[1]["whisker_measurement"]["cap_y_px"][0])
    draw = ImageDraw.Draw(changed)
    for side in (-1, 1):
        a, b = sorted((x+side*10, x+side*24))
        draw.rectangle((a, y-5, b, y+5), fill="white")
    draw.line((x-20, y-18, x+20, y-18), fill=(190, 0, 75), width=4)
    draw.line((x, y-18, x, y), fill=(190, 0, 75), width=3)
    altered_path = tmp_path / "asymmetric.png"
    changed.save(altered_path)
    original["bar_statistic_evidence"] = "scatter_mean_and_symmetric_caps"
    refine_bar_y_ratios_with_cv(altered_path, original)
    assert "bar_statistic_evidence" not in original
    assert original["points"][1]["position_y_ratio"] is None


def test_inventory_resolves_unique_header_names_from_model():
    blob = local_sample(DATA / "source" / "617125_file31.xlsx").read_bytes()
    sheets = wc.inspect_workbook(blob, chart_labels=CLASSES, bar_labels=set(CLASSES))
    rule = dict(inventory_rule(CLASSES), category_col="Class", id_col="Gene", filter_col="With experimental evidence")
    confirmed = wc.validate_candidate(rule, sheets)
    assert [confirmed[k] for k in ("id_col","category_col","filter_col")] == ["A","C","D"]


def test_ldh_panel_reports_both_source_values_outside_tolerance_without_rescaling():
    blob = local_sample(DATA / "source" / "642752_file02.xlsx").read_bytes()
    labels = ["+/+ sham", "-/- sham", "+/+ I/R", "-/- I/R"]
    sheets = wc.inspect_workbook(blob, chart_labels=labels, bar_labels=set(labels))
    rule = dict(sheet="Sheet1", header_row=1, data_start_row=18, data_end_row=21, category_col="C",
                value_col="D", category_aliases={c: "LDH SCoR2"+c for c in labels}, unit="U/mL", reason="1F LDH")
    points = [{**p, "chart_id":"F", "unit":"U/mL"} for p in chart_points(labels, [.1, .08, .51, .21])]
    chart = dict(chart_title="LDH", chart_types=["bar"], value_axis_title="LDH", image_unit="U/mL")
    def compare():
        return chart_upload._summary_comparison(chart, points, blob, rule, sheets, {"mean":"D","median":"F"})
    result = compare()
    assert result["metric"]["value"] is None and "4 行与两列数值均不符" in result["metric"]["display"]
    for i, row in enumerate(result["comparison"], 18):
        assert row["both_summary_values_differ"]
        assert [a["source_cell"] for a in row["source_alternatives"]] == [f"D{i}", f"F{i}"]
    points[0]["chart_value"] = 1
    points[1].update(chart_value=None, status="review")
    rows = compare()["comparison"]
    assert not rows[0].get("both_summary_values_differ") and not rows[1].get("both_summary_values_differ")


def test_tight_online_panel_retains_rotated_axis_title(monkeypatch):
    monkeypatch.setattr(app, "_source_image_ocr_boxes", lambda _: [])
    with Image.open(local_sample(DATA / "figures" / "642752v2_fig1.png")) as image:
        _, geometry = app._boundary_aware_crop(image, [.8,0,1,.45],
            [{"id":"D", "box":[.6,0,.8,.45]}], "E", ["bar"])
    assert 1212 <= geometry["crop_pixel_box"][0] <= 1221


def test_inventory_structure_ids_handle_competing_populations(monkeypatch):
    blob = local_sample(DATA / "source" / "617125_file31.xlsx").read_bytes()
    info = dict(chart_title="未知", value_axis_title="Number of genes", chart_types=["bar"],
                image_unit="genes", chart_legend_series=[])
    monkeypatch.setattr(wc.providers, "get_config", lambda _: {"id":"codex-session"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda _: "")
    def propose(provider, key, messages):
        prompt = messages[-1]["content"]
        assert "I1-all" in prompt and "I1-D" in prompt and '"rule_id"' in prompt
        return {"candidates":[{"rule_id":"I1-all"}, {"rule_id":"I1-D"}], "review_reason":"图中未说明统计范围"}
    monkeypatch.setattr(wc, "_request_structure", propose)
    result = chart_upload._analyze_workbook(info, chart_points(CLASSES, COUNTS), blob, None, None, None, True)
    assert [r["value"] for r in result["comparison"]] == COUNTS
    assert result["metric"]["value"] == 1 and result["candidate"]["filter_col"] == "D"
