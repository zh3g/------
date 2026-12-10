"""HTTP integration tests for Step 2 VLM upload detection; never call a model."""
from __future__ import annotations

import hashlib
import io
import sys
from pathlib import Path
from unittest import mock

from flask import Flask
from PIL import Image
import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend import config  # noqa: E402
from backend.app import _register_routes  # noqa: E402


def png_bytes(size=(80, 60)):
    image = Image.new("RGB", size, "white")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def jpeg_bytes(size=(80, 60)):
    image = Image.new("RGB", size, "white")
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def client():
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    return app.test_client()


def test_regions_image_enhances_before_vlm_and_preserves_the_original(tmp_path, monkeypatch):
    original = Image.new("RGB", (80, 60), "white")
    original.paste((135, 135, 135), (20, 20, 40, 40))
    buffer = io.BytesIO()
    original.save(buffer, format="PNG")
    source = buffer.getvalue()
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CHART_CROP_ENHANCEMENT_ENABLED", True)
    detection = {
        "is_composite": True,
        "panels": [
            {"id": "P1", "label": "A", "normalized_box": [0.05, 0.1, 0.45, 0.9],
             "shared_axes_group": "axes-1", "chart_types": ["bar", "line"],
             "confidence": 0.94, "review_flags": ["标签未知"]},
            {"id": "P2", "label": "B", "normalized_box": [0.55, 0.1, 0.95, 0.9],
             "shared_axes_group": None, "chart_types": ["line"],
             "confidence": 0.81, "review_flags": ["边界不清"]},
        ],
    }
    with mock.patch("backend.vlm_subplot_detector.detect_subplots", return_value=detection) as detect:
        response = client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(source), "figure.png"),
            "provider_id": "configured-provider",
        }, content_type="multipart/form-data")

    assert response.status_code == 200, response.get_json()
    detect.assert_called_once()
    with Image.open(io.BytesIO(detect.call_args.args[0])) as enhanced:
        assert enhanced.size == original.size
        assert enhanced.tobytes() != original.tobytes()
    assert detect.call_args.kwargs == {"provider_id": "configured-provider"}
    payload = response.get_json()
    assert payload["kind"] == "image"
    assert payload["detection_method"] == "vlm"
    assert payload["is_composite"] is True
    assert payload["coordinates"] == "normalized_xyxy_0_1"
    assert len(payload["pages"][0]["candidates"]) == 2
    first, second = payload["pages"][0]["candidates"]
    assert (first["id"], first["label"], first["box"]) == ("P1", "A", detection["panels"][0]["normalized_box"])
    assert first["shared_axes_group"] == "axes-1"
    assert first["chart_types"] == ["bar", "line"]
    assert first["confidence"] == 0.94
    assert first["review_flags"] == ["标签未知"]
    assert first["review_required"] is False
    assert second["review_required"] is True
    assert second["review_flags"] == ["边界不清"]
    assert all(c["preview_data_url"].startswith("data:image/jpeg;base64,") for c in (first, second))
    metadata = payload["image_asset"]
    original_path = tmp_path / "chart_image_assets" / metadata["asset_id"] / metadata["safe_filename"]
    assert original_path.read_bytes() == source


def test_region_preview_marks_obvious_candidate_overlap_without_splitting_or_changing_panels(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    detection = {"is_composite": True, "panels": [
        {"id": "P1", "label": "A", "normalized_box": [0.1, 0.1, 0.7, 0.8],
         "shared_axes_group": None, "chart_types": ["bar", "line"], "confidence": 0.9, "review_flags": []},
        {"id": "P2", "label": "B", "normalized_box": [0.4, 0.2, 0.9, 0.9],
         "shared_axes_group": None, "chart_types": ["line"], "confidence": 0.8, "review_flags": []},
    ]}
    with mock.patch("backend.vlm_subplot_detector.detect_subplots", return_value=detection):
        response = client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(png_bytes()), "overlap.png"),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    candidates = response.get_json()["pages"][0]["candidates"]
    assert len(candidates) == 2  # Python flags; it never splits/rebuilds AI panels.
    assert all(item["review_required"] for item in candidates)
    assert all("overlapping_candidate_boxes_review" in item["crop_review_flags"] for item in candidates)


