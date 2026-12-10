"""A selected subplot, the VLM crop and the workbook Figure rows must agree."""
import io
import json

import pytest
from flask import Flask
from openpyxl import Workbook
from PIL import Image

from backend import ai, app, config, providers, workbook_candidates as wc


def test_selected_panel_discards_another_panels_entire_observation(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", False)
    monkeypatch.setattr(app, "_source_image_ocr_boxes", lambda _: [])
    monkeypatch.setattr(providers, "get_config", lambda _: {"id": "codex-session"})
    monkeypatch.setattr(providers, "get_api_key", lambda _: None)
    current = Flask(__name__)
    app._register_routes(current)
    client = current.test_client()
    png = io.BytesIO()
    Image.new("RGB", (180, 100), "white").save(png, format="PNG")

    def request():
        return client.post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(png.getvalue()), "figure.png"), "source_match": "auto",
            "candidate": json.dumps({"id": "panel-6", "label": "F", "box": [.1,.1,.65,.9]})})

    def observation(letter):
        axis, unit, value = ("Troponin-1", "ng/mL", .7) if letter == "E" else ("LDH", "U/mL", .5)
        return dict(panel_label=letter, chart_type="bar", title=axis, y_label=axis, y_unit=unit,
                    points=[dict(category="+/+ I/R", series="", value_source="printed_label",
                                 printed_value=value, confidence="high", review_status="ok")])

    replies = iter(["E", "F", "E", "E"])
    calls = []
    def chat(provider, key, messages, **kw):
        calls.append([p["image_url"]["url"] for p in messages[1]["content"] if p["type"] == "image_url"])
        return {"ok": True, "content": json.dumps(observation(next(replies)))}
    monkeypatch.setattr(ai, "chat", chat)
    res = request()
    assert res.status_code == 200, res.get_json()
    result = res.get_json()
    assert result["provenance"]["candidate_label"] == result["chart"]["verified_panel_label"] == "F"
    assert result["chart"]["value_axis_title"] == "LDH"
    assert result["chart_rows"][0]["unit"] == "U/mL" and result["chart_rows"][0]["chart_value"] == .5
    assert len(calls[0]) == 2 and calls[1] == calls[0][:1]

    res = request()
    assert res.status_code == 422
    assert "所选子图为 F" in res.get_json()["error"] and "comparison" not in res.get_json()
    assert len(calls) == 4


def test_panel_source_rule_retries_other_figure_and_checks_rows_beyond_preview(monkeypatch):
    wb = Workbook()
    ws = wb.active
    ws.append(["Figure", "Condition", "Mean", "Median"])
    ws.append(["1E", "Troponin +/- sham", .0617, .1434])
    ws.append(["1F", "LDH +/- sham", 1.0, .9369])
    ws["A180"] = "1E"
    stream = io.BytesIO()
    wb.save(stream)
    blob = stream.getvalue()
    rules = [dict(sheet=ws.title, header_row=1, data_start_row=i, data_end_row=i, category_col="B",
                  value_col="C", category_aliases={"+/- sham": f"{measure} +/- sham"}, reason="按 Figure 和项目标签定位")
             for i, measure in [(2, "Troponin"), (3, "LDH")]]
    calls = []
    def propose(provider, key, messages):
        prompt = messages[-1]["content"]
        assert "LDH +/- sham" in prompt and "Troponin +/- sham" not in prompt
        assert ".0617" not in prompt and ".9369" not in prompt
        calls.append(prompt)
        return {"candidates": [rules[len(calls)-1]], "review_reason": None}
    monkeypatch.setattr(wc, "_request_structure", propose)
    monkeypatch.setattr(providers, "get_config", lambda _: {"id": "codex-session"})
    monkeypatch.setattr(providers, "get_api_key", lambda _: None)
    sheets, candidates, _ = wc.propose_candidates(blob, ["+/- sham"], "U/mL", chart_types=["bar"],
                                                  chart_title="LDH", panel_label="F")
    assert len(calls) == 2 and candidates[0]["data_start_row"] == 3
    candidate = dict(candidates[0], data_end_row=180)
    with pytest.raises(wc.WorkbookCandidateError, match="A180.*1E.*子图 F"):
        wc.validate_figure_panel(blob, candidate, sheets, "F")
