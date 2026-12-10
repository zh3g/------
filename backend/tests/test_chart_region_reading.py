"""Selected raster/PDF subplot crop integration tests (cloud calls mocked)."""
from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
from flask import Flask
from PIL import Image, ImageDraw
from openpyxl import Workbook

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import chart_upload, config, vlm_chart_reader, workbook_candidates  # noqa: E402
from backend.cwh_reader import enhance as cwh_enhancement  # noqa: E402

from backend.app import (  # noqa: E402
    _boundary_aware_crop,
    _crop_chart_candidate,
    _padded_crop_geometry,
    _register_routes,
)


@pytest.fixture(autouse=True)
def isolate_region_crop_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)


def client():
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    return app.test_client()


def png_bytes():
    image = Image.new("RGB", (120, 80), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 20, 59, 39), fill=(220, 20, 30))
    return _bytes(image, "PNG")


@pytest.mark.parametrize("kind", ["line", "scatter", "pie"])
def test_readers_use_the_exact_png_shown_in_the_wipe(kind, monkeypatch):
    import base64
    from backend import general_chart_reader, line_chart, scatter_coverage

    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", True)
    seen = []

    def capture(image, **kwargs):
        seen.append(image)
        if kind == "pie":
            return {"points": []}
        w, h = Image.open(io.BytesIO(image)).size
        return {"scale": "linear", "plot_box": [0, 0, w, h],
                "x_ticks": [{"pixel": 0, "value": 0}, {"pixel": w, "value": 1}],
                "y_ticks": [{"pixel": 0, "value": 1}, {"pixel": h, "value": 0}]}

    if kind == "pie":
        monkeypatch.setattr(general_chart_reader, "read_pie_chart", capture)
    else:
        module = line_chart if kind == "line" else scatter_coverage
        monkeypatch.setattr(module, "image_rules" if kind == "line" else "propose_image_rules", capture)
        monkeypatch.setattr(module, "source_rules" if kind == "line" else "propose_source_rules",
                            lambda *args, **kw: {"sheet": "Data"})
    web = client()
    def form():
        return {"file": (io.BytesIO(png_bytes()), "test.png"), "source": (io.BytesIO(b"fixture"), "data.xlsx"),
                "candidate": json.dumps({"id": "panel-1", "box": [0, 0, 1, 1], "chart_types": [kind]})}
    path = "general/pie-read" if kind == "pie" else f"{kind}/rules"
    response = web.post("/api/chart-upload/" + path, data=form())
    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    meta = data["enhancement"]
    assert meta["status"] == "enhanced"
    native = "/api/chart-upload/bar-image/" + meta["output_path"].removeprefix("chart_region_crops/")
    assert web.get(native).data == seen[0]
    assert meta["output_sha256"] == hashlib.sha256(seen[0]).hexdigest() != meta["source_sha256"]
    assert list(Image.open(io.BytesIO(seen[0])).size) == data["crop_size"] == meta["reader_input_size"]
    if kind == "pie":
        assert base64.b64decode(data["reader_image_data_url"].split(",")[1]) == seen[0]
    else:
        rule = data["image_rule"]
        assert rule["reader_input_sha256"] == meta["output_sha256"]
        if kind == "line":
            assert data["crop_size"] == meta["source_size"]
            monkeypatch.setattr(line_chart, "validate_source_alignment", lambda *args: None)
            monkeypatch.setattr(line_chart, "run", lambda image, *args: seen.append(image) or {})
            compared = web.post("/api/chart-upload/line/compare", data={**form(), "image_rule": json.dumps(rule)})
            assert compared.status_code == 200 and seen == [seen[0], seen[0]]
        else:
            monkeypatch.setattr(scatter_coverage, "extract_source", lambda *args: [
                {"name": "dot", "status": "可用", "x": .4, "y": .6, "sheet": "Data", "x_cell": "A2", "y_cell": "B2"}])
            compared = web.post("/api/chart-upload/scatter/compare", data={**form(), "image_rule": json.dumps(rule)})
            assert compared.status_code == 200, compared.get_json()
            result = compared.get_json()
            assert result["enhancement"]["output_sha256"] == meta["output_sha256"]
            assert all(run["region_boxes"] for run in result["runs"])
        monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", False)
        stale = web.post(f"/api/chart-upload/{kind}/compare", data={**form(), "image_rule": json.dumps(rule)})
        assert stale.status_code == 422 and "重新生成" in stale.get_json()["error"]


def test_bar_evidence_panes_serve_native_crop_and_actual_reader_png():
    received = []

    def analyze(image, *args, **kwargs):
        received.append(image)
        return fake_result()

    web = client()
    with mock.patch.object(chart_upload, "analyze_structured", side_effect=analyze):
        response = web.post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(png_bytes()), "plot.png"),
            "candidate": json.dumps({"id": "B", "label": "B", "chart_types": ["bar"], "box": [.25, .25, .5, .5]}),
        })
    assert response.status_code == 200
    result = response.get_json()
    original = result["provenance"]["crop_artifact"]
    for path, digest in ((original["crop_path"], original["crop_sha256"]),
                         (result["enhancement"]["output_path"], hashlib.sha256(received[0]).hexdigest())):
        url = "/api/chart-upload/bar-image/" + path.removeprefix("chart_region_crops/")
        with web.get(url) as png:
            assert png.status_code == 200 and png.mimetype == "image/png"
            assert hashlib.sha256(png.data).hexdigest() == digest
            assert png.cache_control.private
        directory, filename = url.rsplit("/", 1)
        assert web.get(f"{directory}/missing.png").status_code == 404
        assert web.get(f"/api/chart-upload/bar-image/other/other/other/{filename}").status_code == 404


