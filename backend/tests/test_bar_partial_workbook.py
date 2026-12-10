"""A worksheet can contain a strict subset or superset of the bars in a panel."""
from io import BytesIO

from openpyxl import Workbook
import pytest

from backend import chart_upload, workbook_candidates as wc


def run_mapping(monkeypatch, tables, *, header="Plant height (cm)", values=(11., 22., 33.), reason=None,
                empty_proposal=False, axis="Plant height (cm)"):
    chart = dict(chart_title="Plant height", image_unit="cm", value_axis_title=axis,
                 chart_legend_series=[], chart_types=["bar"])
    points = [dict(chart_id="F", chart_type="bar", category=label, series="单系列", unit="cm", image_unit="cm",
                   chart_value=v, value_source="printed", status="recognized")
              for label, v in zip(("Basil", "Mint", "Sage"), values)]
    wb = Workbook()
    rules = []
    for i, (name, data) in enumerate(tables.items()):
        sheet = wb.active if i == 0 else wb.create_sheet()
        sheet.title = name
        sheet.append(["Species", header])
        for row in data:
            sheet.append(row)
        rules.append(dict(sheet=name, header_row=1, data_start_row=2, data_end_row=1+len(data),
                          category_col="A", value_col="B", unit="cm", reason="纵轴及物种标签"))
    blob = BytesIO()
    wb.save(blob)
    monkeypatch.setattr(wc.providers, "get_config", lambda _: {"id": "codex-session"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda _: "")
    def proposal(provider, key, messages):
        assert "987.65" not in str(messages)
        return {"candidates": [] if empty_proposal else rules, "review_reason": reason}
    monkeypatch.setattr(wc, "_request_structure", proposal)
    return chart_upload._analyze_workbook(chart, points, blob.getvalue(), None, None, None, True)


def test_partial_named_measure_keeps_located_values_and_marks_only_missing_bar(monkeypatch):
    # The worksheet includes a non-plotted species and omits a plotted one.
    result = run_mapping(monkeypatch, {"Garden": [("Thyme", 33.), ("Mint", 987.65), ("Basil", 11.)]})
    rows = {r["category"]: r for r in result["comparison"]}
    assert set(rows) == {"Basil", "Mint", "Sage"}
    assert (rows["Basil"]["source_cell"], rows["Basil"]["value"], rows["Basil"]["comparison_status"]) == ("B4", 11., "matched")
    assert (rows["Mint"]["source_cell"], rows["Mint"]["value"], rows["Mint"]["comparison_status"]) == ("B3", 987.65, "different")
    assert rows["Sage"].get("source_cell") is None and rows["Sage"]["chart_value"] == 33.
    assert result["metric"]["state"] == "review" and result["metric"]["value"] is None
    assert "2/3" in result["metric"]["display"] and "Thyme" not in result["standard_csv"]


def test_overlapping_partial_sources_keep_both_positions_despite_matching_value(monkeypatch):
    result = run_mapping(monkeypatch, {"Site A": [("Basil", 11.), ("Mint", 22.)],
                                      "Site B": [("Rose", 33.), ("Basil", 987.65)]})
    rows = {r["category"]: r for r in result["comparison"]}
    assert set(rows) == {"Basil", "Mint", "Sage"}
    assert {(o["source_sheet"], o["source_cell"], o["value"]) for o in rows["Basil"]["source_options"]} == {
        ("Site A", "B2", 11.), ("Site B", "B3", 987.65)}
    assert len(rows["Mint"]["source_options"]) == 1 and rows["Mint"]["source_options"][0]["source_cell"] == "B3"
    assert not rows["Sage"].get("source_options") and rows["Sage"]["chart_value"] == 33.
    assert rows["Basil"]["value"] is None and rows["Mint"]["comparison_status"] == "review"
    assert result["metric"]["value"] is None and "Rose" not in result["standard_csv"]


@pytest.mark.parametrize(("missing", "reason"), [(None, "数值为空"), ("=1+2", "公式没有缓存结果")])
def test_missing_numeric_cell_retains_graph_reading_and_known_address_once(monkeypatch, missing, reason):
    result = run_mapping(monkeypatch, {"Garden": [("Basil", 11.), ("Mint", missing), ("Sage", 33.)]})
    mint = [r for r in result["comparison"] if r["category"] == "Mint"]
    assert len(mint) == 1 and mint[0]["value"] is None and mint[0]["source_cell"] == "B3"
    assert mint[0]["chart_value"] == 22. and mint[0]["comparison_status"] == "review"
    assert reason in mint[0]["comparison_reason"] and mint[0]["absolute_error"] is None
    assert len(result["comparison"]) == 3 and result["metric"]["state"] == "review"


def test_full_coverage_of_subset_of_longer_table_can_be_verified(monkeypatch):
    result = run_mapping(monkeypatch, {"Garden": [("Mint", 22.), ("Thyme", 33.), ("Sage", 33.), ("Basil", 11.)]})
    assert {r["category"]: r["source_cell"] for r in result["comparison"]} == {"Mint":"B2", "Basil":"B5", "Sage":"B4"}
    assert result["metric"]["state"] == "complete" and result["metric"]["denominator"] == 3


def test_all_labeled_cells_empty_can_prove_locations_without_reporting_zero_agreement(monkeypatch):
    result = run_mapping(monkeypatch, {"Garden": [("Mint", None), ("Basil", None), ("Sage", None)]})
    assert {r["category"]: r["source_cell"] for r in result["comparison"]} == {"Mint":"B2", "Basil":"B3", "Sage":"B4"}
    assert all(r["value"] is None and r["chart_value"] is not None and "数值为空" in r["comparison_reason"]
               for r in result["comparison"])
    assert result["metric"]["value"] is None and "3 个源单元格无可读值" in result["metric"]["display"]


@pytest.mark.parametrize("header", ["Mass (cm)", "Value", "Plant height (mm)"])
def test_partial_label_overlap_or_similar_numbers_cannot_authenticate_measure(monkeypatch, header):
    result = run_mapping(monkeypatch, {"Data": [("Basil", 11.), ("Mint", 22.)]}, header=header)
    assert not result["standard_rows"] and not result["comparison"]


def test_ai_reports_missing_category_without_a_proposal_preserves_verified_cells(monkeypatch):
    result = run_mapping(monkeypatch, {"Garden": [("Thyme", 33.), ("Mint", 987.65), ("Basil", 11.)]},
                         empty_proposal=True, axis="Plant height",
                         reason="Garden 的表头与图表标题及单位一致，但图中的 Sage 在源表中缺失，源表另有图中未出现的 Thyme。")
    rows = {r["category"]: r for r in result["comparison"]}
    assert set(rows) == {"Basil", "Mint", "Sage"}
    assert rows["Basil"]["source_cell"] == "B4" and rows["Basil"]["comparison_status"] == "matched"
    assert rows["Mint"]["value"] == 987.65 and rows["Mint"]["comparison_status"] == "different"
    assert rows["Sage"].get("source_cell") is None


@pytest.mark.parametrize(("header", "data"), [
    ("Plant height (mm)", [("Basil", 11), ("Mint", 22)]),
    ("Plant height (cm)", [("Basil", 11), ("Basil", 11), ("Mint", 22)]),
    ("Measurement", [("Basil", 11), ("Mint", 22)]),
])
def test_empty_proposal_does_not_infer_unit_or_aggregate(monkeypatch, header, data):
    result = run_mapping(monkeypatch, {"Garden": data}, header=header, empty_proposal=True, reason="部分标签缺失")
    assert not result["standard_rows"] and not result["comparison"]


def test_late_measure_in_long_wide_table_with_unrelated_sheet_survives_empty_ai(monkeypatch):
    wb = Workbook()
    wb.active.title = "Readme"
    wb.active.append(["说明", "作者", "日期"])
    ws = wb.create_sheet("Growth")
    for i in range(80):
        ws.append([f"Note {i}", "metadata"])
    ws.append(["Species", "Mass (g)", "Plant height (cm)", "Note"])
    for i in range(100):
        ws.append([f"Other-{i}", 111.123, 987.65, "unused"])
    ws.append(["Mint", 111.123, 22., "measured"])
    ws.append(["Basil", 111.123, 11., "measured"])
    blob = BytesIO()
    wb.save(blob)
    monkeypatch.setattr(wc.providers, "get_config", lambda _: {"id":"codex-session"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda _: "")
    def no_full_table(provider, key, messages):
        assert "987.65" not in str(messages) and "111.123" not in str(messages)
        return {"candidates":[], "review_reason":"一类标签缺失"}
    monkeypatch.setattr(wc, "_request_structure", no_full_table)
    chart = dict(chart_title="Plant height", image_unit="cm", value_axis_title="Plant height",
                 chart_legend_series=[], chart_types=["bar"])
    points = [dict(chart_id="B", category=c, series="单系列", chart_type="bar", unit="cm", image_unit="cm",
                   status="recognized", chart_value=v, value_source="printed")
              for c,v in zip(["Basil", "Mint", "Sage"], [11.,22.,33.])]
    result = chart_upload._analyze_workbook(chart, points, blob.getvalue(), None, None, None, True)
    rows = {r["category"]:r for r in result["comparison"]}
    assert rows["Basil"]["source_cell"] == "C183" and rows["Basil"]["comparison_status"] == "matched"
    assert rows["Mint"]["source_cell"] == "C182" and rows["Mint"]["value"] == 22.
    assert rows["Sage"].get("source_cell") is None


def test_empty_ai_keeps_two_overlapping_tables_and_refuses_cross_panel(monkeypatch):
    result = run_mapping(monkeypatch, {
        "North": [("Basil", 11.), ("Mint", 22.)], "South": [("Basil", 47.), ("Mint", 56.)],
        "Figure 1C": [("Basil", 88.), ("Mint", 99.)]}, empty_proposal=True, reason="缺少一类")
    rows = {r["category"]:r for r in result["comparison"]}
    assert {r["source_sheet"] for r in rows["Mint"]["source_options"]} == {"North", "South"}
    assert rows["Mint"]["comparison_status"] == "review" and rows["Sage"].get("source_cell") is None


def test_ai_can_propose_partial_table_with_coverage_note_without_downgrading_known_cells(monkeypatch):
    result = run_mapping(monkeypatch, {"Garden":[("Mint", 22.), ("Basil", 11.)]}, reason="缺少 Sage 的数据")
    rows = {r["category"]:r for r in result["comparison"]}
    assert rows["Mint"]["comparison_status"] == "matched" and rows["Mint"]["source_cell"] == "B2"
    assert rows["Sage"].get("source_cell") is None


def test_ai_doubt_about_a_different_cohort_preserves_candidate_but_never_selects_its_value(monkeypatch):
    result = run_mapping(monkeypatch, {"Garden":[("Mint", 22.), ("Basil", 11.)]}, empty_proposal=True,
                         reason="一类标签缺失，且可能是不同季度。")
    rows = {r["category"]:r for r in result["comparison"]}
    assert rows["Mint"]["comparison_status"] == "review" and rows["Mint"]["value"] is None
    assert rows["Mint"]["source_options"][0]["source_cell"] == "B2"
