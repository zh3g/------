import csv
import io
import json

import pytest
from flask import Flask
from openpyxl import Workbook

from backend import bar_tolerance, chart_diagnostics, chart_result_cache, chart_upload, csv_candidates
from backend import workbook_candidates as wc


def reading(category, series="单系列", value=1, unit="g", **fields):
    return {"category": category, "series": series, "chart_type": "bar", "chart_value": value,
            "value_source": "printed", "image_height": 100, "unit": unit, "image_unit": unit,
            "status": "recognized", **fields}


def standard(category, series="", value=1, unit="g"):
    return {"category": category, "series": series, "value": value, "unit": unit,
            "status": "ready", "source_sheet": "Data", "source_cell": "B2"}


def workbook(records, percent_cells=()):
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    for row in records:
        ws.append(row)
    for address in percent_cells:
        ws[address].number_format = "0.0%"
    stream = io.BytesIO()
    wb.save(stream)
    wb.close()
    return stream.getvalue()


@pytest.mark.parametrize(("source_label", "image_label", "source_unit", "image_unit", "hit"), [
    ("G+/+", "G-/-", "g", "g", False), ("G+", "G-", "g", "g", False),
    ("G", "G", "g", "µg", False), ("G", "G", "mM", "mm", False),
    ("G", "G", "%", "‰", False), ("G−/−", "G-/-", "µg", "μg", True),
])
def test_semantic_keys_and_units(source_label, image_label, source_unit, image_unit, hit):
    _, metric = chart_upload._compare_rows([reading(image_label, unit=image_unit)],
                                            [standard(source_label, unit=source_unit)],
                                            {"unit": source_unit}, True)
    assert metric["numerator"] == int(hit)


def test_duplicate_image_category_and_closed_boundary():
    chart = [reading("A"), reading("A"), reading("B", value=1.05)]
    rows, metric = chart_upload._compare_rows(chart, [standard("A"), standard("B")], {"unit": "g"}, True)
    assert [r["comparison_status"] for r in rows[:2]] == ["review", "matched"]
    assert (metric["numerator"], metric["denominator"]) == (1, 2)
    assert not bar_tolerance.within_limit(.050001, .05)


def test_excel_displayed_percent_and_ambiguous_decimal():
    blob = workbook([["Category", "Share"], ["A", .15], ["B", "1,5"], ["C", "1,234"]], ["B2"])
    candidate = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=4,
                     category_col="A", value_col="B", unit="%", reason="")
    args = (blob, candidate, wc.inspect_workbook(blob))
    _, rows, complete = wc.extract_standard_rows(*args)
    assert not complete
    assert (rows[0]["value"], rows[0]["raw_value"], rows[0]["value_scale"]) == (15, .15, "excel_percent_x100")
    assert rows[1]["status"] == "review" and rows[1]["value"] is None
    assert rows[2]["value"] == 1234
    result = chart_upload._complete_workbook({"chart_types": ["bar"]}, [reading("A", value=15, unit="%")],
                                              *args, None, "用户确认候选")
    assert result["comparison"][0]["comparison_status"] == "matched"
    csv_blob = "Category;Share\nA;15%\nB;1,5\nC;1,234".encode()
    _, rows, complete = csv_candidates.extract_standard_rows(csv_blob, dict(
        header_row=1, data_start_row=2, data_end_row=4, category_col=1, value_col=2, unit="%"))
    assert not complete
    exported = list(csv.DictReader(io.StringIO(csv_candidates.standard_csv(rows))))
    assert [(r["raw_value"], r["numeric_value"]) for r in exported] == [("15%", "15"), ("1,5", ""), ("1,234", "1234")]


def test_swapped_aggregate_labels_and_missing_pairs():
    blob = workbook([["Group", "Response"], ["Right", 1], ["Left", 2]])
    groups = [dict(category=name, series="", range=f"B{i}:B{i}", category_cell=f"A{i}", operation="mean")
              for i, name in [(2, "Left"), (3, "Right")]]
    rule = dict(mode="aggregate", sheet="Data", groups=groups, header_rows=[1], unit="g", reason="")
    result = chart_upload._complete_workbook({"chart_types": ["bar"]}, [reading("Left"), reading("Right", value=2)],
                                              blob, rule, wc.inspect_workbook(blob), None, "用户确认候选")
    assert result["metric"]["numerator"] == 0
    assert all("标签" in r["reason"] for r in result["standard_rows"])
    missing_pair = {"groups": [dict(category="A", series="X"), dict(category="B", series="Y")]}
    with pytest.raises(wc.WorkbookCandidateError, match="组合"):
        wc.validate_group_coverage(missing_pair, [("A", "X"), ("A", "Y"), ("B", "Y")])