@pytest.mark.parametrize("boxes", [[], None])
def test_bar_panel_crops_share_source_word_boxes(monkeypatch, boxes):
    from backend import app as routes, vlm_subplot_detector

    reads = []
    def read_boxes(image):
        reads.append(image.size)
        return boxes
    panels = [dict(id=label, label=label, normalized_box=box, shared_axes_group=None,
                   chart_types=["bar"], confidence=.9, review_flags=[])
              for label, box in [("A", [0, 0, .45, 1]), ("B", [.55, 0, 1, 1])]]
    monkeypatch.setattr(routes, "_source_image_ocr_boxes", read_boxes)
    monkeypatch.setattr(vlm_subplot_detector, "detect_subplots",
                        lambda *a, **kw: {"is_composite": True, "panels": panels})
    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", False)
    response = client().post("/api/chart-upload/regions", data={"file": (io.BytesIO(png_bytes()), "bars.png")})
    assert response.status_code == 200
    assert reads == [(120, 80)]
    for panel in response.get_json()["candidates"]:
        assert ("crop_boundary_ocr_unavailable_review" in panel["crop_review_flags"]) == (boxes is None)


def _bytes(image, fmt):
    output = io.BytesIO()
    image.save(output, format=fmt)
    return output.getvalue()


def fake_result():
    return {"status": "ready", "chart_rows": [{"category": "A", "chart_value": 10}],
            "standard_rows": [{"category": "A", "value": 10, "source_sheet": "Data", "source_cell": "B2"}],
            "standard_csv": "category,value\nA,10\n", "chart_csv": "chart_value\n10\n",
            "comparison": [{"category": "A", "chart_value": 10, "value": 10,
                            "source_sheet": "Data", "source_cell": "B2"}],
            "metric": {"state": "complete"}}


def test_add_workbook_to_image_only_without_rereading_or_guessing(monkeypatch):
    from backend import providers

    chart = {"chart_title": "Length", "image_unit": "mm", "value_axis_title": "Length (mm)",
             "chart_legend_series": [], "chart_types": ["bar"], "observation": {"panel_label": "F"}}
    points = [{"category": "Larva", "series": "单系列", "unit": "mm", "chart_type": "bar",
               "status": "recognized", "value_source": "printed", "chart_value": 12.5}]
    read = mock.Mock(return_value=(chart, points))
    monkeypatch.setattr(chart_upload, "_read_structured_image", read)
    monkeypatch.setattr(providers, "get_config", lambda *_: {"id": "example", "model": "example"})
    book = Workbook()
    sheet = book.active
    sheet.title = "Body"
    sheet.append(["Stage", "Length (mm)"])
    sheet.append(["Larva", 12.4])
    buffer = io.BytesIO()
    book.save(buffer)
    rule = {"sheet": "Body", "header_row": 1, "data_start_row": 2, "data_end_row": 2,
            "category_col": "A", "value_col": "B", "series_col": None, "unit": "mm", "reason": "Stage and length"}

    def propose(data, *args, **kwargs):
        sheets = workbook_candidates.inspect_workbook(data)
        return sheets, [workbook_candidates.validate_candidate(rule, sheets)], None

    monkeypatch.setattr(workbook_candidates, "propose_candidates", propose)
    web = client()

    def upload(panel="F", source=None, token=None):
        form = {"file": (io.BytesIO(png_bytes()), "figure.png"), "source_match": "auto",
                "candidate": json.dumps({"id": panel, "label": panel, "box": [0, 0, 1, 1]})}
        if source is not None:
            form["source"] = (io.BytesIO(source), "length.xlsx")
        if token is not None:
            form["chart_snapshot"] = token
        return web.post("/api/chart-upload/regions/analyze", data=form)

    initial = upload().get_json()
    assert initial["status"] == "image_only" and initial["standard_csv"] is None
    token = initial["chart_snapshot"]
    result = upload(source=buffer.getvalue(), token=token).get_json()
    assert result.get("comparison"), result.get("review_reason", result.get("error"))
    row, = result["comparison"]
    assert (row["chart_value"], row["value"], row["source_sheet"], row["source_cell"]) == (12.5, 12.4, "Body", "B2")
    assert result["standard_file"] == {"name": "length.xlsx", "sha256": hashlib.sha256(buffer.getvalue()).hexdigest()}
    assert result["chart_csv"] == initial["chart_csv"] and result["standard_csv"]
    assert upload("E", buffer.getvalue(), token).status_code == 422
    assert upload(source=buffer.getvalue(), token="invalid").status_code == 422
    assert "源表文件为空" in upload(source=b"").get_json()["error"]
    assert read.call_count == 1

    sheet["B2"] = None
    empty_cell = io.BytesIO()
    book.save(empty_cell)
    incomplete = upload(source=empty_cell.getvalue(), token=token).get_json()
    assert incomplete["source_match_incomplete"] and incomplete["comparison"][0]["source_cell"] == "B2"
    assert incomplete["comparison"][0]["value"] is None
    recovered = upload(source=buffer.getvalue(), token=incomplete["chart_snapshot"]).get_json()
    assert recovered["comparison"][0]["value"] == 12.4 and read.call_count == 1

    def unavailable(*args, **kwargs):
        raise workbook_candidates.WorkbookCandidateError("AI 工作簿判断失败")

    monkeypatch.setattr(workbook_candidates, "propose_candidates", unavailable)
    postponed = upload(source=buffer.getvalue(), token=token).get_json()
    assert postponed["status"] == "source_unresolved" and postponed["chart_snapshot"]
    assert "已收到工作簿" in postponed["metric"]["display"]
    assert postponed["chart_csv"] == initial["chart_csv"] and read.call_count == 1


