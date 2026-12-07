"""SQLite storage for chart reading results, separate from uploaded assets."""
import json
import threading
from flask import Blueprint, jsonify, request
from . import config
from .db import local_store

blueprint = Blueprint('chart_result_cache', __name__)

_write_lock = threading.Lock()
_SCHEMA = 'CREATE TABLE IF NOT EXISTS results (cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)'


def connection(write=False):
    return local_store(config.DATA_DIR / 'chart-result-cache.sqlite3', _SCHEMA, _write_lock, write=write)

@blueprint.route('/api/chart-result-cache/<key>', methods=['GET', 'PUT'])
def cache(key):
    if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        return jsonify(error='无效缓存标识'), 400
    with connection(write=request.method == 'PUT') as db:
        if request.method == 'GET':
            row = db.execute('SELECT payload FROM results WHERE cache_key=?', (key,)).fetchone()
            return jsonify(found=bool(row), result=json.loads(row[0]) if row else None)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get('result'), dict):
            return jsonify(error='无效结果'), 400
        db.execute('INSERT OR REPLACE INTO results(cache_key,payload) VALUES(?,?)', (key, json.dumps(body['result'], ensure_ascii=False)))
        return jsonify(saved=True)
