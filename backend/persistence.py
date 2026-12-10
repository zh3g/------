"""Local workflow history and non-secret settings, independent of upload assets.

Files are immutable private copies. Deletion intentionally leaves them on disk:
shared or externally referenced assets are never unlinked by this module.
"""
from __future__ import annotations

import json
import re
import threading
import uuid
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file, url_for
from . import config
from .db import local_store

blueprint = Blueprint("persistence", __name__)
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# Values are scalars only; never store credentials or arbitrary provider objects.
SETTING_KEYS = frozenset({"theme", "language", "providerId", "model", "tolerance", "autoSave", "provider_id", "audit_mode"})


_write_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS history (id TEXT PRIMARY KEY, record TEXT NOT NULL, image TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK (id=1), value TEXT NOT NULL);
"""


def _connect(write=False):
    return local_store(Path(config.DATA_DIR) / "persistence.sqlite3", _SCHEMA, _write_lock, write=write)


def _payload(row):
    record = json.loads(row[1])
    record["id"] = row[0]
    for kind, path in (("image", row[2]), ("source", row[3])):
        record[kind + "_url"] = url_for("persistence.history_file", record_id=row[0], kind=kind) if path else None
    return record


def _valid_id(record_id):
    return bool(_ID.fullmatch(record_id))


@blueprint.get("/api/persistence/history")
def history_list():
    with _connect() as db:
        if request.args.get("summary") == "1":
            # Keep the preview images and analysis from every other case out of
            # memory while the history drawer is open. The detail route restores them.
            fields = ("type", "title", "stage", "updatedAt", "auditId", "imageName", "imageType")
            columns = ", ".join(f"json_extract(record, '$.{field}')" for field in fields)
            entries = db.execute(f"SELECT id, {columns}, image FROM history ORDER BY rowid DESC")
            items = []
            for row in entries:
                item = dict(zip(("id", *fields), row[:-1]))
                item["image_url"] = url_for("persistence.history_file", record_id=row[0], kind="image") if row[-1] else None
                items.append(item)
            return jsonify(items=items)
        rows = db.execute("SELECT id, record, image, source FROM history ORDER BY rowid DESC").fetchall()
    return jsonify(items=[_payload(row) for row in rows])


@blueprint.route("/api/persistence/history/<record_id>", methods=["GET", "PUT", "DELETE"])
def history_record(record_id):
    # A resumable image workflow snapshot can contain the uploaded image and
    # workbook plus crop previews and recognition output. Give this endpoint a
    # dedicated cap, independent of the smaller request limits for analysis.
    request.max_content_length = config.MAX_HISTORY_BYTES
    request.max_form_memory_size = config.MAX_HISTORY_BYTES
    if not _valid_id(record_id):
        return jsonify(error="无效历史记录标识"), 400
    with _connect(write=request.method != "GET") as db:
        if request.method == "GET":
            row = db.execute("SELECT id, record, image, source FROM history WHERE id=?", (record_id,)).fetchone()
            return (jsonify(record=_payload(row)) if row else (jsonify(error="记录不存在"), 404))
        if request.method == "DELETE":
            cursor = db.execute("DELETE FROM history WHERE id=?", (record_id,))
            return (jsonify(deleted=True) if cursor.rowcount else (jsonify(error="记录不存在"), 404))
        if request.mimetype == "multipart/form-data":
            try:
                record = json.loads(request.form.get("record", ""))
            except (ValueError, TypeError):
                return jsonify(error="record 必须是 JSON 对象"), 400
        else:
            body = request.get_json(silent=True)
            record = body.get("record") if isinstance(body, dict) and "record" in body else body
        if not isinstance(record, dict) or ("id" in record and record["id"] != record_id):
            return jsonify(error="记录格式或标识无效"), 400
        # URL fields are derived, never trusted as filesystem references.
        record = {k: v for k, v in record.items() if k not in ("image_url", "source_url", "imageBlob", "sourceBlob")}
        record["id"] = record_id
        try:
            serialized = json.dumps(record, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            return jsonify(error="记录无法序列化"), 400
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT id, record, image, source FROM history WHERE id=?", (record_id,)).fetchone()
        if old and request.args.get("create_only") == "1":
            db.rollback()
            return jsonify(error="记录已存在", record=_payload(old)), 409
        paths = [old[2], old[3]] if old else [None, None]
        if request.form.get('clearSource') == '1':
            paths[1] = None
        file_root = Path(config.DATA_DIR) / "persistence_files"
        for i, field in enumerate(("imageBlob", "sourceBlob")):
            upload = request.files.get(field)
            if upload is not None:
                file_root.mkdir(parents=True, exist_ok=True)
                name = uuid.uuid4().hex
                # Exclusive create: no existing file can be overwritten.
                with (file_root / name).open("xb") as target:
                    while True:
                        chunk = upload.stream.read(1024 * 1024)
                        if not chunk:
                            break
                        target.write(chunk)
                paths[i] = name
        db.execute("INSERT INTO history(id, record, image, source) VALUES(?,?,?,?) "
                   "ON CONFLICT(id) DO UPDATE SET record=excluded.record,image=excluded.image,source=excluded.source",
                   (record_id, serialized, *paths))
        db.commit()
        if request.args.get("ack") == "1":
            return jsonify(record={"id": record_id})
        return jsonify(record=_payload((record_id, serialized, *paths)))


@blueprint.get("/api/persistence/history/<record_id>/files/<kind>")
def history_file(record_id, kind):
    if not _valid_id(record_id) or kind not in ("image", "source"):
        return jsonify(error="文件不存在"), 404
    with _connect() as db:
        row = db.execute("SELECT image, source, record FROM history WHERE id=?", (record_id,)).fetchone()
    name = row[0 if kind == "image" else 1] if row else None
    if not name or not re.fullmatch(r"[0-9a-f]{32}", name):
        return jsonify(error="文件不存在"), 404
    path = Path(config.DATA_DIR) / "persistence_files" / name
    if not path.is_file():
        return jsonify(error="文件不存在"), 404
    content_type = "application/octet-stream"
    if kind == "image":
        declared_type = json.loads(row[2]).get("imageType", "")
        if declared_type in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
            content_type = declared_type
    return send_file(path, mimetype=content_type, as_attachment=False)


@blueprint.route("/api/persistence/settings", methods=["GET", "PUT"])
def settings():
    with _connect(write=request.method == "PUT") as db:
        if request.method == "GET":
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
            return jsonify(settings=json.loads(row[0]) if row else {})
        body = request.get_json(silent=True)
        values = body.get("settings") if isinstance(body, dict) else None
        if not isinstance(values, dict) or not set(values).issubset(SETTING_KEYS) or any(
            not isinstance(value, (str, int, float, bool, type(None))) for value in values.values()
        ):
            return jsonify(error="设置包含不支持的字段或值"), 400
        try:
            encoded = json.dumps(values, ensure_ascii=False, allow_nan=False)
        except ValueError:
            return jsonify(error="设置值无效"), 400
        db.execute("INSERT INTO settings(id,value) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value", (encoded,))
        return jsonify(settings=values)