def test_failed_automatic_source_selection_keeps_completed_image_csv(monkeypatch):
    from backend import providers
    image = png_bytes()
    chart = {"chart_title": "Growth", "image_unit": "mm", "value_axis_title": "Growth (mm)",
             "chart_legend_series": [], "chart_types": ["bar"]}
    rows = [{"category": "Aster", "series": "单系列", "chart_value": 12}]
    monkeypatch.setattr(chart_upload, "_read_structured_image", lambda *args: (chart, rows))
    monkeypatch.setattr(providers, "get_config", lambda *_: {"id": "test"})
    def no_match(*args, **kwargs):
        raise workbook_candidates.WorkbookCandidateError("多个可能的数值列")
    monkeypatch.setattr(workbook_candidates, "propose_candidates", no_match)
    wb = Workbook()
    wb.active.append(["Name", "Growth"])
    wb.active.append(["Aster", 12])
    source = io.BytesIO()
    wb.save(source)
    source.seek(0)
    res = client().post("/api/chart-upload/regions/analyze", data={
        "file": (io.BytesIO(image), "chart.png"), "source": (source, "study.xlsx"),
        "candidate": json.dumps({"id": "chart", "box": [0, 0, 1, 1]})})
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "awaiting_selection" and data["chart_snapshot"]
    assert data["chart_rows"][0]["chart_value"] == 12 and "Aster" in data["chart_csv"]
    assert data["candidate_ranges"] == [{"sheet": "Sheet", "range": "B2:B2"}]
    assert data["metric"]["name"] == "待复核"


def test_single_series_regions_to_dual_csv_with_late_inline_headers(monkeypatch):
    import csv
    from backend import ai, providers, vlm_subplot_detector
    im = Image.new("RGB", (200, 160), "white")
    draw = ImageDraw.Draw(im)
    draw.line([(30, 20), (30, 120), (180, 120)], fill="black")
    for y in (20, 70, 120):
        draw.line([(24, y), (30, y)], fill="black")
    draw.rectangle((60, 90, 80, 119), fill="steelblue")
    draw.rectangle((120, 50, 140, 119), fill="steelblue")
    image = _bytes(im, "PNG")
    wb = Workbook()
    wb.active.title = "Inventory"
    wb.active.append(["Name", "Price"])
    wb.active.append(["Spare part", 1739])
    source = wb.create_sheet("Growth")
    source["C17"] = "Growth (mm)"
    for row, (name, value) in enumerate([("Aster", 12), ("Birch", 28)], 18):
        source.cell(row, 2, name)
        source.cell(row, 3, value)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    panel = dict(id="P1", label="unknown", normalized_box=[0, 0, 1, 1],
                 shared_axes_group=None, chart_types=["bar"], confidence=.99, review_flags=[])
    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", False)
    monkeypatch.setattr(vlm_subplot_detector, "detect_subplots",
                        lambda *a, **kw: {"is_composite": False, "panels": [panel]})
    monkeypatch.setattr(providers, "get_config", lambda *_: {"id": "mock", "model": "test"})
    monkeypatch.setattr(providers, "get_api_key", lambda *_: "mock")
    observation = {"chart_type": "bar", "title": "Growth", "y_label": "Growth (mm)", "y_unit": "mm",
                   "y_axis": {"scale": "linear", "ticks": [
                       {"value": value, "y_ratio": y/160} for value, y in [(0, 120), (20, 70), (40, 20)]]},
                   "points": [{"category": name, "series": "", "value_source": "axis_position",
                               "position_x_ratio": x/199, "position_y_ratio": y/160,
                               "confidence": "high", "review_status": "ok"}
                              for name, x, y in [("Aster", 70, 90), ("Birch", 130, 50)]]}
    monkeypatch.setattr(ai, "chat", lambda *a, **kw: {"ok": True, "content": json.dumps(observation)})
    def choose(provider, key, messages, max_tokens):
        preview = messages[1]["content"]
        assert "Aster" in preview and "1739" not in preview and "<numeric>" in preview
        return {"ok": True, "content": json.dumps({"candidates": [
            dict(sheet="Growth", header_row=17, data_start_row=18, data_end_row=19,
                 category_col="B", value_col="C", unit="mm", reason="inline")], "review_reason": None})}
    monkeypatch.setattr(ai, "structure_chat", choose)
    http = client()
    regions = http.post("/api/chart-upload/regions", data={"file": (io.BytesIO(image), "growth.png")})
    assert regions.status_code == 200
    response = http.post("/api/chart-upload/regions/analyze", data={
        "file": (io.BytesIO(image), "growth.png"), "source": (buf, "study.xlsx"),
        "candidate": json.dumps(regions.get_json()["candidates"][0])})
    assert response.status_code == 200
    result = response.get_json()
    assert result["status"] == "ready"
    chart = list(csv.DictReader(io.StringIO(result["chart_csv"])))
    excel = list(csv.DictReader(io.StringIO(result["excel_csv"])))
    assert [row["confidence_level"] for row in chart] == ["high", "high"]
    assert all(row["confidence"] == "" for row in chart)
    assert [float(row["chart_value"]) for row in chart] == pytest.approx([12, 28], abs=.4)
    assert [(row["source_cell"], float(row["value"])) for row in excel] == [("C18", 12), ("C19", 28)]
    assert [r["comparison_status"] for r in result["comparison"]] == ["matched", "matched"]