def test_repeated_rows_trigger_masked_retry_then_python_aggregation(monkeypatch):
    blob = workbook([["Group", "Mass"], ["A", 876543.25], ["A", 1], ["B", 2], ["B", 4]])
    ordinary = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=5,
                    category_col="A", value_col="B", unit="g", reason="")
    aggregate = dict(mode="aggregate", sheet="Data", header_rows=[1], unit="g", reason="",
                     groups=[dict(category=name, series="", range=f"B{i}:B{i+1}", category_cell=f"A{i}",
                                  operation="mean") for name, i in [("A", 2), ("B", 4)]])
    replies = iter([ordinary, aggregate])
    prompts = []
    monkeypatch.setattr(wc.providers, "get_config", lambda _: {"id": "test"})
    monkeypatch.setattr(wc.providers, "get_api_key", lambda _: "key")
    def propose(provider, key, messages):
        prompts.append(messages[-1]["content"])
        return {"candidates": [next(replies)]}
    monkeypatch.setattr(wc, "_request_structure", propose)
    sheets, [rule], reason = wc.propose_candidates(blob, ["A", "B"], "g", chart_types=["bar"],
                                                   chart_keys=[("A", "单系列"), ("B", "单系列")])
    assert reason is None and len(prompts) == 2 and "重复" in prompts[1]
    assert all("876543.25" not in p for p in prompts)
    _, rows, complete = wc.extract_standard_rows(blob, rule, sheets)
    assert complete and [r["value"] for r in rows] == [(876543.25 + 1) / 2, 3]


def test_swap_reuses_pixel_limit_and_connects_space_padded_csv_keys():
    axis = dict(value_axis="y", scale="linear", baseline_value=0,
                ticks=[dict(coordinate=y, value=v) for y, v in [(1, 0), (.5, 500), (0, 1000)]])
    chart = [reading(cat.strip(), s, 212-v, axis=axis, value_source="estimated")
             for cat in (" A ", "B", "C") for s, v in [("Control", 100), ("Treatment", 112)]]
    src = [standard(cat, s, v) for cat in (" A ", "B", "C") for s, v in [("Control", 100), ("Treatment", 112)]]
    rows, metric = chart_upload._compare_rows(chart, src, {"series_col": "B", "unit": "g"}, True)
    assert metric["numerator"] == 6
    swap = chart_diagnostics.diagnose({"chart_types": ["bar"]}, chart, rows)["group_swap"]
    pair, = swap["pairs"]
    assert pair["original"]["hits"] == pair["swapped"]["hits"] == 6 and swap["status"] == "review"
    assert {p["category"] for p in pair["evidence"]} == {"A", "B", "C"}
    assert all(p["source_cell"] == "B2" for p in pair["evidence"])


def test_near_zero_visible_bar_and_fully_missing_reading():
    axis = dict(value_axis="y", scale="linear", baseline_value=10,
                ticks=[dict(coordinate=y, value=v) for y, v in [(1, 10), (.5, 60), (0, 110)]])
    chart = [reading(c, value=v, axis=axis) for c, v in [("A", 10.000001), ("B", 11)]]
    src = [standard(r["category"], value=r["chart_value"]) for r in chart]
    comparison, _ = chart_upload._compare_rows(chart, src, {"unit": "g"}, True)
    pair, = chart_diagnostics.diagnose({"chart_types": ["bar"]}, chart, comparison)["axis_truncation"]["visual_amplification"]
    assert not pair["computable"] and pair["amplification_factor"] is None and "过小" in pair["reason"]
    blob = workbook([["Category", "Value"], ["C", 1]])
    result = chart_upload._complete_workbook({"chart_types": ["bar"]}, chart, blob, dict(
        sheet="Data", header_row=1, data_start_row=2, data_end_row=2, category_col="A", value_col="B", unit="g", reason=""),
        wc.inspect_workbook(blob), None, "用户确认候选")
    assert result["source_range_complete"] and result["status"] == result["metric"]["state"] == "review"
    assert result["metric"]["numerator"] == 0 and result["metric"]["denominator"] == 1


def test_cache_rejects_awaiting_and_can_invalidate_complete_result():
    app = Flask(__name__)
    app.register_blueprint(chart_result_cache.blueprint)
    client = app.test_client()
    url = "/api/chart-result-cache/" + "c" * 64
    assert client.put(url, json={"result": {"status": "ready"}}).status_code == 200
    assert client.put(url, json={"result": {"status": "awaiting_selection"}}).status_code == 400
    assert client.get(url).json["result"]["status"] == "ready"
    assert client.delete(url).status_code == 200 and not client.get(url).json["found"]

