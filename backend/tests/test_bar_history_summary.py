"""The chart history drawer must not download all saved images on every update."""
from flask import Flask

from backend import config, persistence


def test_thirty_saved_figures_have_a_small_index_and_full_individual_records(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    app = Flask(__name__)
    app.register_blueprint(persistence.blueprint)
    client = app.test_client()
    url = "/api/persistence/history"
    preview = "data:image/png;base64," + "A" * (512 * 1024)
    for i in range(30):
        record = {"id": f"image-{i}", "type": "image", "stage": "complete",
                  "title": f"Figure {i}", "updatedAt": i,
                  "result": {"crop_preview_data_url": preview, "source_cell": f"A{i + 1}"}}
        response = client.put(f"{url}/{record['id']}?ack=1", json={"record": record})
        assert response.status_code == 200
        assert response.get_json() == {"record": {"id": record["id"]}}

    response = client.get(url + "?summary=1")
    items = response.get_json()["items"]
    assert [r["id"] for r in items] == [f"image-{i}" for i in reversed(range(30))]
    assert len(response.data) < 8192
    assert all("result" not in item for item in items)
    assert items[0]["title"] == "Figure 29" and items[0]["updatedAt"] == 29
    restored = client.get(url + "/image-29").get_json()["record"]
    assert restored["result"] == {"crop_preview_data_url": preview, "source_cell": "A30"}
    legacy = client.get(url)
    assert len(legacy.data) > 15 * 1024 * 1024
    assert legacy.get_json()["items"][0] == restored
    print(f"30 saved figures: full list {len(legacy.data)} bytes, index {len(response.data)} bytes")