def test_large_pdf_general_read_reuses_preview_coordinates_and_original_pdf(monkeypatch):
    import pymupdf
    from backend import general_chart_reader, vlm_subplot_detector

    with pymupdf.open() as document:
        page = document.new_page(width=1400, height=500)
        page.draw_rect((500, 160, 555, 260), fill=(0, 0, 1))
        pdf = document.tobytes()
    panel = {"id": "C", "label": "C", "normalized_box": [0.2, 0.2, 0.6, 0.7],
             "chart_types": ["bar"], "confidence": 0.9, "shared_axes_group": None, "review_flags": []}
    monkeypatch.setattr(vlm_subplot_detector, "detect_subplots",
                        lambda *a, **k: {"is_composite": True, "panels": [panel]})
    monkeypatch.setattr(general_chart_reader, "read_chart_direct", lambda *a, **k: {"points": []})
    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", True)
    api = client()
    regions = api.post("/api/chart-upload/regions", data={"file": (io.BytesIO(pdf), "wide.pdf")})
    assert regions.status_code == 200
    page_data = regions.get_json()["pages"][0]
    candidate = page_data["candidates"][0]
    read = api.post("/api/chart-upload/general/read", data={
        "file": (io.BytesIO(pdf), "wide.pdf"), "candidate": json.dumps(candidate)})
    assert read.status_code == 200, read.get_json()
    raster_width, raster_height = page_data["image_size"]
    assert raster_width == 2048
    x0, y0, x1, y1 = candidate["crop_pixel_box"]
    expected = [x0 / raster_width, y0 / raster_height, x1 / raster_width, y1 / raster_height]
    assert read.get_json()["crop_size"] == [x1 - x0, y1 - y0]
    assert read.get_json()["enhancement"]["pdf_source"]["box"] == pytest.approx(expected)


def test_confirmed_workbook_candidate_reuses_selected_crop_and_chart_id():
    blob = png_bytes()
    captured = {}

    def analyze(crop, xlsx, provider, candidate=None, chart_id=None, use_cwh=False):
        captured.update(image=crop, xlsx=xlsx, provider=provider,
                        candidate=candidate, chart_id=chart_id, use_cwh=use_cwh)
        return fake_result()

    source_candidate = {
        "sheet": "Data", "header_row": 1, "data_start_row": 2,
        "data_end_row": 3, "category_col": "A", "series_col": None,
        "value_col": "B", "unit": "units", "reason": "user-confirmed",
    }
    with mock.patch.object(chart_upload, "analyze_structured", side_effect=analyze):
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(blob), "plot.png"),
            "source": (io.BytesIO(b"workbook"), "source.xlsx"),
            "candidate": json.dumps({"id": "P7", "box": [0.25, 0.25, 0.5, 0.5], "page": None}),
            "source_candidate": json.dumps(source_candidate),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    assert captured["image"] != blob
    assert captured["xlsx"] == b"workbook"
    assert captured["candidate"] == source_candidate
    assert captured["chart_id"] == "p1-P7"
    assert captured["use_cwh"] is True
    assert response.get_json()["provenance"]["candidate_id"] == "P7"


def test_region_analyze_accepts_csv_source_and_preserves_filename():
    captured = {}

    def analyze(crop, source_blob, provider, **kwargs):
        captured.update(source=source_blob, provider=provider, **kwargs)
        return fake_result()

    source_blob = b"Category,Value\r\nA,12.5\r\n"
    with mock.patch.object(chart_upload, "analyze_structured", side_effect=analyze):
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(png_bytes()), "plot.png"),
            "source": (io.BytesIO(source_blob), "study.csv"),
            "candidate": json.dumps({"id": "P7", "box": [0.25, 0.25, 0.5, 0.5], "page": None}),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    assert captured["source"] == source_blob
    assert captured["source_name"] == "study.csv"
    assert captured["chart_id"] == "p1-P7"


