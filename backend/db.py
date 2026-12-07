"""SQLite persistence layer.

Every audit, finding, event and provider record lives here.  Uploaded files and
derived artefacts live under CHARTAUDIT_DATA_DIR/audits/<id>/ so the database
only needs to keep relative names.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from typing import Any, Iterable, Iterator

from . import config
from .util import to_jsonable, utc_now

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audits (
    id            TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    status        TEXT NOT NULL,
    error         TEXT,
    pdf_name      TEXT,
    source_name   TEXT,
    mode          TEXT,
    provider_id   TEXT,
    options_json  TEXT
);

CREATE TABLE IF NOT EXISTS findings (
    audit_id   TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    id         TEXT NOT NULL,
    data_json  TEXT NOT NULL,
    PRIMARY KEY (audit_id, id)
);

CREATE TABLE IF NOT EXISTS events (
    id         TEXT PRIMARY KEY,
    audit_id   TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    actor      TEXT NOT NULL,
    state      TEXT NOT NULL,
    title      TEXT NOT NULL,
    detail     TEXT,
    finding_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS providers (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    base_url   TEXT NOT NULL,
    model      TEXT NOT NULL,
    key_enc    BLOB NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resolutions (
    audit_id   TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    action     TEXT NOT NULL,
    choice     TEXT,
    detail     TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (audit_id, finding_id)
);

CREATE INDEX IF NOT EXISTS idx_events_audit ON events (audit_id, seq);
CREATE INDEX IF NOT EXISTS idx_findings_audit ON findings (audit_id, seq);
"""

_write_lock = threading.Lock()


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to the current schema without losing rows."""
    # Legacy event ids were per-audit ("e0001"), which collides across audits.
    try:
        conn.execute(
            "UPDATE events SET id = 'evt-' || lower(hex(randomblob(8)))"
            " WHERE id NOT LIKE 'evt-%'"
        )
    except sqlite3.Error:
        pass


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    config.ensure_dirs()
    with _write_lock, connect() as conn:
        conn.executescript(_SCHEMA)
        _migrate(conn)


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    with _write_lock, connect() as conn:
        yield conn


@contextmanager
def local_store(path, schema, lock, *, write=False):
    """Open the cache or history database for one request."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        with lock:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(schema)
        with lock if write else nullcontext(), conn:
            yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# audits
# --------------------------------------------------------------------------- #

def create_audit(audit_id: str, pdf_name: str, source_name: str | None,
                 mode: str, provider_id: str | None, options: dict | None = None) -> None:
    now = utc_now()
    with write_tx() as conn:
        conn.execute(
            "INSERT INTO audits (id, created_at, updated_at, status, error, pdf_name,"
            " source_name, mode, provider_id, options_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (audit_id, now, now, "queued", None, pdf_name, source_name, mode,
             provider_id, json.dumps(to_jsonable(options or {}), ensure_ascii=False)),
        )


def update_audit(audit_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"status", "error", "pdf_name", "source_name", "mode", "provider_id"}
    sets, values = [], []
    for key, value in fields.items():
        if key not in allowed:
            raise KeyError(f"cannot update audit field {key!r}")
        sets.append(f"{key} = ?")
        values.append(value)
    sets.append("updated_at = ?")
    values.append(utc_now())
    values.append(audit_id)
    with write_tx() as conn:
        conn.execute(f"UPDATE audits SET {', '.join(sets)} WHERE id = ?", values)


