"""Tests for isolated CSV structure proposals and source-value extraction."""
from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import csv_candidates as cc  # noqa: E402


def csv_bytes(rows, delimiter=",", encoding="utf-8"):
    out = io.StringIO(newline="")
    csv.writer(out, delimiter=delimiter, lineterminator="\r\n").writerows(rows)
    return out.getvalue().encode(encoding)


def proposal(header=1, start=2, end=3, category=1, series=None, value=2, unit="cells", reason=""):
    return {"header_row": header, "data_start_row": start, "data_end_row": end,
            "category_col": category, "series_col": series, "value_col": value,
            "unit": unit, "reason": reason}


def mock_ai(blob, candidates, name="measurements.csv", review_reason=None):
    payload = json.dumps({"candidates": candidates, "review_reason": review_reason}, ensure_ascii=False)
    with mock.patch.object(cc.providers, "get_config", return_value={"id": "ecloud", "model": "configured-model"}), \
         mock.patch.object(cc.providers, "get_api_key", return_value="secret-test-key"), \
         mock.patch.object(cc.ai, "chat", return_value={"ok": True, "content": payload}) as chat:
        result = cc.propose_candidates(blob, source_name=name)
    return result, chat


def test_utf8_bom_and_comma_delimiter_numeric_preview_is_masked_before_mock_ai():
    blob = b"\xef\xbb\xbfGroup,Count\r\nA,1,234\r\nB,9.75\r\n"
    (info, candidates, _), chat = mock_ai(blob, [proposal(start=2, end=3)])
    prompt = chat.call_args.args[2][1]["content"]
    assert info["encoding"] == "utf-8-sig"
    assert info["delimiter"] == ","
    assert "1,234" not in prompt and "9.75" not in prompt
    assert "<numeric>" in prompt
    assert candidates[0]["headers"] == {"category": "Group", "series": None, "value": "Count"}


def test_codex_session_csv_candidate_without_api_key(monkeypatch):
    monkeypatch.setenv("CHARTAUDIT_CODEX_CLI", "codex")
    blob = csv_bytes([["Group", "Count"], ["Mouse", 12], ["Zebrafish", 9]])
    response = {"ok": True, "content": json.dumps({"candidates": [proposal()]})}
    with mock.patch.object(cc.providers, "get_api_key", return_value=None), \
         mock.patch.object(cc.ai, "structure_chat", return_value=response) as chat:
        info, candidates, review = cc.propose_candidates(blob, provider_id="codex-session")
    chat.assert_called_once()
    provider, key, _ = chat.call_args.args
    assert provider["id"] == "codex-session" and key is None
    assert candidates == [cc.validate_candidate(proposal(), info)] and review is None


@pytest.mark.parametrize("delimiter,encoding", [("\t", "utf-8"), (";", "gb18030")])
def test_supported_delimiters_and_legacy_encoding(delimiter, encoding):
    blob = csv_bytes([["组别", "均值"], ["甲", "12.50"], ["乙", "3"]], delimiter, encoding)
    info = cc.inspect_csv(blob, "C:\\data\\结果.csv")
    assert info["delimiter"] == delimiter
    assert info["source_name"] == "结果.csv"
    assert info["_rows"][0] == ["组别", "均值"]


def test_header_and_row_bounds_are_validated_against_original_csv():
    blob = csv_bytes([["Title"], ["Group", "Count"], ["A", "10"], ["B", "20"]])
    info = cc.inspect_csv(blob)
    selected, rows, complete = cc.extract_standard_rows(blob, proposal(header=2, start=3, end=4), "x.csv", info)
    assert selected["headers"]["value"] == "Count"
    assert [r["source_row"] for r in rows] == [3, 4]
    assert complete
    with pytest.raises(cc.CsvCandidateError, match="行范围"):
        cc.validate_candidate(proposal(start=3, end=8), info)


def test_exact_unmodified_value_and_file_row_column_provenance_in_export():
    blob = csv_bytes([["Category", "Observed count"], ["A", "0012.500"], ["B", "9,001"]])
    selected, rows, complete = cc.extract_standard_rows(blob, proposal(end=3), "study.csv")
    assert complete
    assert rows[0]["value"] == "0012.500"
    assert rows[0]["raw_value"] == "0012.500"
    assert rows[0]["source_file"] == "study.csv"
    assert (rows[0]["source_row"], rows[0]["source_column"], rows[0]["source_column_name"]) == (2, 2, "Observed count")
    exported = list(csv.DictReader(io.StringIO(cc.standard_csv(rows))))
    assert exported[0]["raw_value"] == "0012.500"
    assert exported[0]["source_row"] == "2"
    assert exported[0]["source_column_name"] == "Observed count"