def test_padding_clamped_at_any_image_edge_is_informational_without_vlm_uncertainty(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    boxes = [
        [0.0, 0.1, 0.25, 0.9],   # left
        [0.3, 0.0, 0.7, 0.4],    # top
        [0.75, 0.1, 1.0, 0.9],   # right
        [0.3, 0.6, 0.7, 1.0],   # bottom
    ]
    detection = {"is_composite": True, "panels": [
        {"id": f"P{i}", "label": f"edge-{i}", "normalized_box": box,
         "shared_axes_group": None, "chart_types": ["bar"], "confidence": 0.9,
         "review_flags": []}
        for i, box in enumerate(boxes, 1)
    ]}
    with mock.patch("backend.vlm_subplot_detector.detect_subplots", return_value=detection):
        response = client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(png_bytes()), "edges.png"),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    candidates = response.get_json()["pages"][0]["candidates"]
    assert len(candidates) == 4
    assert all(item["crop_margin_clamped"] for item in candidates)
    assert all(item["review_required"] is False for item in candidates)
    assert all(item["crop_review_flags"] == [] for item in candidates)
    assert all(item["enhancement"]["status"] == "enhanced" for item in candidates)
    assert all(item["enhanced_preview_data_url"].startswith("data:image/jpeg;base64,") for item in candidates)
    for item in candidates:
        original_path = tmp_path / item["crop_artifact"]["crop_path"]
        enhanced_path = tmp_path / item["enhancement"]["output_path"]
        assert original_path.is_file() and enhanced_path.is_file()
        assert Path(item["crop_artifact"]["crop_absolute_path"]).is_absolute()
        assert Path(item["crop_artifact"]["crop_absolute_path"]) == original_path.resolve()
        assert Path(item["crop_artifact"]["crop_absolute_path"]).is_file()
        assert original_path != enhanced_path
        with Image.open(original_path) as original_crop, Image.open(enhanced_path) as enhanced_crop:
            assert enhanced_crop.size == (original_crop.width * 2, original_crop.height * 2)


def test_vlm_boundary_uncertainty_still_requires_confirmation_when_padding_is_clamped(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    detection = {"is_composite": True, "panels": [{
        "id": "P1", "label": "edge", "normalized_box": [0.0, 0.1, 0.25, 0.9],
        "shared_axes_group": None, "chart_types": ["bar"], "confidence": 0.8,
        "review_flags": ["边界疑似截断"],
    }]}
    with mock.patch("backend.vlm_subplot_detector.detect_subplots", return_value=detection):
        response = client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(png_bytes()), "edge-uncertain.png"),
        }, content_type="multipart/form-data")
    assert response.status_code == 200, response.get_json()
    candidate = response.get_json()["pages"][0]["candidates"][0]
    assert candidate["crop_margin_clamped"] is True
    assert candidate["review_required"] is True
    assert candidate["review_flags"] == ["边界疑似截断"]


@pytest.mark.parametrize("filename,source", [
    ("single.png", png_bytes()),
    ("single.jpg", jpeg_bytes()),
])
def test_single_image_returns_single_full_image_crop_preview(tmp_path, monkeypatch, filename, source):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    detection = {"is_composite": False, "panels": [{
        "id": "P1", "label": "unknown", "normalized_box": [0, 0, 1, 1],
        "shared_axes_group": None, "chart_types": ["bar"], "confidence": 0.98,
        "review_flags": ["single_chart_box_normalized_to_full_image"],
    }]}
    with mock.patch("backend.vlm_subplot_detector.detect_subplots", return_value=detection):
        response = client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(source), filename),
        }, content_type="multipart/form-data")

    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    assert payload["is_composite"] is False
    assert len(payload["pages"][0]["candidates"]) == 1
    candidate = payload["pages"][0]["candidates"][0]
    assert candidate["box"] == [0, 0, 1, 1]
    assert candidate["preview_data_url"]
    assert candidate["review_flags"] == ["single_chart_box_normalized_to_full_image"]
    assert candidate["review_required"] is False
    assert candidate["enhancement"]["status"] == "enhanced"
    assert candidate["enhancement"]["output_size"] == [
        dimension * 2 for dimension in candidate["enhancement"]["source_size"]
    ]
    metadata = payload["image_asset"]
    assert metadata["sha256"] == hashlib.sha256(source).hexdigest()
    saved_original = tmp_path / "chart_image_assets" / metadata["asset_id"] / metadata["safe_filename"]
    assert saved_original.read_bytes() == source


def test_vlm_errors_are_returned_without_leaking_provider_details(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with mock.patch("backend.vlm_subplot_detector.detect_subplots",
                    side_effect=__import__("backend.vlm_subplot_detector", fromlist=["x"]).VLMSubplotDetectorError(
                        "missing_api_key", "所选视觉模型尚未配置 API Key")) as detect:
        response = client().post("/api/chart-upload/regions", data={
            "file": (io.BytesIO(png_bytes()), "figure.png"),
        }, content_type="multipart/form-data")

    assert response.status_code == 503
    assert response.get_json() == {
        "code": "missing_api_key", "error": "所选视觉模型尚未配置 API Key"
    }
    detect.assert_called_once()
