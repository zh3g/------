from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading

import pytest
from flask import Flask

from backend import chart_result_cache, config, db, persistence


def test_result_cache_size_and_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(chart_result_cache, "MAX_PAYLOAD_BYTES", len('{"v":"中"}'.encode("utf-8")))
    monkeypatch.setattr(chart_result_cache, "MAX_ENTRIES", 2)
    app = Flask(__name__)
    app.register_blueprint(chart_result_cache.blueprint)
    client = app.test_client()
    a, b, c = [f"/api/chart-result-cache/{i:064x}" for i in range(3)]

    for key in (a, b, a, c):
        assert client.put(key, json={"result": {"v": "中"}}).get_json() == {"saved": True}
    rejected = client.put(a, json={"result": {"v": "中文"}})
    assert rejected.status_code == 413 and rejected.get_json()["error"]
    for key in (a, c):
        assert client.get(key).get_json() == {"found": True, "result": {"v": "中"}}
    assert client.get(b).get_json() == {"found": False, "result": None}


def test_overlapping_finding_patches_preserve_all_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "AUDITS_DIR", tmp_path / "audits")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "audit.sqlite")
    db.init_db()
    db.create_audit("test", "figure.pdf", None, "manual", None)
    db.save_findings("test", [{"id": "f"}])
    start = threading.Barrier(8)

    def patch(i):
        start.wait(timeout=10)
        db.update_finding("test", "f", {f"note_{i}": i})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(patch, range(8)))
    assert db.get_finding("test", "f") == {"id": "f", **{f"note_{i}": i for i in range(8)}}


@pytest.mark.parametrize("connect", [chart_result_cache.connection, persistence._connect])
def test_auxiliary_databases_close_after_rollback(tmp_path, monkeypatch, connect):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with connect(write=True) as database:
        assert database.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        database.execute("CREATE TABLE probe (value INTEGER)")
    with pytest.raises(RuntimeError):
        with connect(write=True) as database:
            database.execute("INSERT INTO probe VALUES(1)")
            raise RuntimeError("discard")
    with pytest.raises(sqlite3.ProgrammingError):
        database.execute("SELECT 1")
    with connect() as database:
        assert database.execute("SELECT * FROM probe").fetchall() == []