def test_png_crop_uses_scaled_original_pixels_and_analyzer_gets_crop_bytes():
    blob = png_bytes()
    captured = {}

    def analyze(crop, xlsx, provider, **kwargs):
        captured.update(image=crop, xlsx=xlsx, provider=provider, chart_id=kwargs.get("chart_id"))
        return fake_result()

    # Explicitly check the actual forwarded bytes, not the original page bytes.
    with mock.patch.object(chart_upload, "analyze_structured", side_effect=analyze):
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(blob), "plot.png"),
            "candidate": json.dumps({"id": "P7", "box": [0.25, 0.25, 0.5, 0.5], "page": None}),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    assert captured["image"] != blob
    with Image.open(io.BytesIO(captured["image"])) as crop:
        assert crop.format == "PNG"
        assert crop.size == (92, 72)  # 2x enhancement of the 46x36 raw crop
        red = crop.getpixel((16, 16))
        assert red[0] > red[1] and red[0] > red[2]
    result = response.get_json()
    assert result["provenance"]["source_filename"] == "plot.png"
    assert result["provenance"]["candidate_id"] == "P7"
    assert captured["chart_id"] == "p1-P7"
    assert result["provenance"]["original_pixel_box"] == [30, 20, 60, 40]
    assert result["provenance"]["crop_pixel_box"] == [22, 12, 68, 48]
    assert result["chart_crop"]["width"] == 46
    assert result["chart_crop"]["height"] == 36
    assert result["crop_preview_data_url"].startswith("data:image/jpeg;base64,")
    artifact = result["chart_crop"]["crop_artifact"]
    raw_crop_path = config.DATA_DIR / artifact["crop_path"]
    raw_crop_bytes = raw_crop_path.read_bytes()
    with Image.open(io.BytesIO(blob)) as original_image:
        expected_raw_crop = original_image.crop((22, 12, 68, 48))
        expected_raw_buffer = io.BytesIO()
        expected_raw_crop.save(expected_raw_buffer, format="PNG")
    assert raw_crop_bytes == expected_raw_buffer.getvalue()
    assert hashlib.sha256(raw_crop_bytes).hexdigest() == artifact["crop_sha256"]
    assert raw_crop_path.is_file()
    assert (config.DATA_DIR / artifact["preview_path"]).is_file()
    assert Path(artifact["crop_absolute_path"]).is_absolute()
    assert Path(artifact["crop_absolute_path"]).is_file()
    assert Path(artifact["crop_absolute_path"]) == (config.DATA_DIR / artifact["crop_path"]).resolve()
    assert result["chart_crop"]["review_required"] is False
    assert result["enhancement"]["status"] == "enhanced"
    assert result["enhancement"]["method"] == "cwh-bar-paper-v2"
    assert {step["name"] for step in result["enhancement"]["steps"]} == {
        "bicubic_upscale", "bilateral_denoise", "lab_l_clahe", "unsharp_mask",
    }
    assert result["enhancement"]["reader_input"] == "enhanced"
    assert result["chart_crop"]["reader_input_size"] == [92, 72]
    assert result["crop_preview_data_url"].startswith("data:image/jpeg;base64,")
    assert result["enhanced_preview_data_url"].startswith("data:image/jpeg;base64,")
    assert result["enhancement"]["source_crop_path"] == artifact["crop_path"]
    assert result["enhancement"]["source_crop_sha256"] == hashlib.sha256(raw_crop_bytes).hexdigest()
    assert result["enhancement"]["source_size"] == [46, 36]
    assert result["enhancement"]["reader_input_path"] == result["enhancement"]["output_path"]
    enhanced_path = config.DATA_DIR / result["enhancement"]["output_path"]
    assert enhanced_path.is_file() and enhanced_path != raw_crop_path
    assert enhanced_path.read_bytes() == captured["image"]
    assert hashlib.sha256(captured["image"]).hexdigest() == result["enhancement"]["output_sha256"]
    assert hashlib.sha256(blob).hexdigest() == result["provenance"]["source_sha256"]


@pytest.mark.parametrize("mode", ["disabled", "raises", "save_raises"])
def test_analyze_uses_original_crop_when_enhancement_disabled_or_fails(mode, monkeypatch):
    blob = png_bytes()
    source_hash = hashlib.sha256(blob).hexdigest()
    captured = {}

    def analyze(crop, xlsx, provider, **kwargs):
        captured["image"] = crop
        return fake_result()

    if mode == "disabled":
        monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", False)
    elif mode == "raises":
        def raise_enhancement(*args, **kwargs):
            raise RuntimeError("simulated enhancement failure")
        monkeypatch.setattr(cwh_enhancement, "enhance_image", raise_enhancement)
    else:
        monkeypatch.setattr("backend.app._save_optional_crop_artifact",
                            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("simulated save failure")))

    with mock.patch.object(chart_upload, "analyze_structured", side_effect=analyze):
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(blob), "plot.png"),
            "candidate": json.dumps({"id": "fallback", "box": [0.25, 0.25, 0.5, 0.5]}),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    artifact = result["chart_crop"]["crop_artifact"]
    raw_crop = (config.DATA_DIR / artifact["crop_path"]).read_bytes()
    assert captured["image"] == raw_crop
    assert result["enhancement"]["status"] == ("disabled" if mode == "disabled" else "fallback")
    assert result["enhancement"]["reader_input"] == "original"
    assert result["enhancement"]["reader_input_path"] == artifact["crop_path"]
    assert result["enhancement"]["output_path"] is None
    assert result["enhanced_preview_data_url"] is None
    assert result["chart_crop"]["reader_input_size"] == result["provenance"]["crop_size"]
    assert hashlib.sha256(blob).hexdigest() == source_hash
    assert not list((config.DATA_DIR / Path(artifact["crop_path"]).parent).glob("enhanced-cwh-*.png"))


