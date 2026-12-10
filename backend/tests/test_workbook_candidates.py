"""Acceptance coverage for AI-proposed XLSX structure and Python extraction."""
from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask
from openpyxl import Workbook

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import chart_image_assets, chart_upload, vlm_chart_reader, workbook_candidates as wc  # noqa: E402
from backend.app import _register_routes  # noqa: E402


def make_png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (32, 20), (240, 20, 40)).save(buf, format="PNG")
    return buf.getvalue()


def make_xlsx(sheets):
    wb = Workbook()
    first = True
    for name, rows in sheets:
        ws = wb.active if first else wb.create_sheet()
        ws.title = name
        first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def proposal(sheet="Data", header=1, start=2, end=4, category="A", series=None,
             value="B", value_cols=None, unit="cells", reason="图表类别与该表一致"):
    result = {"sheet": sheet, "header_row": header, "data_start_row": start,
              "data_end_row": end, "category_col": category,
              "series_col": series, "unit": unit, "reason": reason}
    result.update({"value_cols": value_cols} if value_cols is not None else {"value_col": value})
    return result


def fake_readings(labels, values=None, chart_id="test-chart", axis_title="Cell count", unit="cells"): 
    values = values if values is not None else [10.0] * len(labels)
    return [{
        "chart_id": chart_id, "chart_title": "Example chart",
        "chart_type": "bar", "category": label,
        "series": "单系列", "value": value, "value_source": "printed",
        "unit": unit, "value_axis_title": axis_title, "position": {"x": 0.5, "y": 0.5},
        "axis": {"value_axis": "y", "scale": "linear", "ticks": [
            {"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.5}
        ]}, "status": "recognized", "confidence": 0.9, "review_reason": None,
    } for label, value in zip(labels, values)]


def run_with_ai(blob, candidates, labels=None, values=None, review_reason=None):
    labels = labels if labels is not None else ["A", "B", "C"]
    body = json.dumps({"candidates": candidates, "review_reason": review_reason}, ensure_ascii=False)
    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(labels, values, chart_id)), \
         mock.patch.object(wc.providers, "get_config", return_value={
             "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="never-return-this"), \
         mock.patch.object(wc.ai, "chat", return_value={"ok": True, "content": body}):
        return chart_upload.analyze_structured(make_png(), blob, "ecloud")


def test_workbook_candidate_prompt_uses_chart_title_categories_legend_unit_and_type():
    prompt = wc._prompt(
        [{"sheet": "Data", "preview": [{"row": 1, "cells": [
            {"cell": "A1", "text": "Category"}, {"cell": "B1", "text": "<numeric>"}
        ]}]}],
        ["Control", "Treatment"], "mg/L", "Water quality",
        chart_series=["Series A", "Series B"], chart_types=["bar_line"],
        value_axis_title="Abundance ratio"
    )
    assert '"chart_title_read_from_image":"Water quality"' in prompt
    assert '"chart_categories_read_from_image":["Control","Treatment"]' in prompt
    assert '"chart_legend_series_read_from_image":["Series A","Series B"]' in prompt
    assert '"chart_types_read_from_image":["bar_line"]' in prompt
    assert '"chart_unit_read_from_image":"mg/L"' in prompt
    assert '"value_axis_title_read_from_image":"Abundance ratio"' in prompt
    assert 'ratio_mean' in prompt
    assert "标准值" in prompt
    assert "<numeric>" in prompt
    assert '"value_cols"' in prompt
    assert "宽表" in prompt


def test_axis_title_reaches_masked_workbook_prompt_without_source_values(monkeypatch):
    blob = make_xlsx([("Data", [["Category", "Abundance ratio_mean"], ["A", 0.8123]])])
    response = json.dumps({"candidates": [proposal(value="B", end=2, unit="ratio")]}, ensure_ascii=False)
    captured = {}
    def fake_chat(provider, key, messages, **kwargs):
        captured["prompt"] = messages[1]["content"]
        return {"ok": True, "content": response}
    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image, chart_id="chart-1", provider_id=None:
                           fake_readings(["A"], [0.8], chart_id, axis_title="Abundance ratio", unit="")), \
         mock.patch.object(wc.providers, "get_config", return_value={"id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="mock-key"), \
         mock.patch.object(wc.ai, "chat", side_effect=fake_chat):
        chart_upload.analyze_structured(make_png(), blob, "ecloud")
    prompt = captured["prompt"]
    assert '"value_axis_title_read_from_image":"Abundance ratio"' in prompt
    assert '"chart_unit_read_from_image":"ratio"' in prompt
    assert "<numeric>" in prompt
    assert "0.8123" not in prompt


def _propose_with_response(blob, response):
    with mock.patch.object(wc.providers, "get_config", return_value={
            "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="mock-key"), \
         mock.patch.object(wc.ai, "chat", return_value=response):
        return wc.propose_candidates(blob, ["Target 1"], "cells")


def test_prompts_redact_free_text_even_next_to_numeric_data():
    from backend import general_chart_workflow, csv_candidates
    raw = [["Category", "Value", "PRIVATE PHRASE"], ["A", 101010, "private body"],
           ["PRIVATE TEXT", "internal memo", "NOTE 1337"], ["B", 202020, "another note"]]
    sheets = wc.inspect_workbook(make_xlsx([("Data", raw)]))
    csv_blob = "\n".join(",".join(map(str, row)) for row in raw).encode()
    contexts = [wc._prompt(sheets, ["A"], "mg"),
                str(general_chart_workflow._ai_safe_workbook_preview(sheets)),
                csv_candidates._prompt(csv_candidates.inspect_csv(csv_blob))]
    for context in contexts:
        for private in ("PRIVATE", "private body", "internal memo", "1337", "101010", "202020"):
            assert private not in context
        assert "Category" in context and "Value" in context and "<masked>" in context


def test_header_beyond_row_twelve_and_column_p():
    prefix = [[f"note {r}"] for r in range(20)]
    blob = make_xlsx([("Data", prefix + [[None] * 16 + ["Category", "Value"],
                                       [None] * 16 + ["A", 513]])])
    sheets = wc.inspect_workbook(blob)
    selected = wc.validate_candidate({"sheet": "Data", "header_row": 21, "data_start_row": 22,
        "data_end_row": 22, "category_col": "Q", "value_col": "R", "unit": "items",
        "reason": "表头明确"}, sheets)
    assert selected["headers"]["value"] == "Value"


def test_workbook_request_uses_disabled_thinking_and_json_object_mode():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    body = json.dumps({"candidates": []})
    calls = []

    def fake_chat(provider, key, messages, max_tokens, **kwargs):
        calls.append((max_tokens, kwargs))
        return {"ok": True, "content": body}

    with mock.patch.object(wc.providers, "get_config", return_value={
            "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="mock-key"), \
         mock.patch.object(wc.ai, "chat", side_effect=fake_chat):
        with pytest.raises(wc.WorkbookCandidateError, match="人工复核"):
            wc.propose_candidates(blob, ["Target 1"], "cells")
    assert calls == [(1800, {"thinking": {"type": "disabled"},
                             "response_format": {"type": "json_object"}})]


def test_unsupported_json_mode_retries_once_without_relaxing_thinking_or_schema():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    body = json.dumps({"candidates": []})
    calls = []

    def fake_chat(provider, key, messages, max_tokens, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"ok": False, "error": "HTTP 400: unsupported parameter response_format"}
        return {"ok": True, "content": body}

    with mock.patch.object(wc.providers, "get_config", return_value={
            "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="mock-key"), \
         mock.patch.object(wc.ai, "chat", side_effect=fake_chat):
        with pytest.raises(wc.WorkbookCandidateError, match="人工复核"):
            wc.propose_candidates(blob, ["Target 1"], "cells")
    assert calls == [
        {"thinking": {"type": "disabled"}, "response_format": {"type": "json_object"}},
        {"thinking": {"type": "disabled"}},
    ]


def test_rejected_json_mode_and_failed_fallback_reports_safe_explicit_error():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    with mock.patch.object(wc.providers, "get_config", return_value={
            "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="private-key"), \
         mock.patch.object(wc.ai, "chat", return_value={
             "ok": False, "error": "HTTP 400: unsupported response_format private-key"}) as chat:
        with pytest.raises(wc.WorkbookCandidateError, match="不支持 JSON object") as exc:
            wc.propose_candidates(blob, ["Target 1"], "cells")
    assert chat.call_count == 2
    assert "private-key" not in str(exc.value)


def test_unsupported_thinking_parameter_stops_without_retrying_in_thinking_mode():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    calls = []

    def fake_chat(provider, key, messages, max_tokens, **kwargs):
        calls.append(kwargs)
        return {"ok": False, "error": "unsupported parameter thinking"}

    with mock.patch.object(wc.providers, "get_config", return_value={
            "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="mock-key"), \
         mock.patch.object(wc.ai, "chat", side_effect=fake_chat):
        with pytest.raises(wc.WorkbookCandidateError, match="已安全停止"):
            wc.propose_candidates(blob, ["Target 1"], "cells")
    assert len(calls) == 1


def test_length_with_empty_content_reports_truncation_not_extra_fields():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    with pytest.raises(wc.WorkbookCandidateError, match="输出被截断|为空") as exc:
        _propose_with_response(blob, {"ok": True, "finish_reason": "length", "content": ""})
    assert "额外字段" not in str(exc.value)
    assert "缩小工作簿/区域" in str(exc.value)
    assert "人工候选" in str(exc.value)


@pytest.mark.parametrize(("finish_reason", "content"), [
    ("length", '{"candidates":[]}'),
    ("stop", "   "),
])
def test_truncated_or_empty_response_is_rejected(finish_reason, content):
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    with pytest.raises(wc.WorkbookCandidateError, match="输出被截断或为空"):
        _propose_with_response(blob, {"ok": True, "finish_reason": finish_reason,
                                      "content": content})


def test_invalid_json_remains_a_format_error():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Target 1", 10]])])
    with pytest.raises(wc.WorkbookCandidateError, match="不是有效 JSON"):
        _propose_with_response(blob, {"ok": True, "content": "{unfinished"})


def test_multi_sheet_preview_obeys_global_budget_and_masks_values():
    workbook_sheets = []
    for index in range(8):
        workbook_sheets.append(("Sheet%d" % index,
                                [["Category", "Value"]] + [["Target %d" % i, 987654321 + i]
                                                            for i in range(1, 31)]))
    blob = make_xlsx(workbook_sheets)
    captured = {}

    def fake_chat(provider, key, messages, max_tokens, **kwargs):
        captured["prompt"] = messages[1]["content"]
        captured["max_tokens"] = max_tokens
        captured["kwargs"] = kwargs
        return {"ok": True, "content": json.dumps({"candidates": []})}

    with mock.patch.object(wc.providers, "get_config", return_value={
            "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="mock-key"), \
         mock.patch.object(wc.ai, "chat", side_effect=fake_chat):
        with pytest.raises(wc.WorkbookCandidateError, match="人工复核"):
            wc.propose_candidates(blob, ["Target 1"], "cells")

    context = json.loads(captured["prompt"].split("工作簿结构：", 1)[1])
    assert len(context["workbook_sheets"]) == 8
    previews = [sheet["preview"] for sheet in context["workbook_sheets"]]
    assert sum(map(len, previews)) <= wc.PREVIEW_TOTAL_ROWS
    assert sum(len(row["cells"]) for preview in previews for row in preview) <= wc.PREVIEW_TOTAL_CELLS
    assert all(len(preview) <= wc.PREVIEW_ROWS for preview in previews)
    assert any(row["row"] == 1 for preview in previews for row in preview)
    assert "987654321" not in captured["prompt"]
    assert "<numeric>" in captured["prompt"]
    assert captured["max_tokens"] == wc.OUTPUT_MAX_TOKENS
    assert captured["kwargs"] == {
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }
    assert 0 < captured["max_tokens"] <= 2000


def test_source_integer_value_and_csv_preserve_integer_precision():
    exact = 9007199254740992
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", exact]])])
    sheets = wc.inspect_workbook(blob)
    _, rows, complete = wc.extract_standard_rows(blob, proposal(start=2, end=2), sheets)
    assert complete is True
    assert rows[0]["value"] == exact
    assert str(exact) in wc.standard_csv(rows)


def test_sparse_preview_keeps_original_row_and_cell_coordinates_with_masked_numbers():
    wb = Workbook()
    ws = wb.active
    ws.title = "Sparse"
    ws["C1"] = "Header"
    ws["B2"] = 123456789
    ws["D2"] = "after gap"
    ws["A4"] = "A4"
    ws["E4"] = 98.75
    ws["C6"] = "Last"
    wb.create_sheet("Empty")
    buf = io.BytesIO()
    wb.save(buf)

    sheets = wc.inspect_workbook(buf.getvalue())
    preview = sheets[0]["preview"]
    assert [row["row"] for row in preview] == [1, 2, 4, 6]
    assert [[cell["cell"] for cell in row["cells"]] for row in preview] == [
        ["C1"], ["B2", "D2"], ["A4", "E4"], ["C6"]]
    assert preview[1]["cells"][0]["text"] == "<numeric>"
    assert preview[2]["cells"][1]["text"] == "<numeric>"
    assert all(cell["text"] not in {"123456789", "98.75"}
               for row in preview for cell in row["cells"])
    assert sheets[1]["preview"] == []


def test_text_stored_numbers_are_masked_from_ai_preview():
    blob = make_xlsx([("Data", [["Category", "Value", "Note"],
                                ["Group 1", "12.5%", "n=30"], ["Group 2", "1,234", "dose -0.25"],
                                ["组别十二", "十二点五", "百分之五"],
                                ["正常负荷十字绣", "人民币壹佰贰拾元整", "n=30"],
                                ["类别标签", "兩百圓整", "壹佰貳拾圓整"]])])
    sheets = wc.inspect_workbook(blob)
    text = " ".join(cell["text"] for row in sheets[0]["preview"] for cell in row["cells"])
    assert "Group <numeric>" in text
    assert "<numeric>%" in text
    assert "n=<numeric>" in text
    assert "1,234" not in text
    assert "-0.25" not in text
    assert "十二点五" not in text
    assert "百分之五" not in text
    assert "壹佰贰拾" not in text
    assert "兩百圓整" not in text
    assert "壹佰貳拾圓整" not in text
    assert "正常负荷十字绣" in text


def test_direct_header_extracts_source_from_original_cells_and_exports_provenance():
    blob = make_xlsx([("Data", [["Category", "Count"], ["A", 10], ["B", 20], ["C", 30]])])
    result = run_with_ai(blob, [proposal()])
    assert result["status"] == "ready"
    assert [r["value"] for r in result["standard_rows"]] == [10.0, 20.0, 30.0]
    assert [r["source_cell"] for r in result["standard_rows"]] == ["B2", "B3", "B4"]
    assert "A,,10,cells,Data,B2,A2,,ready," in result["standard_csv"]
    assert result["metric"]["denominator"] == 3


def test_wide_table_expands_value_columns_to_series_with_cell_provenance():
    blob = make_xlsx([("Data", [["Category", "Control", "Treatment"],
                                ["A", 10, 20], ["B", 30, 40]])])
    readings = []
    for category, series, value in [("A", "Control", 10), ("A", "Treatment", 20),
                                    ("B", "Control", 30), ("B", "Treatment", 40)]:
        readings.extend(fake_readings([category], [value]))
        readings[-1]["series"] = series
    candidate = proposal(end=3, value_cols=["B", "C"])
    body = json.dumps({"candidates": [candidate]}, ensure_ascii=False)
    with mock.patch.object(vlm_chart_reader, "read_chart", return_value=readings), \
         mock.patch.object(wc.providers, "get_config", return_value={
             "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="never-return-this"), \
         mock.patch.object(wc.ai, "chat", return_value={"ok": True, "content": body}):
        result = chart_upload.analyze_structured(make_png(), blob, "ecloud")

    assert result["status"] == "ready"
    assert [(r["category"], r["series"], r["value"]) for r in result["standard_rows"]] == [
        ("A", "Control", 10.0), ("A", "Treatment", 20.0),
        ("B", "Control", 30.0), ("B", "Treatment", 40.0)]
    assert [r["source_cell"] for r in result["standard_rows"]] == ["B2", "C2", "B3", "C3"]
    assert [r["series_cell"] for r in result["standard_rows"]] == ["B1", "C1", "B1", "C1"]
    assert result["metric"]["denominator"] == 4
    assert "B2" in result["standard_csv"] and "C3" in result["standard_csv"]


def test_uncached_formula_in_wide_value_column_remains_review_without_imputation():
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    for row in [["Category", "Control", "Treatment"], ["A", 10, "=1+9"], ["B", 30, 40]]:
        ws.append(row)
    buf = io.BytesIO(); wb.save(buf)
    blob = buf.getvalue()
    sheets = wc.inspect_workbook(blob)
    _, rows, complete = wc.extract_standard_rows(
        blob, proposal(end=3, value_cols=["B", "C"]), sheets)
    formula_row = next(row for row in rows if row["source_cell"] == "C2")
    assert formula_row["status"] == "review"
    assert formula_row["value"] is None
    assert "缓存" in formula_row["reason"]
    assert complete is False


def test_wide_candidate_rejects_overlapping_or_duplicate_value_columns():
    blob = make_xlsx([("Data", [["Category", "Control", "Treatment"],
                                ["A", 10, 20], ["B", 30, 40]])])
    with pytest.raises(wc.WorkbookCandidateError):
        run_with_ai(blob, [proposal(end=3, value_cols=["A", "B"])])
    with pytest.raises(wc.WorkbookCandidateError):
        run_with_ai(blob, [proposal(end=3, value_cols=["B", "B"])])


def test_single_candidate_can_select_one_sheet_from_many():
    blob = make_xlsx([("Notes", [["title"], ["not data"]]),
                      ("Measured", [["Group", "Mean (cells)"], ["A", 12], ["B", 15], ["C", 18]])])
    result = run_with_ai(blob, [proposal(sheet="Measured", value="B")])
    assert result["candidate"]["sheet"] == "Measured"
    assert result["standard_rows"][0]["source_sheet"] == "Measured"
    assert result["standard_rows"][0]["source_cell"] == "B2"


def test_single_candidate_with_review_reason_still_requires_confirmation():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    result = run_with_ai(blob, [proposal()], review_reason="表内可能存在其他重复区域")
    assert result["status"] == "awaiting_selection"
    assert result["candidate_count"] == 1
    assert result["standard_csv"] is None


def test_ambiguous_repeated_headers_require_human_selection():
    blob = make_xlsx([("First", [["Group", "Value"], ["A", 1], ["B", 2], ["C", 3]]),
                      ("Second", [["Group", "Value"], ["A", 4], ["B", 5], ["C", 6]])])
    result = run_with_ai(blob, [proposal(sheet="First", value="B"),
                                proposal(sheet="Second", value="B")])
    assert result["status"] == "awaiting_selection"
    assert result["candidate_count"] == 2
    assert result["standard_csv"] is None


def test_blank_row_inside_ai_range_stays_review_and_downgrades_metric():
    blob = make_xlsx([("Data", [["Title", None], ["Category", "Value"],
                                ["A", 10], [None, None], ["C", 30]])])
    result = run_with_ai(blob, [proposal(header=2, start=3, end=5, value="B")], labels=["A", "C"])
    assert result["standard_rows"][1]["status"] == "review"
    assert "空" in result["standard_rows"][1]["reason"]
    assert result["metric"]["state"] == "review"
    assert "待复核" in result["metric"]["name"]


def test_candidate_range_title_and_repeated_header_rows_stay_review():
    blob = make_xlsx([("Data", [["Category", "Value"], ["Figure 2a", "Mean"],
                                ["A", 10], ["Figure 2", 999],
                                ["Category", "Value"], ["B", 20]])])
    result = run_with_ai(blob, [proposal(start=2, end=6)], labels=["A", "B"])
    assert result["standard_rows"][0]["status"] == "review"
    assert "标题" in result["standard_rows"][0]["reason"]
    assert result["standard_rows"][2]["status"] == "review"
    assert "疑似标题" in result["standard_rows"][2]["reason"]
    assert result["standard_rows"][3]["status"] == "review"
    assert "重复表头" in result["standard_rows"][3]["reason"]
    assert result["metric"]["state"] == "review"


def test_valid_categories_that_prefix_title_words_are_not_flagged():
    labels = ["Tableau", "Chartreuse", "Panelist"]
    blob = make_xlsx([("Data", [["Category", "Value"], [labels[0], 10],
                                [labels[1], 20], [labels[2], 30]])])
    result = run_with_ai(blob, [proposal()], labels=labels, values=[10, 20, 30])
    assert result["status"] == "ready"
    assert all(row["status"] == "ready" for row in result["standard_rows"])


def test_formula_without_cached_result_is_never_imputed():
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    for row in [["Category", "Value"], ["A", "=1+9"], ["B", 20], ["C", 30]]:
        ws.append(row)
    buf = io.BytesIO(); wb.save(buf); blob = buf.getvalue()
    result = run_with_ai(blob, [proposal()])
    first = result["standard_rows"][0]
    assert first["status"] == "review"
    assert first["value"] is None
    assert "缓存" in first["reason"]
    assert result["metric"]["state"] == "review"


def test_out_of_range_ai_coordinates_are_rejected():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    with pytest.raises(wc.WorkbookCandidateError, match="候选坐标校验失败"):
        run_with_ai(blob, [proposal(header=1, start=2, end=5)])


@pytest.mark.parametrize("candidate_changes", [{"reason": None}, {"reason": 7}])
def test_candidate_reason_must_match_declared_string_schema(candidate_changes):
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    with pytest.raises(wc.WorkbookCandidateError, match="复核说明必须"):
        run_with_ai(blob, [{**proposal(), **candidate_changes}])


def test_review_reason_must_be_string_or_null():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    with pytest.raises(wc.WorkbookCandidateError, match="review_reason 必须"):
        run_with_ai(blob, [proposal()], review_reason={"not": "a string"})


def test_ai_may_not_return_values_or_unrequested_fields():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    candidate = {**proposal(), "standard_value": 12345}
    with pytest.raises(wc.WorkbookCandidateError, match="非结构化字段"):
        run_with_ai(blob, [candidate])


def test_provider_quota_error_is_returned_without_secret_material():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(["A", "B", "C"], chart_id=chart_id)), \
         mock.patch.object(wc.providers, "get_config", return_value={
             "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="private-test-key"), \
         mock.patch.object(wc.ai, "chat", return_value={"ok": False,
             "error": "供应商返回 HTTP 429: quota exceeded private-test-key"}):
        with pytest.raises(wc.WorkbookCandidateError, match="HTTP 429") as exc:
            chart_upload.analyze_structured(make_png(), blob, "ecloud")
    assert "private-test-key" not in str(exc.value)


def test_duplicate_standard_category_series_is_not_reused_for_scoring():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["A", 11], ["B", 20]])])
    result = run_with_ai(blob, [proposal(start=2, end=4)], labels=["A", "B"], values=[10, 20])
    assert result["status"] == "awaiting_selection"
    assert "重复" in result["review_reason"]
    assert result["comparison"] == []
    assert result["metric"]["numerator"] == 0
    assert result["metric"]["state"] == "review"


def test_extra_unmapped_chart_category_downgrades_aggregate_metric():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    result = run_with_ai(blob, [proposal()], labels=["A", "B", "C", "Unexpected"],
                        values=[10, 20, 30, 42])
    assert result["metric"]["state"] == "review"
    assert result["metric"]["name"] == "暂定一致率（待复核；未读/待复核点计为不一致）"
    extra = next(r for r in result["comparison"] if r["comparison_status"] == "unmatched_chart")
    assert extra["category"] == "Unexpected"


def test_missing_chart_category_remains_in_expected_denominator():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    result = run_with_ai(blob, [proposal()], labels=["A", "C"], values=[10, 30])
    assert result["metric"]["state"] == "review"
    assert result["metric"]["denominator"] == 3
    assert result["metric"]["numerator"] == 2
    assert "未读/待复核点计为不一致" in result["metric"]["name"]
    missed = next(r for r in result["comparison"] if r["category"] == "B")
    assert missed["comparison_status"] == "not_read"
    assert "分母" in missed["comparison_reason"]


def test_scatter_numeric_x_categories_align_across_numeric_text_formats():
    chart_rows = [{
        "index": 0, "chart_id": "scatter-1", "chart_type": "scatter",
        "category": "1.0", "series": "单系列", "chart_value": 2.5,
        "value_source": "printed", "unit": "mg/L", "image_unit": "mg/L",
        "confidence": 0.95, "status": "recognized", "reason": "",
    }]
    standard_rows = [{
        "category": "1", "series": "", "value": 2.5, "unit": "mg/L",
        "source_sheet": "Data", "source_cell": "B2", "status": "ready", "reason": "",
    }]
    comparison, metric = chart_upload._compare_rows(
        chart_rows, standard_rows, {"series_col": None, "unit": "mg/L"}, True)
    assert comparison[0]["comparison_status"] == "matched"
    assert comparison[0]["chart_value"] == 2.5
    assert metric["state"] == "complete"
    assert metric["numerator"] == metric["denominator"] == 1


def test_chart_reading_csv_excludes_source_and_comparison_retains_provenance_and_tolerance():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 60], ["B", 85], ["C", 70]])])
    result = run_with_ai(blob, [proposal()], values=[60.3421, 85, 70])

    chart_rows = list(csv.DictReader(io.StringIO(result["chart_csv"])))
    assert set(chart_rows[0]) == {
        "index", "chart_id", "chart_title", "chart_type", "category", "series", "chart_value",
        "unit", "value_axis_title", "value_source", "position", "axis", "confidence", "confidence_level", "status", "reason",
        "tick_extrapolated",
    }
    assert all(row["tick_extrapolated"] == "" for row in chart_rows)
    assert chart_rows[0]["value_source"] == "printed"
    assert [row["chart_value"] for row in chart_rows] == ["60.3421", "85.0", "70.0"]
    assert all(not {"source_sheet", "source_cell", "source_value"}.intersection(row)
               for row in result["chart_rows"])

    standard_rows = list(csv.DictReader(io.StringIO(result["standard_csv"])))
    assert standard_rows[0]["value"] == "60"
    assert standard_rows[0]["source_sheet"] == "Data"
    assert standard_rows[0]["source_cell"] == "B2"

    compared = next(row for row in result["comparison"] if row["category"] == "A")
    assert compared["source_sheet"] == "Data"
    assert compared["source_cell"] == "B2"
    assert compared["value"] == 60
    assert compared["chart_value"] == 60.3421
    assert compared["comparison_status"] == "matched"
    assert result["metric"]["state"] == "complete"
    assert result["metric"]["name"] == "标准点读数一致率（±5%规则；非盲测准确率）"
    assert result["metric"]["numerator"] == 3
    assert result["metric"]["denominator"] == 3
    assert "图上漏读也计入" in result["metric"]["note"]
    assert "60.3421 对 60.0000" in result["metric"]["note"]


def test_corrupt_workbook_has_clear_error():
    with pytest.raises(wc.WorkbookCandidateError, match="损坏|有效的 XLSX"):
        wc.inspect_workbook(b"not-an-xlsx")


def test_confirm_revalidates_coordinates_without_calling_ai():
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    candidate = proposal()
    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(["A", "B", "C"], chart_id=chart_id)), \
         mock.patch.object(wc.ai, "chat", side_effect=AssertionError("AI must not run on confirm")):
        result = chart_upload.analyze_structured(make_png(), blob, "ecloud", candidate)
    assert result["selection_source"] == "用户确认候选"
    assert result["standard_rows"][2]["source_cell"] == "B4"


def test_http_analyze_and_confirm_contract_validates_uploads_and_coordinates():
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    client = app.test_client()
    blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(["A", "B", "C"], chart_id=chart_id)), \
         mock.patch.object(wc.providers, "get_config", return_value={
             "id": "ecloud", "model": "deepseek-v4.1-flash"}), \
         mock.patch.object(wc.providers, "get_api_key", return_value="private-test-key"), \
         mock.patch.object(wc.ai, "chat", return_value={"ok": True,
             "content": json.dumps({"candidates": [proposal()]})}):
        response = client.post("/api/chart-upload/analyze", data={
            "image": (io.BytesIO(make_png()), "chart.png"),
            "source": (io.BytesIO(blob), "data.xlsx"),
            "provider_id": "ecloud"})
    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    assert payload["standard_rows"][0]["source_cell"] == "B2"
    assert "source_cell" not in payload["chart_csv"].splitlines()[0]
    assert payload["comparison"][0]["source_sheet"] == "Data"
    assert payload["comparison"][0]["source_cell"] == "B2"
    assert "private-test-key" not in response.get_data(as_text=True)

    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(["A", "B", "C"], chart_id=chart_id)), \
         mock.patch.object(wc.ai, "chat", side_effect=AssertionError("AI must not run without XLSX")):
        response = client.post("/api/chart-upload/analyze", data={
            "image": (io.BytesIO(make_png()), "chart.png")})
    assert response.status_code == 200, response.get_json()
    image_only = response.get_json()
    assert image_only["status"] == "image_only"
    assert image_only["standard_csv"] is None
    assert image_only["chart_csv"]
    assert image_only["metric"]["state"] == "unavailable"

    invalid = {**proposal(), "data_end_row": 999}
    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(["A", "B", "C"], chart_id=chart_id)):
        response = client.post("/api/chart-upload/confirm", data={
            "image": (io.BytesIO(make_png()), "chart.png"),
            "source": (io.BytesIO(blob), "data.xlsx"),
            "candidate": json.dumps(invalid)})
    assert response.status_code == 422
    assert "越界" in response.get_json()["error"]

    with mock.patch.object(vlm_chart_reader, "read_chart", side_effect=lambda image_bytes, chart_id="chart-1", provider_id=None: fake_readings(["A", "B", "C"], chart_id=chart_id)):
        response = client.post("/api/chart-upload/analyze", data={
            "image": (io.BytesIO(make_png()), "chart.png"),
            "source": (io.BytesIO(b"broken"), "data.xlsx")})
    assert response.status_code == 422
    assert "损坏" in response.get_json()["error"]


def test_chart_upload_assets_metadata_original_integrity_and_processing_copy(tmp_path, monkeypatch):
    from backend import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    raw_image = make_png()
    source_blob = make_xlsx([("Data", [["Category", "Value"], ["A", 10], ["B", 20], ["C", 30]])])
    flask_app = Flask(__name__)
    flask_app.testing = True
    _register_routes(flask_app)
    client = flask_app.test_client()
    result = {"status": "awaiting_selection", "metric": {}, "chart": {}, "candidates": []}
    with mock.patch.object(chart_upload, "analyze_structured", return_value=result) as analyze, \
         mock.patch.object(chart_image_assets, "prepare_image_asset", wraps=chart_image_assets.prepare_image_asset) as prepare, \
         mock.patch.object(chart_image_assets.ChartImageAsset, "create_working_copy", autospec=True,
                           side_effect=chart_image_assets.ChartImageAsset.create_working_copy) as working_copy:
        response = client.post("/api/chart-upload/analyze", data={
            "image": (io.BytesIO(raw_image), "plot.png"),
            "source": (io.BytesIO(source_blob), "data.xlsx")})
        assert response.status_code == 200, response.get_json()
        payload = response.get_json()
        metadata = payload["image_asset"]
        assert metadata["asset_id"]
        assert metadata["safe_filename"] == "plot.png"
        assert (metadata["width"], metadata["height"]) == (32, 20)
        assert metadata["byte_size"] == len(raw_image)
        assert metadata["sha256"] == __import__("hashlib").sha256(raw_image).hexdigest()

        original_path = config.DATA_DIR / "chart_image_assets" / metadata["asset_id"] / metadata["safe_filename"]
        assert original_path.read_bytes() == raw_image
        assert __import__("hashlib").sha256(original_path.read_bytes()).hexdigest() == metadata["sha256"]
        analyze_image_bytes = analyze.call_args.args[0]
        assert analyze_image_bytes != b"not an image"
        assert working_copy.call_count == 1, "analyze must decode a fresh working copy"
        assert working_copy.call_args.args[0].original_bytes == raw_image
        assert original_path.read_bytes() == raw_image, "analysis must not mutate the saved original"
        assert prepare.call_count == 1

    from backend import vlm_subplot_detector
    with mock.patch.object(vlm_subplot_detector, "detect_subplots", return_value={
            "is_composite": False, "panels": [{
                "id": "P1", "label": "unknown", "normalized_box": [0, 0, 1, 1],
                "shared_axes_group": None, "chart_types": ["bar"],
                "confidence": 0.9, "review_flags": [],
            }]}):
        response = client.post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(raw_image), "regions.png")})
    assert response.status_code == 200, response.get_json()
    region_meta = response.get_json()["image_asset"]
    assert (region_meta["width"], region_meta["height"]) == (32, 20)
    region_path = config.DATA_DIR / "chart_image_assets" / region_meta["asset_id"] / region_meta["safe_filename"]
    assert region_path.read_bytes() == raw_image

    invalid = client.post("/api/chart-upload/analyze", data={
        "image": (io.BytesIO(b"not an image"), "broken.png")})
    assert invalid.status_code == 422
    assert "图像校验/保存" in invalid.get_json()["error"]
