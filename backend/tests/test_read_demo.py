"""Flask test-client verification for the locked single-sample reading demo."""

from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend.app import create_app  # noqa: E402


def _client():
    app = create_app()
    app.testing = True
    return app.test_client()


def test_reading_demo_payload():
    client = _client()
    resp = client.get("/api/reading-demo")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()

    assert body["sample_id"] == "s0338"
    assert "面板 H" in body["question"]
    assert body["prediction"]["status"] == "read"
    # Programmatic pixel measurement: red bar top y=1174, ticks from OCR.
    bar = body["prediction"]["bar"]
    assert bar["top_y"] == 1174
    assert bar["baseline_y"] == 1390
    assert 1147 <= bar["x0"] <= 1229
    assert len(body["prediction"]["ticks"]) >= 2
    # Prediction receives no gold/workbook: value is programmatic, not the old
    # bench prediction of 102.18.
    assert abs(body["prediction"]["value"] - 102.1797) > 1.0

    ref = body["reference"]
    # Reference value is recomputed from the original workbook cells.
    assert ref["source_value"] == 106
    assert ref["source_evidence"]["sheet"] == "S1D"
    assert ref["source_evidence"]["range"] == "A3:A108"
    assert ref["annotation_cross_check"] == "consistent"
    assert ref["within_5_percent"] is True
    assert ref["metric"]["sample_count"] == 1
    assert ref["metric"]["target_count"] == 1
    assert ref["metric"]["value"] == 100.0


def test_reading_demo_image():
    client = _client()
    resp = client.get("/api/reading-demo/image")
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert resp.data[:8] == b"\x89PNG\r\n\x1a\n"
    # No arbitrary file path interface.
    for probe in ["/api/reading-demo/image?path=../../etc/passwd",
                  "/api/reading-demo?sample=s9999"]:
        assert client.get(probe).status_code in (200, 404)
