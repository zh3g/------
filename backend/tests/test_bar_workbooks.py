"""Bar source rules: input masking, observation coverage and exact label alignment."""
import csv
import io
import json
from pathlib import Path

import pytest
from openpyxl import Workbook

from backend import workbook_candidates as wc


def sample_workbook(case, pattern):
    folder = Path(__file__).resolve().parents[2] / "cwh" / "bar_csv_test" / case
    source = next((path for path in folder.glob(pattern) if path.is_file()), None)
    if source is None:
        pytest.skip(f"Missing local workbook: {folder / pattern}")
    return source.read_bytes()


def book(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    for r in rows:
        ws.append(r)
    stream = io.BytesIO()
    wb.save(stream)
    wb.close()
    return stream.getvalue()


def group_candidate(operation="mean", **overrides):
    group = {"category": "A", "series": "WT", "range": "B3:B5", "count": 3,
             "operation": operation, "category_cell": "A3", "series_cell": "B2"}
    return {"mode": "aggregate", "sheet": "Data", "header_rows": [1, 2], "unit": "%",
            "reason": "重复观测", "groups": [{**group, **overrides}]}


@pytest.mark.parametrize(("operation", "expected"), [("mean", 4), ("median", 3),
                                                     ("sum", 12), ("count", 3)])
def test_aggregate_operations_and_provenance(operation, expected):
    blob = book([["sample size", "n=3"], ["group", "WT"], ["A", 2], ["A", 3], ["A", 7]])
    _, rows, complete = wc.extract_standard_rows(blob, group_candidate(operation), wc.inspect_workbook(blob))
    assert complete and rows[0]["value"] == expected
    assert rows[0]["source_cell"] == f"Data!B3:B5 ({operation}, n=3)"
    assert (rows[0]["source_category"], rows[0]["source_series"]) == ("A", "WT")


@pytest.mark.parametrize("series", ["", None])
def test_single_series_single_cell_aggregate(series):
    blob = book([["Species", "Age", "Replicate", "Value"], ["Killifish", "06w", "A", 13.5]])
    rule = {"mode": "aggregate", "sheet": "Data", "header_rows": [1], "unit": "items", "reason": "物种和周龄",
            "groups": [{"category": "Killifish (06w)", "series": series, "range": "D2:D2",
                        "count": 1, "operation": "mean"}]}
    checked, rows, complete = wc.extract_standard_rows(blob, rule, wc.inspect_workbook(blob))
    assert complete and checked["groups"][0]["series"] == ""
    row, = rows
    assert (row["category"], row["series"], row["value"]) == ("Killifish (06w)", "", 13.5)
    assert row["source_cell"] == "Data!D2:D2 (mean, n=1)"


def test_aggregate_rejects_unsafe_wrong_bound_or_partial_ranges():
    blob = book([["sample size", "n=3"], ["group", "WT"], ["A", 2], ["A", 3], ["A", 7]])
    sheets = wc.inspect_workbook(blob)
    for changes in [{"count": 2}, {"range": "C3:C5"}, {"range": "B3:B4", "count": 2},
                    {"range": "Data!B3:B5"}, {"range": "A1:B5"}, {"range": "B2:B4"},
                    {"operation": "eval"}, {"value": 4}]:
        with pytest.raises(wc.WorkbookCandidateError):
            wc.extract_standard_rows(blob, group_candidate(**changes), sheets)
    cand = group_candidate()
    cand["groups"].append({**cand["groups"][0], "category": "B"})
    with pytest.raises(wc.WorkbookCandidateError, match="重复使用"):
        wc.validate_candidate(cand, sheets)


def test_aggregate_missing_cached_observation_is_never_averaged_away():
    blob = book([["n", "n=3"], ["group", "WT"], ["A", 2], ["A", "=1+2"], ["A", 7]])
    _, rows, complete = wc.extract_standard_rows(blob, group_candidate(), wc.inspect_workbook(blob))
    assert not complete and rows[0]["value"] is None
    assert rows[0]["status"] == "review" and rows[0]["sample_count"] == 2


def test_long_aliases_filter_and_keep_original_cells():
    blob = book([["Name", "Condition", "Proportion"], ["Other region", "low dose", .02],
                 ["Target region", "low\xa0  dose", .04], ["Target region", "high", .09]])
    cand = {"sheet": "Data", "header_row": 1, "data_start_row": 2, "data_end_row": 4,
            "category_col": "A", "series_col": "B", "value_col": "C", "unit": "ratio", "reason": "",
            "category_aliases": {"TR": "Target region"}, "series_aliases": {"L": "low dose"}}
    sheets = wc.inspect_workbook(blob)
    _, rows, complete = wc.extract_standard_rows(blob, cand, sheets)
    assert complete and len(rows) == 1
    row = next(csv.DictReader(io.StringIO(wc.standard_csv(rows))))
    assert (row["category"], row["series"], row["source_category"], row["source_series"],
            row["source_cell"], row["value"]) == ("TR", "L", "Target region", "low\xa0  dose", "C3", "0.04")
    for aliases in ({"TR": "Target", "OT": "Other region"}, {"TR": "Target region", "X": "Target region"}):
        with pytest.raises(wc.WorkbookCandidateError):
            wc.extract_standard_rows(blob, dict(cand, category_aliases=aliases), sheets)


@pytest.mark.parametrize("empty_aliases", [None, {}])
def test_single_series_optional_aliases_and_original_excel_label(empty_aliases):
    original = "E76K\xa0E139A"
    blob = book([["Variant", "Activity"], [original, 42]])
    rule = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=2,
                category_col="A", value_col="B", reason="", series_aliases=empty_aliases)
    sheets = wc.inspect_workbook(blob)
    checked = wc.validate_candidate(dict(rule, category_aliases=empty_aliases), sheets)
    assert "category_aliases" not in checked and "series_aliases" not in checked
    _, [row], complete = wc.extract_standard_rows(
        blob, dict(rule, category_aliases={"double mutant": "E76K E139A"}), sheets)
    assert complete
    assert (row["category"], row["source_category"], row["source_cell"], row["value"]) == (
        "double mutant", original, "B2", 42)


