import io

import numpy as np
import pytest
from openpyxl import Workbook

from backend import chart_upload, workbook_candidates as wc
from backend.cwh_reader import bar_rectangles


def as_bytes(book):
    b = io.BytesIO()
    book.save(b)
    return b.getvalue()


@pytest.mark.parametrize("start,end,expected,extrapolated", [
    (.7, .38, .4, False), (.95, .38, .7125, True), (.7, .06, .8, True),
    (None, .38, None, False), (.7, None, None, False), (1.01, .38, None, False),
])
def test_stacked_segment_requires_two_calibrated_edges(tmp_path, start, end, expected, extrapolated):
    import csv
    from backend.cwh_reader import chart_reader

    point = dict(category="A", series="black", confidence="high", review_status="ok",
                 value_source="axis_position", position_x_ratio=.5, position_y_ratio=end,
                 segment_start_ratio=start)
    chart = dict(chart_type="stacked_bar", points=[point], y_axis=dict(scale="linear",
                 ticks=[dict(value=0, y_ratio=.9), dict(value=1, y_ratio=.1)]))
    result = chart_reader.refine_bar_y_ratios_with_cv(tmp_path / "unused", chart)
    assert not result["applied"] and point["position_y_ratio"] == end
    path = tmp_path / "chart.csv"
    chart_reader.chart_json_to_csv(chart, path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        row = next(csv.DictReader(f))
    assert row["tick_extrapolated"] == ("true" if extrapolated else "")
    if expected is None:
        assert row["review_status"] == "review" and not row["value"]
    else:
        assert row["review_status"] == "ok" and float(row["value"]) == pytest.approx(expected)


def test_truncated_structure_retry_preserves_segment_start(monkeypatch):
    import json
    from backend import cwh_integration as reader

    compact = {"chart_type": "stacked_bar", "points": [["A", "black", "", .3, .4,
                                                       None, "high", "ok", .8]]}
    replies = iter([dict(ok=True, content="{}"), dict(ok=True, finish_reason="length"),
                    dict(ok=True, content=json.dumps(compact))])
    monkeypatch.setattr(reader.providers, "get_config", lambda _: {"id": "codex-session"})
    monkeypatch.setattr(reader.providers, "get_api_key", lambda _: None)
    monkeypatch.setattr(reader.ai, "chat", lambda *args, **kwargs: next(replies))
    monkeypatch.setattr(reader, "_horizontal_grid_boxes", lambda _: [])
    monkeypatch.setattr(reader, "read_observation", lambda image, id, obs, **kw: obs)
    point = reader.read_crop(b"image", "A")["points"][0]
    assert point["segment_start_ratio"] == .8 and point["position_y_ratio"] == .4


def test_missing_single_series_category_survives_an_incomplete_reread(monkeypatch):
    import json
    from backend import cwh_integration as reader

    observation = {"chart_type": "bar", "categories": ["A", "B"], "points": [
        {"category": "B", "series": "", "position_y_ratio": .3}]}
    replies = iter([json.dumps(observation)] * 2)
    monkeypatch.setattr(reader.providers, "get_config", lambda _: {"id": "codex-session"})
    monkeypatch.setattr(reader.providers, "get_api_key", lambda _: None)
    monkeypatch.setattr(reader.ai, "chat", lambda *a, **kw: dict(ok=True, content=next(replies)))
    monkeypatch.setattr(reader, "read_observation", lambda image, id, obs, **kw: obs)
    missing = reader.read_crop(b"image", "A")["points"][1]
    assert missing["category"] == "A" and missing["review_status"] == "review"
    assert missing.get("position_y_ratio") is None


def test_other_large_sheet_does_not_hide_a_valid_source(monkeypatch):
    w = Workbook()
    w.active.title = "Markers"
    w.active["A15"] = "x"
    s = w.create_sheet("Variance")
    s.append(["Trait","Source","PVE"])
    s.append(["Moisture","Env",.783])
    blob = as_bytes(w)
    monkeypatch.setattr(wc, "MAX_ROWS", 10)
    sheets = wc.inspect_workbook(blob, bar_labels={"Moisture","Env"})
    rule = dict(sheet="Variance", header_row=1, data_start_row=2, data_end_row=2,
                category_col="B", series_col="A", value_col="C", reason="joint labels")
    _, rows, complete = wc.extract_standard_rows(blob, rule, sheets)
    assert complete and (rows[0]["source_cell"],rows[0]["value"]) == ("C2",.783)
    with pytest.raises(wc.WorkbookSizeLimitError):
        wc.validate_candidate(dict(rule,sheet="Markers"), sheets, blob=blob)


@pytest.mark.parametrize("header,category_col,value_col", [(24_999, "A", "B"), (3, "DW", "DX")])
def test_bar_source_beyond_old_sheet_bounds(header, category_col, value_col):
    w = Workbook()
    ws = w.active
    ws[f"{category_col}{header}"] = "Category"
    ws[f"{value_col}{header}"] = "Mean"
    n = header + 1
    ws[f"{category_col}{n}"] = "Target"
    ws[f"{value_col}{n}"] = 456.987
    blob = as_bytes(w)
    sheets = wc.inspect_workbook(blob, chart_labels=["Target"], bar_labels={"Target"})
    cells = {c["cell"]: c["text"] for row in sheets[0]["preview"] for c in row["cells"]}
    assert cells[f"{value_col}{n}"] == "<numeric>"
    rule = dict(sheet=ws.title, header_row=header, data_start_row=n, data_end_row=n,
                category_col=category_col, value_col=value_col, reason="visible category")
    _, rows, complete = wc.extract_standard_rows(blob, rule, sheets)
    assert complete and [(r["source_cell"], r["value"]) for r in rows] == [(f"{value_col}{n}", 456.987)]


def test_bar_source_bounded_area_keeps_other_sheets():
    w = Workbook()
    w.active["DX100000"] = "far corner"
    w.create_sheet("Values").append(["category", "mean"])
    large, small = wc.inspect_workbook(as_bytes(w), bar_labels=set())
    assert "1200000" in large["unavailable_reason"] and large["preview"] == []
    assert small["preview"]


def test_caption_counts_share_an_address_and_mask_the_counts():
    w = Workbook()
    ws = w.active
    ws.title = "Legend"
    ws["A1"] = "220 DEGs regulated by E2-independent ESR1 and 268 DEGs regulated by E2-dependent ESR1 (FPKM > 1)"
    labels = ["E2-independent DEGs","E2-dependent DEGs"]
    blob = as_bytes(w)
    sheets = wc.inspect_workbook(blob, bar_labels=set(labels+["单系列"]))
    prompt = wc._prompt(sheets,labels,"","",chart_types=["bar"],value_axis_title="No. of genes")
    assert "220" not in prompt and "268" not in prompt and "A1" in prompt
    rule, = wc._caption_rules(sheets, labels, "No. of genes").values()
    points = [{"category":name, "series":"单系列", "chart_value":value, "status":"recognized"}
              for name,value in zip(labels,(220.1,268.01))]
    verified, reason = chart_upload._auto_source_rule([rule],lambda c:wc.extract_standard_rows(blob,c,sheets),
                                                   {"value_axis_title":"No. of genes"},points,None)
    assert verified == rule and not reason
    _, rows, complete = wc.extract_standard_rows(blob,rule,sheets)
    assert complete and [(r["source_cell"],r["value"]) for r in rows] == [("A1",268),("A1",220)]
    assert wc.extract_standard_rows(blob, dict(rule, unit="genes"), sheets)[1] == rows
    with pytest.raises(wc.WorkbookCandidateError):
        wc.extract_standard_rows(blob, dict(rule, unit="mg"), sheets)
    assert not wc._stated_gene_counts("about " + ws["A1"].value, labels)


def test_horizontal_filled_ends_beyond_last_label_require_anchored_tick_text(monkeypatch):
    img=np.full((240,480,3),255,dtype=np.uint8)
    ends=[330,290,350,370,340]
    points=[]
    for i,end in enumerate(ends):
        y=25+i*29
        img[y:y+21,80:end]=[140,65,30]
        points.append(dict(category=str(i),series="",position_x_ratio=(end-3)/480,
                           position_y_ratio=(y+10)/240,value_source="axis_position",confidence="high"))
    axis={"scale":"linear","ticks":[{"value":v,"x_ratio":x/480} for v,x in [(0,80),(50,180),(100,280)]]}
    monkeypatch.setattr(bar_rectangles,"_numbers",lambda _: [(50,180,180),(100,280,180)])
    count=bar_rectangles.refine(img,[(axis,points)],True)
    assert count==5
    assert [p["position_x_ratio"]*480 for p in points] == pytest.approx(ends,abs=1)
    assert all(p["rectangle_axis_verified"] for p in points)
    monkeypatch.setattr(bar_rectangles,"_numbers",lambda _: [(50,320,180),(100,380,180)])
    assert bar_rectangles.refine(img,[(axis,points)],True)==0


def test_grid_tick_ocr_keeps_thousands_groups_without_changing_decimal_commas():
    words = [(s, x, 80) for x, s in enumerate(("0", "200,000", "400,000", "1,5", "1,23,456"))]
    assert bar_rectangles._numeric_words(words) == [(0, 0, 80), (200000, 1, 80), (400000, 2, 80)]


def test_horizontal_grid_needs_distinct_printed_ticks_and_a_right_frame(monkeypatch):
    image = np.full((160, 300, 3), 255, np.uint8)
    image[20:122, [40, 100, 160, 210]] = 60
    axis = {"ticks": [{"value": v, "x_ratio": x/300} for v, x in [(0,40),(1000,100),(2000,160)]]}
    points = [{"position_y_ratio": y/160} for y in [30, 55, 80, 110]]
    words = [(0,38,120), (1000,98,120), (2000,158,120)]
    monkeypatch.setattr(bar_rectangles, "_numbers", lambda _: words)
    assert bar_rectangles.framed_horizontal_ticks(image, axis, points)[1] == 210
    words[-1] = (3000,158,120)
    assert bar_rectangles.framed_horizontal_ticks(image, axis, points) is None
    words[-1] = (2000,158,120)
    image[:,210] = 255
    assert bar_rectangles.framed_horizontal_ticks(image, axis, points) is None


def test_indistinguishable_tables_return_the_two_real_cells_for_each_metric():
    wb = Workbook()
    wb.active.title = "Table S1"
    for i, sheet in enumerate((wb.active,wb.create_sheet("Table S2"),wb.create_sheet("Other methods"))):
        sheet.append(["Dataset "+str(i+1)])
        sheet.append([None,"ARI","NMI","Average"])
        sheet.append(["SCREAM",.94-i*.2,.91-i*.1,.92])
        sheet.append(["cobolt" if i<2 else "other",.64,.78,.71])
    points = [{"category":cat,"series":metric,"chart_value":.7,"status":"recognized"}
              for metric in ("ARI","NMI") for cat in ("SCREAM","cobolt")]
    keys = [(r["category"],r["series"]) for r in points]
    blob = as_bytes(wb)
    sheets = wc.inspect_workbook(blob,bar_labels={v for k in keys for v in k})
    rules = list(wc._matrix_rules(sheets,keys).values())
    assert [r["sheet"] for r in rules] == ["Table S1","Table S2"]
    chart={"chart_title":"B","value_axis_title":"ARI / NMI"}
    ambiguous=[]
    winner, why = chart_upload._auto_source_rule(rules,lambda c: wc.extract_standard_rows(blob,c,sheets),
                                                  chart,points,None,ambiguous=ambiguous)
    assert winner is None and len(ambiguous)==2
    result = chart_upload._alternative_sources(chart,points,blob,sheets,ambiguous,why)
    for row, cell in zip(result["comparison"],["B3","B4","C3","C4"]):
        assert [(a["source_sheet"],a["source_cell"]) for a in row["source_options"]] == [
            ("Table S1",cell),("Table S2",cell)]
        assert row["value"] is None and row["relative_error"] is None
        assert not row.get("tolerance") and not row.get("raw_value")
    assert "Table S1" in result["standard_csv"] and "Table S2" in result["standard_csv"]


def test_csv_records_inside_excel_keep_original_excel_addresses_and_mask_source_numbers():
    wb=Workbook()
    ws=wb.active
    ws.title="selected"
    ws.append(['ID,"Description","Ratio","Count"'])
    ws.append(['GO:123,"first, with comma","1297/4154",1297'])
    ws.append(['GO:234,"second","395/4154",395'])
    labels=["second","first, with comma"]
    blob=as_bytes(wb)
    sheets=wc.inspect_workbook(blob,bar_labels=set(labels))
    rule,=wc._record_rules(sheets,labels,"number of genes").values()
    prompt=wc._prompt(sheets,labels,"genes","",chart_types=["bar"],value_axis_title="number of genes")
    assert all(value not in prompt for value in ("1297","395","4154","GO:123"))
    _,rows,complete=wc.extract_standard_rows(blob,rule,sheets)
    assert complete and [(r["source_cell"],r["value"]) for r in rows]==[("A2",1297),("A3",395)]
    ws.append(['GO:345,"second","1/3",1'])
    assert not wc._record_rules(wc.inspect_workbook(as_bytes(wb),bar_labels=set(labels)),labels,"number of genes")


def test_integer_histogram_keeps_real_cells_and_rejects_contradictory_gene_bins():
    wb=Workbook()
    ws=wb.active
    ws.title="sites per gene"
    for row in [["Gene","Number of sites"],["a",1],["b",1],["c",2],["d",7],["d",7]]:
        ws.append(row)
    blob=as_bytes(wb)
    labels=["1","2","3+"]
    sheets=wc.inspect_workbook(blob,bar_labels=set(labels))
    rule,=wc._bin_rules(sheets,labels,"# genes").values()
    _,rows,complete=wc.extract_standard_rows(blob,rule,sheets)
    assert complete and [(r["value"],r["source_cell"]) for r in rows]==[(2,"B2:B3"),(1,"B4"),(1,"B5")]
    ws.append(["a",2])
    with pytest.raises(wc.WorkbookCandidateError,match="不同分箱"):
        wc.extract_standard_rows(as_bytes(wb),rule,sheets)


def test_raw_observations_show_actual_cells_and_never_imply_an_average():
    wb=Workbook()
    for row in [["prefix Control","prefix Drug"],[15,17],[12,14]]:
        wb.active.append(row)
    labels=["Control","Drug"]
    blob=as_bytes(wb)
    sheets=wc.inspect_workbook(blob,bar_labels=set(labels))
    rule,=wc._column_rules(sheets,[(s,"单系列") for s in labels]).values()
    _,rows,complete=wc.extract_standard_rows(blob,rule,sheets)
    assert complete and all(r["value"] is None for r in rows)
    assert [[c["source_cell"] for c in r["source_observations"]] for r in rows]==[["A2","A3"],["B2","B3"]]
    assert "原始观测位置" not in wc._prompt(sheets,labels,"","mean concentration",chart_keys=[(s,"") for s in labels])


def test_control_header_and_combined_treatment_keep_separate_observations():
    wb = Workbook()
    ws = wb.active
    ws.append(["Average Control", "Spiol A", "Spiol A + B"])
    ws.append([17, 16, 9])
    ws.append([16, 15, 8])
    keys = [("Control", ""), ("A", ""), ("A B", "")]
    blob = as_bytes(wb)
    sheets = wc.inspect_workbook(blob, bar_labels={name for name, _ in keys})
    rule, = wc._column_rules(sheets, keys).values()
    _, rows, _ = wc.extract_standard_rows(blob, rule, sheets)
    assert [r["source_cell"] for r in rows] == ["A2:A3", "B2:B3", "C2:C3"]
    assert all(r["value"] is None for r in rows)
    ws["C1"] = "median A + B"
    sheets = wc.inspect_workbook(as_bytes(wb), bar_labels={name for name, _ in keys})
    assert not wc._column_rules(sheets, keys)


def test_touching_colors_match_all_series_and_require_a_printed_zero(monkeypatch):
    image = np.full((300, 450, 3), 255, np.uint8)
    points = []
    tips = []
    for i in range(5):
        for j, color in enumerate([(230, 25, 20), (25, 20, 230)]):
            x, y = 95+60*i+15*j, 60+14*i+18*j
            image[y:240,x:x+15] = color
            points.append(dict(position_x_ratio=(x+7)/450, series=str(j)))
            tips.append(y)
    words = [(0,70,240), (.5,70,150), (1,70,60)]
    monkeypatch.setattr(bar_rectangles, "_numbers", lambda image: words)
    ticks = {0:.8, .5:.5, 1:.2}
    rects, fit = bar_rectangles._touching_color_bars(image, points, ticks)
    assert list(rects[:,3]) == tips and fit == [(0,240),(.5,150),(1,60)]
    words.pop(0)
    assert bar_rectangles._touching_color_bars(image, points, ticks) is None


def test_cached_caption_unit_is_rechecked_against_current_workbook():
    wb = Workbook()
    wb.active.append(["Group", "Value"])
    wb.active.append(["A", 1])
    blob = as_bytes(wb)
    sheets = wc.inspect_workbook(blob, bar_labels={"A"})
    rule = dict(sheet="Sheet", header_row=1, data_start_row=2, data_end_row=2,
                category_col="A", value_col="B", reason="column labels",
                unit="proportion", unit_source_cell="Z99")
    normalized, rows, _ = wc.extract_standard_rows(blob, rule, sheets)
    assert "unit_source_cell" not in normalized and not rows[0].get("unit")
    with pytest.raises(wc.WorkbookCandidateError):
        wc.validate_candidate(rule, sheets)


@pytest.mark.parametrize("confirmed", [True, False])
def test_adjacent_word_is_removed_only_with_independent_positioned_tick_text(monkeypatch, confirmed):
    import cv2
    from backend import ocr_engine

    names = ["Alpha", "Beta", "Gamma", "Other pathway", "Amino acid pathway", "Last pathway"]
    points = [dict(category=n, position_x_ratio=(100+50*i)/500) for i,n in enumerate(names)]
    image = np.full((480, 500, 3), 255, np.uint8)
    baseline = 220
    strip_height = 480 - (baseline + 4)
    matrix = cv2.getRotationMatrix2D((250, strip_height/2), -50, 1)
    size = np.ceil(np.abs(matrix[:, :2]) @ [500, strip_height]).astype(int)
    matrix[:, 2] += (size - [500, strip_height])/2
    records = []
    for i, name in enumerate(names):
        x, y = matrix @ [100+50*i, 15, 1]
        box = [[x-40,y-4],[x,y-4],[x,y+4],[x-40,y+4]]
        text = "Amino acid" if i == 4 else name
        records.append((box, text, .75 if i == 4 and not confirmed else .98))
    monkeypatch.setattr(ocr_engine, "recognize", lambda img: (records, None))
    changes = bar_rectangles.correct_diagonal_category_labels(image, points, baseline)
    assert changes == ({"Amino acid pathway": "Amino acid"} if confirmed else {})
    assert points[4]["category"] == ("Amino acid" if confirmed else names[4])


def test_bottom_crop_only_adds_paired_titles_beneath_independent_tick_sequences():
    from backend.app import _paired_bar_axis_titles
    def word(text,x,y):
        return dict(text=text,x0=x-2,x1=x+2,y0=y-2,y1=y+2,conf=.99)
    ticks=[word(str(v),x+30*v,98) for x in (10,130) for v in range(3)]
    names=[word("ARI",40,107),word("NMI",160,107)]
    bounds=(0,0,240,101)
    assert _paired_bar_axis_titles(ticks+names,bounds)[3]>=109
    assert _paired_bar_axis_titles(ticks[:3]+names,bounds)==bounds
    assert _paired_bar_axis_titles(ticks+names[:1],bounds)==bounds


def test_replicates_by_row_resolve_source_addresses_without_a_guessed_average():
    wb=Workbook()
    for r in [["Day","ABC1 fold change",None],[None,"Repeat 1","Repeat 2"],[20,.9,1.1],[30,1.3,1.7]]:
        wb.active.append(r)
    blob=as_bytes(wb)
    sheets=wc.inspect_workbook(blob,bar_labels={"20","30"})
    rule,=wc._located_rules(sheets,["20","30"],"","ABC1 fold change").values()
    _,rows,complete=wc.extract_standard_rows(blob,rule,sheets)
    assert complete and [c["source_cell"] for c in rows[1]["source_observations"]]==["B4","C4"]
    assert all(r["value"] is None for r in rows)


def test_color_diversity_is_traced_to_countif_not_a_sum():
    from backend.bar_source_layouts import locate
    wb=Workbook()
    for r in [["F1","x"],["F2","y"],["Fish","red","light blue 2","Total","Total no Red",None],
              ["x",90,2,"=SUM(B4:C4)","=SUM(C4:C4)",'=+COUNTIF(B4:C4,">0")'],
              ["y",0,100,"=SUM(B5:C5)","=SUM(C5:C5)",'=+COUNTIF(B5:C5,">0")']]:
        wb.active.append(r)
    rule,=locate(wb.active,["F1","F2"])
    assert rule["locations"]["F1"]=={"label_cell":"A1","source_id_cell":"A4","values":["F4"]}
    wb.active["F4"]='=COUNTIF(C4:C4,">0")'
    assert not locate(wb.active,["F1","F2"])


def test_titled_grid_uses_four_complete_headings_and_maps_numbers_to_global_pixels(monkeypatch):
    from backend import cwh_integration
    from PIL import Image
    img=np.full((300,600,3),255,dtype=np.uint8)
    titles=["Number of cells per species","Number of datasets per species",
            "Number of studies per species","Number of platforms per species"]
    words=[(t,150+300*(i%2),30+146*(i//2)) for i,t in enumerate(titles)]
    monkeypatch.setattr(bar_rectangles,"_ocr_words",lambda _:words)
    regions=bar_rectangles.titled_grid(img)
    assert [t for t,_ in regions]==titles
    def local(*args,**kwargs):
        p={"category":"human","series":"","position_x_ratio":.5,"position_y_ratio":.25}
        axis={"scale":"linear","ticks":[{"value":0,"coordinate":.2},{"value":100,"coordinate":.8}]}
        row=dict(series="单系列",axis=axis,position={"x":.5,"y":.25},chart_value=50)
        return [row],[{}],dict(chart_type="bar",bar_orientation="horizontal",points=[p])
    monkeypatch.setattr(cwh_integration,"read_crop",local)
    b=io.BytesIO()
    Image.fromarray(img).save(b,format="PNG")
    rows,_,observation=cwh_integration._read_horizontal_grid(b.getvalue(),"B",None,regions)
    assert len(observation["x_axes"])==4 and len(rows)==4
    assert rows[0]["position"]["x"]<.5<rows[1]["position"]["x"]
    assert rows[0]["position"]["y"]<rows[2]["position"]["y"] and rows[-1]["chart_value"]==50
    words.pop()
    assert not bar_rectangles.titled_grid(img)
