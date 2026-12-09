"""Call the real combined /line/rules endpoint for one panel."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from backend import config, providers, security  # noqa: E402


def main():
    key = security.decrypt_api_key((config.DATA_DIR / 'ecloud.enc').read_bytes())
    providers.configure_local(type('Local', (), {
        'base_url': 'https://zhenze-huhehaote.cmecloud.cn/v1',
        'model': 'deepseek-v4.1-flash', 'api_key': key,
    })())
    from flask import Flask
    from backend.app import _register_routes
    work = Path(__file__).resolve().parent
    inputs = work.parent / '1用户输入'
    app = Flask(__name__); app.testing = True
    _register_routes(app)
    client = app.test_client()
    response = client.post('/api/chart-upload/line/rules', data={
        'file': ((inputs / '673995v2_fig1.png').open('rb'), '673995v2_fig1.png'),
        'source': ((inputs / '673995_file07.xlsx').open('rb'), '673995_file07.xlsx'),
        'candidate': json.dumps({'id': 'C', 'label': 'C', 'box': [.5, .19, 1, .49]}),
        'sheet': 'Experimental replicates',
    }, content_type='multipart/form-data')
    body = response.get_json()
    output = {'http_status': response.status_code}
    if response.status_code == 200:
        output['image_series'] = [s['name'] for s in body['image_rule']['series']]
        output['image_point_counts'] = {s['name']: len(s['point_x_values']) for s in body['image_rule']['series']}
        output['source_rule'] = body['source_rule']
        output['crop_size'] = body['crop_size']
    else:
        output['error'] = body
    (work / 'HTTP组合规则接口_C.json').write_text(
        json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