@pytest.mark.parametrize("aliases", [{"": "x"}, {"x": "   "}, [], "invalid", {"x": "a" * 161},
                                     {"x": "Low Dose", "y": "Low\xa0  Dose"}])
def test_invalid_series_aliases_are_rejected(aliases):
    blob = book([["Variant", "Condition", "Activity"], ["WT", "Low Dose", 42]])
    rule = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=2,
                category_col="A", series_col="B", value_col="C", reason="", series_aliases=aliases)
    with pytest.raises(wc.WorkbookCandidateError, match="series_aliases"):
        wc.validate_candidate(rule, wc.inspect_workbook(blob))


def test_composite_columns_allow_header_names_at_different_depths():
    blob = book([["Category", None], [None, "Response"], ["A", 9], ["B", 3]])
    cand = {"sheet": "Data", "header_rows": [1, 2], "data_start_row": 3, "data_end_row": 4,
            "category_col": "A", "value_col": "B", "unit": "mm", "reason": ""}
    checked, rows, complete = wc.extract_standard_rows(blob, cand, wc.inspect_workbook(blob))
    assert complete and checked["headers"]["value"] == "Response"
    assert [r["value"] for r in rows] == [9, 3]


def test_inline_category_header_does_not_consume_first_observation():
    blob = book([[None, "Growth (mm)"], ["Aster", 12], ["Birch", 28]])
    rule = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=3,
                category_col="A", value_col="B", reason="inline", unit="mm")
    _, rows, complete = wc.extract_standard_rows(blob, rule, wc.inspect_workbook(blob))
    assert complete
    assert [(r["category"], r["source_cell"], r["value"]) for r in rows] == [
        ("Aster", "B2", 12), ("Birch", "B3", 28)]


def test_late_subtable_retains_panel_and_semantic_labels_in_budget():
    labels = ["Control", "Ahcy-RNAi", "Uninf", "INF"]
    blob = sample_workbook("623428_fig2_C", "*.xlsx")
    sheets = wc.inspect_workbook(blob, chart_labels=labels, bar_labels=labels)
    prompt = wc._prompt(sheets, labels[:2], "%", chart_series=labels[2:])
    ctx = json.loads(prompt.split("工作簿结构：")[1])
    fig = next(s for s in ctx["workbook_sheets"] if s["sheet"] == "Fig2")
    cells = {c["cell"]: c["text"] for row in fig["preview"] for c in row["cells"]}
    assert [cells[k] for k in ("A18", "B18", "D18", "B19", "C19", "B20")] == [
        "2C", "Control", "Ahcy-RNAi", "Uninf", "INF", "<numeric>"]
    assert {"B20:B24", "C20:C25", "D20:D24", "E20:E24"} <= set(fig["bar_structure"]["numeric_ranges"])


def test_masked_bar_prompt_exposes_named_categories_and_coordinates_only():
    blob = book([["Name", "Condition", "Proportion", "Free notes"],
                 ["Target region", "low", 0.123987, "private note"],
                 ["n=22.713", "mixed 789.321", 0.789987, "private note"]])
    sheets = wc.inspect_workbook(blob, bar_labels=["TR", "L"])
    prompt = wc._prompt(sheets, ["TR"], "ratio", chart_series=["L"], chart_types=["grouped_bar"])
    for allowed in ("Target region", "low", "C2:C3", "category_aliases"):
        assert allowed in prompt
    for blocked in ("0.123987", "0.789987", "22.713", "789.321", "private note"):
        assert blocked not in prompt


