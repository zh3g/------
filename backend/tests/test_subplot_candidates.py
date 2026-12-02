"""Independent tests for conservative PDF/raster subplot candidates."""
from __future__ import annotations

import builtins
import io
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
from flask import Flask
from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import subplot_candidates as sc  # noqa: E402
from backend.app import _register_routes  # noqa: E402


def _chart_canvas(width=520, height=300, axes=()):
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    for x0, y0, x1, y1 in axes:
        # Generic L-shaped axes plus several chart marks, not a source-specific image.
        draw.line((x0, y0, x0, y1), fill="black", width=3)
        draw.line((x0, y1, x1, y1), fill="black", width=3)
        for k in range(1, 5):
            y = y0 + (y1 - y0) * k // 5
            draw.line((x0 - 5, y, x0 + 2, y), fill="black", width=2)
        for k in range(1, 6):
            x = x0 + (x1 - x0) * k // 6
            draw.rectangle((x - 4, y1 - 18 - (k % 3) * 12, x + 4, y1 - 1),
                           fill=(65, 125, 190))
    return image


def test_single_chart_always_returns_whole_normalized_candidate():
    image = _chart_canvas(320, 220, [(60, 30, 270, 160)])
    result = sc.find_image_candidates(image)
    assert result["status"] == "single_or_ambiguous_review_required"
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["id"] == "whole"
    assert candidate["box"] == [0.0, 0.0, 1.0, 1.0]
    assert candidate["review_required"] is True
    assert candidate["page"] is None


def test_synthetic_two_column_composite_proposes_ordered_candidate_boxes():
    image = _chart_canvas(520, 300, [(48, 35, 222, 218), (294, 35, 478, 218)])
    result = sc.find_image_candidates(image, source_name="synthetic.png")
    candidates = result["candidates"]
    assert result["status"] == "candidates_review_required"
    assert [candidate["id"] for candidate in candidates] == ["P1", "P2"]
    assert all(candidate["review_required"] for candidate in candidates)
    assert all(candidate["source"] == "raster_axis_geometry" for candidate in candidates)
    assert candidates[0]["box"][0] < candidates[1]["box"][0]
    assert all(0 <= v <= 1 for c in candidates for v in c["box"])


def test_synthetic_multi_panel_composite_emits_row_major_candidates():
    image = _chart_canvas(600, 420, [(50, 35, 260, 180), (340, 35, 550, 180),
                                     (50, 240, 260, 385), (340, 240, 550, 385)])
    result = sc.find_image_candidates(image)
    boxes = [c["box"] for c in result["candidates"]]
    assert len(boxes) == 4
    assert [c["id"] for c in result["candidates"]] == ["P1", "P2", "P3", "P4"]
    centers = [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b in boxes]
    assert centers == sorted(centers, key=lambda xy: (xy[1], xy[0]))


def test_blank_image_keeps_whole_candidate_and_flags_low_content():
    result = sc.find_image_candidates(Image.new("RGB", (120, 80), "white"))
    assert len(result["candidates"]) == 1
    assert "low_visual_content" in result["candidates"][0]["review_flags"]
    assert result["candidates"][0]["review_required"]


def test_candidate_validator_marks_tiny_out_of_bounds_and_severe_overlap():
    candidates = [
        {"id": "tiny", "box": [-0.1, 0.1, 0.02, 0.2], "review_required": False},
        {"id": "overlap-a", "box": [0.2, 0.2, 0.8, 0.8], "review_required": False},
        {"id": "overlap-b", "box": [0.22, 0.22, 0.78, 0.78], "review_required": False},
    ]
    checked = sc.validate_candidates(candidates, (1000, 800))
    assert "out_of_bounds" in checked[0]["review_flags"]
    assert "candidate_too_small" in checked[0]["review_flags"]
    assert checked[0]["box"][0] == 0.0
    assert all("severe_overlap" in checked[i]["review_flags"] for i in (1, 2))
    assert all(item["review_required"] for item in checked)