def test_multiple_candidates_are_returned_without_choosing_and_unknown_unit_flags_review():
    blob = csv_bytes([["Group", "Count", "Rate"], ["A", "10", "0.2"], ["B", "20", "0.3"]])
    _, candidates, review = mock_ai(blob, [proposal(value=2, end=3, unit=None),
                                          proposal(value=3, end=3, unit="ratio")])[0]
    assert len(candidates) == 2
    assert candidates[0]["value_col"] == 2 and candidates[1]["value_col"] == 3
    assert candidates[0]["unit"] is None
    _, rows, complete = cc.extract_standard_rows(blob, candidates[0], "multi.csv")
    assert not complete
    assert all(row["status"] == "review" and "单位未知" in row["reason"] for row in rows)
    assert "必须由用户确认" in review


def test_blank_formula_and_non_numeric_rows_remain_unmodified_but_review():
    blob = csv_bytes([["Group", "Value"], ["A", "=1+2"], ["B", "note"], ["", ""]])
    _, rows, complete = cc.extract_standard_rows(blob, proposal(end=4), "unsafe.csv")
    assert not complete
    assert rows[0]["raw_value"] == "=1+2" and rows[0]["value"] is None
    assert "公式" in rows[0]["reason"]
    assert rows[1]["raw_value"] == "note" and rows[1]["value"] is None
    assert rows[2]["status"] == "review" and "空行" in rows[2]["reason"]


def test_overflow_and_missing_value_column_cells_remain_review_not_zero():
    blob = csv_bytes([["Group", "Value"], ["A", "1e999"], ["B"]])
    _, rows, complete = cc.extract_standard_rows(blob, proposal(end=3), "unsafe-number.csv")
    assert not complete
    assert [row["numeric_value"] for row in rows] == [None, None]
    assert [row["value"] for row in rows] == [None, None]
    assert all(row["status"] == "review" for row in rows)


def test_candidate_extra_fields_and_ambiguous_delimiter_are_rejected():
    blob = csv_bytes([["A", "B"], ["x", "1"]])
    info = cc.inspect_csv(blob)
    with pytest.raises(cc.CsvCandidateError, match="额外字段"):
        cc.validate_candidate({**proposal(end=2), "standard_value": 123}, info)
    with pytest.raises(cc.CsvCandidateError, match="分隔符"):
        cc.inspect_csv(b"one\ntwo\nthree\n")


def test_corrupt_quoted_csv_encoding_and_size_are_rejected():
    with pytest.raises(cc.CsvCandidateError, match="损坏"):
        cc.inspect_csv(b'a,b\n"broken,1\n')
    with pytest.raises(cc.CsvCandidateError, match="大小上限"):
        cc.inspect_csv(b"x" * (cc.MAX_BYTES + 1))


def test_row_and_column_limits_are_enforced():
    rows = [["A", "B"]] + [[str(i), str(i)] for i in range(cc.MAX_ROWS)]
    with pytest.raises(cc.CsvCandidateError, match="行数"):
        cc.inspect_csv(csv_bytes(rows))
    wide = csv_bytes([[str(i) for i in range(cc.MAX_COLS + 1)], ["x"] * (cc.MAX_COLS + 1)])
    with pytest.raises(cc.CsvCandidateError, match="列数"):
        cc.inspect_csv(wide)


def test_model_numeric_output_and_invalid_candidate_are_never_accepted():
    blob = csv_bytes([["Group", "Value"], ["A", "10"]])
    payload = json.dumps({"candidates": [{**proposal(end=2), "value": 999}]})
    with mock.patch.object(cc.providers, "get_config", return_value={"id": "ecloud", "model": "configured-model"}), \
         mock.patch.object(cc.providers, "get_api_key", return_value="secret"), \
         mock.patch.object(cc.ai, "chat", return_value={"ok": True, "content": payload}):
        with pytest.raises(cc.CsvCandidateError, match="额外字段"):
            cc.propose_candidates(blob)