def test_real_613419_masked_multirow_range_evidence():
    blob = sample_workbook("613419_fig2C", "613419_file05.xlsx")
    sheets = wc.inspect_workbook(blob, bar_labels=["T0", "T60", "CyA -", "CyA +"])
    structure = next(s["bar_structure"] for s in sheets if s["sheet"] == "Figure 2b")
    assert set(structure["numeric_ranges"]) == {"C5:C31", "F5:F31", "J5:J31", "M5:M31"}
    labels = {h["cell"]: h["text"] for h in structure["header_labels"]}
    assert [labels[c] for c in ("C4", "F4", "J4", "M4")] == ["T0", "T0", "T60", "T60"]
    assert labels["B5"] == "CyA -" and labels["E5"] == "CyA+"
    blocks = {b["range"]: b for b in structure["observation_blocks"]}
    block = blocks["C5:C31"]
    assert (block["first_observation_row"], block["last_observation_row"]) == (5, 31)
    assert {"cell": "B5", "text": "CyA -"} in block["labels_in_first_observation_row"]
    assert {"cell": "C4", "text": "T0"} in block["labels_above_this_column"]
    assert block["block_id"] == "C5:C31" and block["sample_size_header_rows"] == [2]


def test_real_block_ids_resolve_original_labels_and_revalidate():
    blob = sample_workbook("613419_fig2C", "613419_file05.xlsx")
    labels, series = ["T0", "T60"], ["-", "+"]
    sheets = wc.inspect_workbook(blob, bar_labels=labels+series)
    prompt = wc._prompt(sheets, labels, "%", chart_series=series)
    context = json.loads(prompt.split("工作簿结构：")[1])
    assert [s["sheet"] for s in context["workbook_sheets"]] == ["Figure 2b"]
    groups = [{"category": time, "series": sign, "operation": "mean", "block_id": f"{c}5:{c}31"}
              for time, sign, c in (("T0", "-", "C"), ("T0", "+", "F"), ("T60", "-", "J"), ("T60", "+", "M"))]
    rule = {"mode": "aggregate", "sheet": "Figure 2b", "groups": groups, "unit": "%", "reason": ""}
    confirmed, rows, complete = wc.extract_standard_rows(blob, rule, sheets)
    assert complete and len(rows) == 4
    assert [r["source_series"] for r in rows] == ["CyA -", "CyA+", "CyA -", "CyA+"]
    assert [r["source_category"] for r in rows] == ["T0", "T0", "T60", "T60"]
    assert [r["source_cell"] for r in rows] == [f"Figure 2b!{g['block_id']} (mean, n=27)" for g in groups]
    assert wc.extract_standard_rows(blob, confirmed, sheets)[1] == rows
    invalid = dict(rule, groups=[{**groups[0], "block_id": "C6:C31"}])
    with pytest.raises(wc.WorkbookCandidateError, match="没有这个观测块"):
        wc.extract_standard_rows(blob, invalid, sheets)


def test_mixed_labels_in_adjacent_column_do_not_form_a_repeat_block():
    blob = book([["category", "T0"], ["A", 12], ["B", 18], ["A", 9]])
    sheet, = wc.inspect_workbook(blob, bar_labels=["T0", "A", "B"])
    assert not sheet["bar_structure"]["observation_blocks"]


@pytest.mark.parametrize("second_valid", [True, False])
def test_one_masked_retry_for_header_overlapping_first_observation(monkeypatch, second_valid):
    blob = book([["n", "n=3"], ["Category", "WT"], ["A", 712.983], ["A", 3], ["A", 7]])
    good = group_candidate()
    bad = dict(good, header_rows=[1, 2, 3], reason="model-only-marker")
    replies = iter([bad, good if second_valid else bad])
    messages = []

    def model(provider, key, prompt, budget):
        messages.append(prompt)
        return {"ok": True, "content": json.dumps({"candidates": [next(replies)]})}

    monkeypatch.setattr(wc.providers, "get_config", lambda pid: {"id": "test"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda pid: "local-mock")
    monkeypatch.setattr(wc.ai, "structure_chat", model)

    def propose():
        return wc.propose_candidates(blob, ["A"], "%", chart_series=["WT"], chart_types=["bar"])

    if second_valid:
        sheets, candidates, _ = propose()
        assert wc.extract_standard_rows(blob, candidates[0], sheets)[2]
    else:
        with pytest.raises(wc.WorkbookCandidateError, match="范围越界"):
            propose()
    assert len(messages) == 2
    for prompt in messages:
        assert "712.983" not in str(prompt) and "model-only-marker" not in str(prompt)
        assert "B3:B5" in str(prompt)