def test_text_touching_crop_edge_is_expanded_with_pixel_evidence():
    image = Image.new("RGB", (300, 200), "white")
    ImageDraw.Draw(image).text((40, 58), "sgCNTRL-1", fill="black")
    ocr = [{"text": "sgCNTRL-1", "x0": 38, "y0": 56, "x1": 108, "y1": 72, "conf": 0.99}]
    with mock.patch("backend.app._source_image_ocr_boxes", return_value=ocr):
        crop, geometry = _boundary_aware_crop(image, [0.2, 0.25, 0.67, 0.75])
    assert geometry["boundary_check"]["before_pixel_box"] == [52, 42, 209, 158]
    assert geometry["boundary_check"]["after_pixel_box"][0] <= 35
    assert geometry["boundary_check"]["status"] == "auto_expanded"
    assert "左" in "".join(geometry["boundary_check"]["reasons"])
    assert crop.size == (geometry["crop_pixel_box"][2] - geometry["crop_pixel_box"][0],
                         geometry["crop_pixel_box"][3] - geometry["crop_pixel_box"][1])
    assert not geometry["review_flags"]


def test_margin_only_neighbor_text_is_excluded_and_retained_for_review():
    image = Image.new("RGB", (300, 200), "white")
    # OCR hit crosses the padded crop edge but ends before the raw candidate.
    ocr = [{"text": "neighbor title", "x0": 80, "y0": 34,
            "x1": 170, "y1": 46, "conf": 0.99}]
    with mock.patch("backend.app._source_image_ocr_boxes", return_value=ocr):
        crop, geometry = _boundary_aware_crop(image, [0.20, 0.25, 0.67, 0.75])
    contact = geometry["boundary_check"]["text_contacts"][0]
    assert contact["pixel_box"] == [80, 34, 170, 46]
    assert contact["candidate_overlap_ratio"] == 0.0
    assert contact["accepted"] is False
    assert "交叠不足" in contact["filter_reason"]
    assert geometry["boundary_check"]["status"] == "review_required"
    assert geometry["crop_pixel_box"] == [52, 49, 209, 158]
    assert crop.getpixel((30, 0)) == (255, 255, 255)
    assert any("待确认" in reason for reason in geometry["boundary_check"]["reasons"])


def test_expansion_that_would_consume_sibling_panel_is_retained_for_review():
    image = Image.new("RGB", (300, 200), "white")
    ocr = [{"text": "left label", "x0": 40, "y0": 55, "x1": 110, "y1": 72, "conf": 0.99}]
    siblings = [{"id": "neighbor", "box": [0.10, 0.20, 0.30, 0.55]}]
    with mock.patch("backend.app._source_image_ocr_boxes", return_value=ocr):
        crop, geometry = _boundary_aware_crop(
            image, [0.20, 0.25, 0.67, 0.75], sibling_boxes=siblings, candidate_id="panel")
    assert geometry["crop_pixel_box"] == geometry["boundary_check"]["before_pixel_box"]
    assert geometry["boundary_check"]["status"] == "review_required"
    assert "crop_boundary_expansion_neighbor_overlap_review" in geometry["review_flags"]
    assert crop.size[0] == 157
    assert any("相邻子图" in reason for reason in geometry["boundary_check"]["reasons"])


