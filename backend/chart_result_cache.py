"""SQLite storage for chart reading results, separate from uploaded assets."""
import json
import threading
from flask import Blueprint, jsonify, request
from . import config
from .db import local_store

blueprint = Blueprint('chart_result_cache', __name__)
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024
MAX_ENTRIES = 200

_write_lock = threading.Lock()
_SCHEMA = 'CREATE TABLE IF NOT EXISTS results (cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)'


def connection(write=False):
    return local_store(config.DATA_DIR / 'chart-result-cache.sqlite3', _SCHEMA, _write_lock, write=write)

@blueprint.route('/api/chart-result-cache/<key>', methods=['GET', 'PUT', 'DELETE'])
def cache(key):
    if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        return jsonify(error='无效缓存标识'), 400
    if request.method == 'DELETE':
        with connection(write=True) as db:
            db.execute('DELETE FROM results WHERE cache_key=?', (key,))
        return jsonify(deleted=True)
    if request.method == 'GET':
        with connection() as db:
            row = db.execute('SELECT payload FROM results WHERE cache_key=?', (key,)).fetchone()
            return jsonify(found=bool(row), result=json.loads(row[0]) if row else None)
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get('result'), dict):
        return jsonify(error='无效结果'), 400
    if body['result'].get('status') in ('awaiting_selection', 'source_unresolved'):
        return jsonify(error='源表未匹配的结果不能写入缓存'), 400
    payload = json.dumps(body['result'], ensure_ascii=False, separators=(',', ':'))
    if len(payload.encode('utf-8')) > MAX_PAYLOAD_BYTES:
        return jsonify(error='结果超过缓存大小上限'), 413
    with connection(write=True) as db:
        db.execute('INSERT OR REPLACE INTO results(cache_key,payload,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                   (key, payload))
        db.execute('DELETE FROM results WHERE rowid IN (SELECT rowid FROM results '
                   'ORDER BY updated_at DESC, rowid DESC LIMIT -1 OFFSET ?)', (MAX_ENTRIES,))
    return jsonify(saved=True)
