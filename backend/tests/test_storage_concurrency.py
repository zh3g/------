from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading

import pytest

from backend import chart_result_cache, config, db, persistence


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