def test_legacy_confirm_reuses_signed_original_image_and_provider(monkeypatch):
    from PIL import Image
    from backend import app as backend_app, providers, vlm_chart_reader
    from backend.tests.test_chart_upload_vlm_integration import reading as model_reading

    image = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(image, "JPEG")
    raw = image.getvalue()
    book = workbook([["Category", "Value"], ["A", 1]])
    proposal = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=2,
                    category_col="A", value_col="B", unit="g", reason="")
    real_rule = wc.validate_candidate(proposal, wc.inspect_workbook(book), blob=book)
    monkeypatch.setattr(wc, "propose_candidates", lambda *a, **kw: (wc.inspect_workbook(book), [real_rule], "确认来源"))
    monkeypatch.setattr(providers, "get_config", lambda p: {"id": p, "model": "m", "base_url": "local"})
    calls = []
    def read(image, chart_id, provider_id):
        calls.append(chart_id)
        return [model_reading(chart_id=chart_id, category="A", series="单系列", value=1, value_source="printed", unit="g")]
    monkeypatch.setattr(vlm_chart_reader, "read_chart", read)
    app = Flask(__name__)
    backend_app._register_routes(app)
    client = app.test_client()
    def form():
        return {"image": (io.BytesIO(raw), "plot.jpg"), "source": (io.BytesIO(book), "source.xlsx"), "provider_id": "p1"}
    pending = client.post("/api/chart-upload/analyze", data=form()).get_json()
    assert pending["status"] == "awaiting_selection"
    payload = {"chart_snapshot": pending["chart_snapshot"], "candidate": json.dumps(pending["candidates"][0]["candidate"])}
    confirmed = client.post("/api/chart-upload/confirm", data={**form(), **payload})
    assert confirmed.status_code == 200, confirmed.json
    assert confirmed.json["chart_rows"] == pending["chart_rows"]
    changed = client.post("/api/chart-upload/confirm", data={**form(), **payload, "provider_id": "p2"})
    assert changed.status_code == 422 and len(calls) == 1

def test_composite_label_anchor_alias_and_percent_evidence():
    blob = workbook([["Species", "Age", "Measurement"], ["Killifish", "06w", .15]], ["C2"])
    group = dict(category="Killifish (06w)", series="", category_cell="A2", range="C2:C2", operation="mean")
    rule = dict(sheet="Data", mode="aggregate", groups=[group], header_rows=[1], unit=None, reason="")
    result = chart_upload._complete_workbook({"chart_types": ["bar"]}, [reading("Killifish (06w)", value=15, unit="%")],
                                              blob, rule, wc.inspect_workbook(blob), None, "用户确认候选")
    assert result["metric"]["numerator"] == 1
    row, = result["standard_rows"]
    assert row["category_cell"] == "A2, B2" and row["source_category"] == "Killifish 06w"
    assert row["value_scale"] == "excel_percent_x100" and row["raw_values"] == [.15]
    alias = dict(rule, groups=[dict(group, category="Young")], category_aliases={"Young": "Killifish (06w)"})
    _, [row], complete = wc.extract_standard_rows(blob, alias, wc.inspect_workbook(blob))
    assert complete and row["source_category"] == "Killifish 06w"


def test_failed_diagnostic_preserves_completed_comparison_and_exports(monkeypatch):
    def fail(*args):
        raise RuntimeError("diagnostic failure")
    monkeypatch.setattr(chart_diagnostics, "_group_swap", fail)
    blob = workbook([["Group", "Value"], ["A", 1]])
    rule = dict(sheet="Data", header_row=1, data_start_row=2, data_end_row=2,
                category_col="A", value_col="B", unit="g", reason="")
    result = chart_upload._complete_workbook({"chart_types": ["bar"]}, [reading("A")],
                                              blob, rule, wc.inspect_workbook(blob), None, "用户确认候选")
    assert result["diagnostics"]["group_swap"]["status"] == "review"
    assert result["comparison"][0]["comparison_status"] == "matched"
    assert result["chart_csv"] and result["standard_csv"]

@pytest.mark.parametrize("mode", ["rows", "aggregate"])
def test_alias_cannot_reverse_genotype_signs(mode):
    blob = workbook([["Group", "Value"], ["G-/-", 1]])
    candidate = dict(sheet="Data", unit="g", reason="", category_aliases={"G+/+": "G-/-"})
    if mode == "rows":
        candidate.update(header_row=1, data_start_row=2, data_end_row=2, category_col="A", value_col="B")
    else:
        candidate.update(mode=mode, header_rows=[1], groups=[
            dict(category="G+/+", series="", category_cell="A2", range="B2:B2", operation="mean")])
    with pytest.raises(wc.WorkbookCandidateError, match="正负号"):
        wc.extract_standard_rows(blob, candidate, wc.inspect_workbook(blob))