def get_audit(audit_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM audits WHERE id = ?", (audit_id,)).fetchone()
    if row is None:
        return None
    data = dict(row)
    try:
        data["options"] = json.loads(data.pop("options_json") or "{}")
    except json.JSONDecodeError:
        data["options"] = {}
    return data


def list_audits(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, created_at, updated_at, status, pdf_name, source_name"
            " FROM audits ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def mark_stale_audits() -> list[str]:
    """Any audit left queued/running by a previous process is failed on boot."""
    stale: list[str] = []
    with write_tx() as conn:
        rows = conn.execute(
            "SELECT id FROM audits WHERE status IN ('queued','running')"
        ).fetchall()
        for row in rows:
            stale.append(row["id"])
    for audit_id in stale:
        with write_tx() as conn:
            conn.execute(
                "UPDATE audits SET status='failed', error=?, updated_at=? WHERE id=?",
                ("服务重启，任务中断，请重新上传", utc_now(), audit_id),
            )
    return stale


# --------------------------------------------------------------------------- #
# findings
# --------------------------------------------------------------------------- #

def save_findings(audit_id: str, findings: Iterable[dict]) -> None:
    items = list(findings)
    with write_tx() as conn:
        conn.execute("DELETE FROM findings WHERE audit_id = ?", (audit_id,))
        for i, finding in enumerate(items):
            conn.execute(
                "INSERT INTO findings (audit_id, seq, id, data_json) VALUES (?,?,?,?)",
                (audit_id, i, str(finding["id"]),
                 json.dumps(to_jsonable(finding), ensure_ascii=False)),
            )


def get_findings(audit_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT data_json FROM findings WHERE audit_id = ? ORDER BY seq",
            (audit_id,),
        ).fetchall()
    out = []
    for row in rows:
        try:
            out.append(json.loads(row["data_json"]))
        except json.JSONDecodeError:
            continue
    return out


def get_finding(audit_id: str, finding_id: str) -> dict | None:
    for finding in get_findings(audit_id):
        if finding.get("id") == finding_id:
            return finding
    return None


def update_finding(audit_id: str, finding_id: str, patch: dict) -> dict | None:
    with write_tx() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT seq, data_json FROM findings WHERE audit_id = ? AND id = ?",
            (audit_id, finding_id),
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
        except json.JSONDecodeError:
            return None
        data.update(to_jsonable(patch))
        conn.execute(
            "UPDATE findings SET data_json = ? WHERE audit_id = ? AND id = ?",
            (json.dumps(data, ensure_ascii=False), audit_id, finding_id),
        )
    return data


# --------------------------------------------------------------------------- #
# events
# --------------------------------------------------------------------------- #

def add_event(audit_id: str, actor: str, state: str, title: str,
              detail: str | None = None, finding_id: str | None = None) -> dict:
    now = utc_now()
    # Event ids are globally unique (not per-audit): older databases already hold
    # rows with the previous "e0001" scheme, and several audits must never collide.
    event_id = "evt-" + uuid.uuid4().hex
    with write_tx() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE audit_id = ?", (audit_id,)
        ).fetchone()
        seq = int(row["m"]) + 1
        conn.execute(
            "INSERT INTO events (id, audit_id, seq, actor, state, title, detail,"
            " finding_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (event_id, audit_id, seq, actor, state, title, detail, finding_id, now),
        )
    return {
        "id": event_id, "actor": actor, "state": state, "title": title,
        "detail": detail, "finding_id": finding_id, "created_at": now,
    }


def list_events(audit_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, actor, state, title, detail, finding_id, created_at, seq"
            " FROM events WHERE audit_id = ? ORDER BY seq", (audit_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# resolutions
# --------------------------------------------------------------------------- #

def set_resolution(audit_id: str, finding_id: str, action: str,
                   choice: str | None, detail: str | None = None) -> None:
    with write_tx() as conn:
        conn.execute(
            "INSERT INTO resolutions (audit_id, finding_id, action, choice, detail,"
            " created_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(audit_id, finding_id) DO UPDATE SET action=excluded.action,"
            " choice=excluded.choice, detail=excluded.detail, created_at=excluded.created_at",
            (audit_id, finding_id, action, choice, detail, utc_now()),
        )


def get_resolution(audit_id: str, finding_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM resolutions WHERE audit_id = ? AND finding_id = ?",
            (audit_id, finding_id),
        ).fetchone()
    return dict(row) if row else None


def get_resolutions(audit_id: str) -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM resolutions WHERE audit_id = ?", (audit_id,)
        ).fetchall()
    return {r["finding_id"]: dict(r) for r in rows}


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #

def list_providers() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, base_url, model, created_at,"
            " (key_enc IS NOT NULL) AS has_key FROM providers ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def get_provider(provider_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM providers WHERE id = ?", (provider_id,)).fetchone()
    return dict(row) if row else None


def insert_provider(provider_id: str, name: str, base_url: str, model: str,
                    key_enc: bytes) -> None:
    with write_tx() as conn:
        conn.execute(
            "INSERT INTO providers (id, name, base_url, model, key_enc, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (provider_id, name, base_url, model, key_enc, utc_now()),
        )


def delete_provider(provider_id: str) -> bool:
    with write_tx() as conn:
        cur = conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
        return cur.rowcount > 0