def test_pdf_is_rendered_and_candidate_keeps_one_based_source_page(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "pages.pdf"
    with pymupdf.open() as document:
        for _ in range(2):
            page = document.new_page(width=400, height=300)
            page.draw_line((40, 40), (40, 230), color=(0, 0, 0), width=2)
            page.draw_line((40, 230), (330, 230), color=(0, 0, 0), width=2)
        document.save(pdf_path)
    result = sc.find_pdf_candidates(pdf_path, dpi=100)
    assert result["status"] == "ok"
    assert result["page_count"] == 2
    assert [p["page"] for p in result["pages"]] == [1, 2]
    for page in result["pages"]:
        assert page["image_size"][0] > 0 and page["image_size"][1] > 0
        assert page["candidates"][0]["source_page"] == page["page"]
        assert page["candidates"][0]["box"] != []
        assert all(0 <= v <= 1 for v in page["candidates"][0]["box"])


def test_pdf_composite_page_returns_multiple_page_tagged_candidates(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    pdf_path = tmp_path / "composite.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=600, height=360)
        for x0 in (55, 330):
            page.draw_line((x0, 45), (x0, 285), color=(0, 0, 0), width=2)
            page.draw_line((x0, 285), (x0 + 210, 285), color=(0, 0, 0), width=2)
        document.save(pdf_path)
    result = sc.find_pdf_candidates(pdf_path, dpi=150)
    candidates = result["pages"][0]["candidates"]
    assert len(candidates) == 2
    assert all(candidate["page"] == candidate["source_page"] == 1 for candidate in candidates)
    assert candidates[0]["box"][0] < candidates[1]["box"][0]


def test_regions_http_endpoint_returns_pdf_page_and_crop_preview():
    pymupdf = pytest.importorskip("pymupdf")
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    client = app.test_client()

    with pymupdf.open() as document:
        page = document.new_page(width=600, height=360)
        for x0 in (55, 330):
            page.draw_line((x0, 45), (x0, 285), color=(0, 0, 0), width=2)
            page.draw_line((x0, 285), (x0 + 210, 285), color=(0, 0, 0), width=2)
        pdf_bytes = document.tobytes()

    detection = {"is_composite": True, "panels": [
        {"id": "P1", "label": "A", "normalized_box": [0.05, 0.1, 0.45, 0.9],
         "shared_axes_group": "axes-1", "chart_types": ["bar", "line"],
         "confidence": 0.9, "review_flags": []},
        {"id": "P2", "label": "B", "normalized_box": [0.55, 0.1, 0.95, 0.9],
         "shared_axes_group": None, "chart_types": ["line"],
         "confidence": 0.8, "review_flags": ["候选框边界不清"]},
    ]}
    with mock.patch("backend.vlm_subplot_detector.detect_subplots", return_value=detection) as detect:
        response = client.post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(pdf_bytes), "synthetic-composite.pdf"),
            "provider_id": "configured-provider",
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    assert payload["kind"] == "pdf"
    assert payload["detection_method"] == "vlm"
    assert payload["is_composite"] is True
    assert payload["coordinates"] == "normalized_xyxy_0_1"
    assert payload["processed_page_count"] == 1
    detect.assert_called_once()
    assert detect.call_args.kwargs == {"provider_id": "configured-provider"}
    assert detect.call_args.args[0].startswith(b"\x89PNG")
    candidates = payload["pages"][0]["candidates"]
    assert len(candidates) == 2
    assert candidates[0]["shared_axes_group"] == "axes-1"
    assert candidates[0]["chart_types"] == ["bar", "line"]
    assert all(candidate["page"] == 1 for candidate in candidates)
    assert all(candidate["preview_data_url"].startswith("data:image/jpeg;base64,")
               for candidate in candidates)


def test_pdf_regions_send_each_complete_page_to_vlm_and_preserve_page_numbers():
    pymupdf = pytest.importorskip("pymupdf")
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    client = app.test_client()
    with pymupdf.open() as document:
        document.new_page(width=300, height=200)
        document.new_page(width=300, height=200)
        pdf_bytes = document.tobytes()
    full_page_detection = {"is_composite": False, "panels": [{
        "id": "panel-1", "label": "unknown", "normalized_box": [0.0, 0.0, 1.0, 1.0],
        "shared_axes_group": None, "chart_types": ["line"],
        "confidence": 0.8, "review_flags": [],
    }]}
    with mock.patch("backend.vlm_subplot_detector.detect_subplots",
                    side_effect=[full_page_detection, full_page_detection]) as detect:
        response = client.post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(pdf_bytes), "two-pages.pdf"),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    assert payload["page_count"] == payload["processed_page_count"] == 2
    assert payload["is_composite"] is False
    assert [page["page"] for page in payload["pages"]] == [1, 2]
    assert [page["candidates"][0]["page"] for page in payload["pages"]] == [1, 2]
    assert detect.call_count == 2
    assert all(call.args[0].startswith(b"\x89PNG") for call in detect.call_args_list)


def test_pdf_vlm_failure_does_not_fall_back_to_geometry_candidates():
    pymupdf = pytest.importorskip("pymupdf")
    from backend.vlm_subplot_detector import VLMSubplotDetectorError
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    with pymupdf.open() as document:
        document.new_page(width=300, height=200)
        pdf_bytes = document.tobytes()
    with mock.patch("backend.vlm_subplot_detector.detect_subplots",
                    side_effect=VLMSubplotDetectorError("missing_api_key", "所选视觉模型尚未配置 API Key")) as detect:
        response = app.test_client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(pdf_bytes), "one-page.pdf"),
        }, content_type="multipart/form-data")
    assert response.status_code == 503
    assert response.get_json()["code"] == "missing_api_key"
    detect.assert_called_once()


def test_pdf_upload_bytes_respect_page_bound_and_mark_truncation(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    with pymupdf.open() as document:
        document.new_page(width=300, height=200)
        document.new_page(width=300, height=200)
        blob = document.tobytes()
    result = sc.find_pdf_candidates(blob, dpi=72, max_pages=1, source_name="upload.pdf")
    assert result["status"] == "ok"
    assert result["source"] == "upload.pdf"
    assert result["page_count"] == 2
    assert result["processed_page_count"] == 1
    assert result["truncated"] is True
    assert [page["page"] for page in result["pages"]] == [1]


def test_missing_pdf_dependency_is_reported_without_import_crash(monkeypatch, tmp_path):
    real_import = builtins.__import__

    def without_pymupdf(name, *args, **kwargs):
        if name == "pymupdf":
            raise ImportError("simulated missing PyMuPDF")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_pymupdf)
    result = sc.find_pdf_candidates(tmp_path / "missing.pdf")
    assert result["status"] == "dependency_unavailable"
    assert "PyMuPDF" in result["reason"]
    assert result["pages"] == []


def test_optional_opencv_absence_falls_back_to_whole_image(monkeypatch):
    original = sc._raster_axis_regions
    monkeypatch.setattr(sc, "_raster_axis_regions", lambda rgb: ([], "opencv_unavailable"))
    result = sc.find_image_candidates(_chart_canvas(200, 150, [(30, 20, 170, 120)]))
    assert result["candidates"][0]["id"] == "whole"
    assert "opencv_unavailable" in result["candidates"][0]["review_flags"]
    monkeypatch.setattr(sc, "_raster_axis_regions", original)