def test_graphic_stroke_crossing_crop_edge_is_safely_expanded():
    image = Image.new("RGB", (300, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.line((80, 25, 80, 80), fill="black", width=3)
    with mock.patch("backend.app._source_image_ocr_boxes", return_value=[]):
        _, geometry = _boundary_aware_crop(image, [0.20, 0.25, 0.67, 0.75])
    assert "top" in geometry["boundary_check"]["graphic_contacts"]
    assert geometry["crop_pixel_box"][1] < geometry["boundary_check"]["before_pixel_box"][1]
    assert geometry["boundary_check"]["status"] == "auto_expanded"


def test_538578v4_panel_e_crop_restores_axis_and_category_labels():
    figure = BASE / "数据集" / "figures" / "538578v4_fig1.png"
    assert figure.is_file(), "dataset regression image is missing"
    with Image.open(figure) as decoded:
        image = decoded.convert("RGB")
    original_width, original_height = image.size
    candidate = {
        "id": "panel-e-regression",
        "box": [1088 / original_width, 601 / original_height,
                1504 / original_width, 1065 / original_height],
        "sibling_boxes": [
            {"id": "panel-d", "box": [0.00, 0.55, 0.32, 1.00]},
            {"id": "panel-f", "box": [0.33, 0.55, 0.65, 1.00]},
        ],
    }
    crop_png, provenance = _crop_chart_candidate(figure.read_bytes(), figure.name, candidate)
    assert provenance["initial_crop_pixel_box"] == [1067, 577, 1525, 1089]
    assert provenance["crop_pixel_box"] == [1045, 587, 1525, 1157]
    boundary = provenance["crop_boundary_check"]
    assert boundary["text_contacts"]
    assert boundary["status"] == "review_required"
    assert provenance["review_required"] is True
    neighbor = next(item for item in boundary["text_contacts"]
                    if item["text"] == "EWSR1-FLI1")
    assert neighbor["pixel_box"] == [1240, 556, 1403, 584]
    assert neighbor["candidate_overlap_ratio"] == 0.0
    assert neighbor["accepted"] is False
    assert "交叠不足" in neighbor["filter_reason"]
    assert "top" in boundary["graphic_contacts"]
    assert "top" not in boundary["graphic_expansion_sides"]
    assert any("留白" in reason for reason in boundary["reasons"])
    with Image.open(io.BytesIO(crop_png)) as repaired:
        assert repaired.size == tuple(provenance["crop_size"])
        repaired_words = chart_upload._ocr_boxes(np.asarray(repaired.convert("RGB")))
    repaired_text = [word["text"] for word in repaired_words]
    assert any(text.casefold() == "sgcntrl-1" for text in repaired_text), repaired_words
    assert any(text == "Relative cell number" for text in repaired_text), repaired_words
    assert not any("EWSR1-FLI1" in text for text in repaired_text), repaired_words


def test_pixel_conversion_scales_with_source_dimensions_and_keeps_boxes_inside_image():
    small = _padded_crop_geometry((120, 80), [0.25, 0.25, 0.5, 0.5])
    large = _padded_crop_geometry((300, 200), [0.25, 0.25, 0.5, 0.5])
    assert small["original_pixel_box"] == [30, 20, 60, 40]
    assert small["crop_pixel_box"] == [22, 12, 68, 48]
    assert large["original_pixel_box"] == [75, 50, 150, 100]
    assert large["crop_pixel_box"] == [67, 42, 158, 108]
    edge = _padded_crop_geometry((120, 80), [0.9, 0.8, 1.0, 1.0])
    assert edge["crop_pixel_box"] == [100, 56, 120, 80]
    assert edge["margin_clamped"] is True
    assert "crop_margin_clamped_at_image_edge_review" not in edge["review_flags"]
    assert "candidate_too_small_review" in edge["review_flags"]


@pytest.mark.parametrize("box", [
    [-0.01, 0, 0.5, 0.5],
    [0, 0, 1.01, 1],
])
def test_out_of_bounds_normalized_box_is_rejected_not_silently_clamped(box):
    with pytest.raises(ValueError, match="越界"):
        _padded_crop_geometry((120, 80), box)


def test_tiny_or_overlapping_candidates_are_cropped_with_revalidation_flags():
    blob = png_bytes()
    tiny_png, tiny = _crop_chart_candidate(blob, "plot.png", {
        "id": "tiny", "box": [0.0, 0.0, 0.04, 0.05],
    })
    assert tiny_png
    assert tiny["review_required"] is True
    assert "candidate_too_small_review" in tiny["review_flags"]
    assert tiny["margin_clamped"] is True
    assert "crop_margin_clamped_at_image_edge_review" not in tiny["review_flags"]

    overlap_png, overlap = _crop_chart_candidate(blob, "plot.png", {
        "id": "P1", "box": [0.1, 0.1, 0.7, 0.8],
        "sibling_boxes": [{"id": "P2", "box": [0.4, 0.2, 0.9, 0.9]}],
    })
    assert overlap_png
    assert overlap["review_required"] is True
    assert "overlapping_candidate_boxes_review" in overlap["review_flags"]


def test_full_image_crop_uses_working_copy_and_does_not_mark_expected_outer_edges_for_review():
    blob = png_bytes()
    before = hashlib.sha256(blob).hexdigest()
    crop, provenance = _crop_chart_candidate(blob, "plot.png", {
        "id": "whole", "box": [0, 0, 1, 1],
    })
    assert hashlib.sha256(blob).hexdigest() == before
    assert list(provenance["original_pixel_box"]) == [0, 0, 120, 80]
    assert provenance["crop_pixel_box"] == [0, 0, 120, 80]
    assert provenance["review_required"] is False
    assert not provenance["review_flags"]
    with Image.open(io.BytesIO(crop)) as decoded:
        assert decoded.size == (120, 80)


def test_real_vlm_boundary_uncertainty_overrides_informational_edge_clamp():
    _, provenance = _crop_chart_candidate(png_bytes(), "plot.png", {
        "id": "left-edge", "box": [0.0, 0.1, 0.25, 0.9],
        "review_flags": ["边界疑似截断"],
    })
    assert provenance["margin_clamped"] is True
    assert provenance["review_required"] is True
    assert "边界疑似截断" in provenance["review_flags"]


def make_pdf():
    pymupdf = pytest.importorskip("pymupdf")
    with pymupdf.open() as doc:
        page = doc.new_page(width=240, height=160)
        page.draw_rect(pymupdf.Rect(60, 40, 120, 80), color=None, fill=(0.9, 0.1, 0.1))
        page.draw_rect(pymupdf.Rect(130, 40, 180, 80), color=None, fill=(0.1, 0.1, 0.9))
        return doc.tobytes()


def test_pdf_candidate_clips_selected_page_and_keeps_page_provenance():
    blob = make_pdf()
    captured = {}
    def analyze(crop, xlsx, provider, **kwargs):
        captured["crop"] = crop
        return fake_result()

    with mock.patch.object(chart_upload, "analyze_structured", side_effect=analyze):
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(blob), "figure.pdf"),
            "candidate": json.dumps({"id": "P2", "page": 1, "box": [0.2, 0.2, 0.75, 0.65]}),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result["provenance"]["pdf_page"] == 1
    assert result["provenance"]["candidate_id"] == "P2"
    assert captured["crop"] != blob
    with Image.open(io.BytesIO(captured["crop"])) as crop:
        assert list(crop.size) == result["enhancement"]["reader_input_size"]
        assert crop.width >= 606 and crop.height >= 336
        red = crop.getpixel((round(crop.width * 0.2), round(crop.height * 0.3)))
        blue = crop.getpixel((round(crop.width * 0.8), round(crop.height * 0.3)))
        assert red[0] > red[2] and blue[2] > blue[0]
    assert result["chart_crop"]["width"] == 303
    assert result["chart_crop"]["height"] == 168
    assert result["enhancement"]["source_size"] == [303, 168]
    assert result["enhancement"]["pdf_source"]["dpi"] == 300
    assert result["enhancement"]["steps"][0]["name"] == "pdf_render"


@pytest.mark.parametrize(("candidate", "filename", "payload", "message"), [
    ({"id": "x", "box": [-0.1, 0, 1, 1]}, "x.png", png_bytes(), "越界"),
    ({"id": "x", "box": [0.5, 0.5, 0.5, 0.8]}, "x.png", png_bytes(), "空"),
    ({"id": "x", "box": [0, 0, 1, 1], "page": 2}, "x.pdf", make_pdf(), "页码超出范围"),
    ({"id": "x", "box": [0, 0, 1, 1], "page": 1}, "x.pdf", b"not a pdf", "无效 PDF"),
])
def test_invalid_candidate_geometry_and_pdf_inputs_are_explicit_errors(candidate, filename, payload, message):
    with mock.patch.object(chart_upload, "analyze_structured") as analyze:
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(payload), filename), "candidate": json.dumps(candidate),
        }, content_type="multipart/form-data")
    assert response.status_code == 422
    assert message in response.get_json()["error"]
    analyze.assert_not_called()


