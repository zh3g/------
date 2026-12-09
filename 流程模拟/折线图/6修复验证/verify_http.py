"""Replay saved C/D/F rules through the real /line/compare HTTP route."""
from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from flask import Flask  # noqa: E402

from backend.app import _register_routes  # noqa: E402

WORK = Path(__file__).resolve().parent
INPUT = WORK.parent / '1用户输入'
BOXES = {'C': [.5, .19, 1, .49], 'D': [0, .49, 1, .75], 'F': [.5, .75, 1, 1]}


def main():
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    client = app.test_client()
    image = (INPUT / '673995v2_fig1.png').read_bytes()
    source = (INPUT / '673995_file07.xlsx').read_bytes()
    result = {}
    for panel in 'CDF':
        image_rule = json.loads((WORK / f'{panel}_image_rule.json').read_text(encoding='utf-8'))
        source_rule = json.loads((WORK / f'{panel}_source_rule.json').read_text(encoding='utf-8'))
        response = client.post('/api/chart-upload/line/compare', data={
            'file': (io.BytesIO(image), '673995v2_fig1.png'),
            'source': (io.BytesIO(source), '673995_file07.xlsx'),
            'candidate': json.dumps({'id': panel, 'label': panel, 'box': BOXES[panel]}),
            'image_rule': json.dumps(image_rule),
            'source_rule': json.dumps(source_rule),
        }, content_type='multipart/form-data')
        body = response.get_json()
        if response.status_code != 200:
            result[panel] = {'http_status': response.status_code, 'error': body}
            continue
        chart_fields = next(csv.reader(io.StringIO(body['chart_csv'])))
        source_fields = next(csv.reader(io.StringIO(body['standard_csv'])))
        result[panel] = {
            'http_status': response.status_code,
            'metric': body['metric'],
            'chart_rows': len(body['chart_rows']),
            'source_rows': len(body['standard_rows']),
            'markings': len(body['markings']),
            'crop_size': body.get('crop_size'),
            'preview_value_present': bool(body.get('crop_preview_data_url')),
            'csv_fields_equal': chart_fields == source_fields,
            'csv_fields': chart_fields,
            'nonmatched': [
                {'category': row['category'], 'series': row['series'],
                 'chart_value': row.get('chart_value'), 'value': row.get('value'),
                 'relative_error': row.get('relative_error'),
                 'absolute_limit': (row.get('tolerance') or {}).get('absolute_limit'),
                 'status': row['comparison_status'], 'reason': row['comparison_reason']}
                for row in body['comparison'] if row['comparison_status'] != 'matched'
            ],
        }
    (WORK / 'HTTP预演核验.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({p: {k: v for k, v in data.items() if k != 'metric'} |
                         {'display': data.get('metric', {}).get('display')}
                      for p, data in result.items()}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
