"""SQLite storage for chart reading results, separate from uploaded assets."""
import json
import sqlite3
from flask import Blueprint, jsonify, request
from . import config

blueprint = Blueprint('chart_result_cache', __name__)

def connection():
    path = config.DATA_DIR / 'chart-result-cache.sqlite3'
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS results (cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)')
    return db

@blueprint.route('/api/chart-result-cache/<key>', methods=['GET', 'PUT'])
def cache(key):
    if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        return jsonify(error='无效缓存标识'), 400
    with connection() as db:
        if request.method == 'GET':
            row = db.execute('SELECT payload FROM results WHERE cache_key=?', (key,)).fetchone()
            return jsonify(found=bool(row), result=json.loads(row[0]) if row else None)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get('result'), dict):
            return jsonify(error='无效结果'), 400
        db.execute('INSERT OR REPLACE INTO results(cache_key,payload) VALUES(?,?)', (key, json.dumps(body['result'], ensure_ascii=False)))
        return jsonify(saved=True)