def test_selected_crop_vlm_failure_is_reported_without_legacy_pixel_fallback():
    from backend.vlm_chart_reader import VLMChartReaderError

    from backend import cwh_integration
    with mock.patch.object(cwh_integration, "read_crop",
                           side_effect=VLMChartReaderError("provider_unavailable", "safe failure")), \
         mock.patch.object(chart_upload, "read_chart") as legacy_reader:
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(png_bytes()), "valid-panel.png"),
            "candidate": json.dumps({"id": "P1", "box": [0.25, 0.25, 0.5, 0.5]}),
        }, content_type="multipart/form-data")
    assert response.status_code == 503
    assert response.get_json()["code"] == "provider_unavailable"
    assert "safe failure" in response.get_json()["error"]
    legacy_reader.assert_not_called()


def test_crop_result_keeps_normal_excel_comparison_and_adds_provenance_without_cloud():
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["Category", "Value"])
    ws.append(["A", 10])
    stream = io.BytesIO()
    wb.save(stream)
    xlsx = stream.getvalue()
    candidate = {"sheet": "Data", "header_row": 1, "data_start_row": 2,
                 "data_end_row": 2, "category_col": "A", "series_col": None,
                 "value_col": "B", "unit": "cells", "reason": "测试候选"}
    reading = {
        "chart_id": "p1-P1", "chart_title": "Example chart",
        "chart_type": "bar", "category": "A",
        "series": "单系列", "value": 10, "value_source": "printed",
        "unit": "cells", "position": {"x": 0.5, "y": 0.5},
        "axis": {"value_axis": "y", "scale": "linear", "ticks": [
            {"value": 0, "coordinate": 0.9}, {"value": 10, "coordinate": 0.5}
        ]}, "status": "recognized", "confidence": 0.95, "review_reason": None,
    }
    from backend import cwh_integration
    cwh_row = chart_upload._chart_rows_from_vlm([reading])[0]
    with mock.patch.object(cwh_integration, "read_crop", return_value=([cwh_row], [reading], {})), \
         mock.patch.object(workbook_candidates, "propose_candidates",
                           return_value=(workbook_candidates.inspect_workbook(xlsx), [candidate], None)):
        response = client().post("/api/chart-upload/regions/analyze", data={
            "file": (io.BytesIO(png_bytes()), "plot.png"),
            "source": (io.BytesIO(xlsx), "source.xlsx"),
            "candidate": json.dumps({"id": "P1", "box": [0.25, 0.25, 0.5, 0.5]}),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result["status"] == "ready"
    assert result["standard_csv"] and "Data" in result["standard_csv"]
    assert result["comparison"][0]["comparison_status"] == "matched"
    assert result["comparison"][0]["source_cell"] == "B2"
    assert result["chart_rows"][0]["provenance"]["candidate_id"] == "P1"
    assert result["comparison"][0]["provenance"]["original_box"] == [0.25, 0.25, 0.5, 0.5]
