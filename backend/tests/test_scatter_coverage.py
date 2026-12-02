"""散点区域比较的接口回归，使用明确的规则验证原始表格和图像保持独立。"""
import io
import json

from flask import Flask
from openpyxl import Workbook
from PIL import Image, ImageDraw
import numpy as np
import cv2

from backend.app import _register_routes
from backend import config
from backend.scatter_coverage import refine_image_rules


def test_scatter_compare_with_confirmed_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    image = Image.new('RGB', (100, 100), 'white')
    ImageDraw.Draw(image).rectangle((45, 45, 49, 49), fill=(0, 0, 255))
    image_blob = io.BytesIO()
    image.save(image_blob, format='PNG')
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Data'
    sheet.append(['name', 'x', 'y'])
    sheet.append(['first', 5, 5])
    sheet.append(['missing', 9, 9])
    sheet.append(['invalid', None, 1])
    workbook_blob = io.BytesIO()
    workbook.save(workbook_blob)
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    response = app.test_client().post('/api/chart-upload/scatter/compare', data={
        'file': (io.BytesIO(image_blob.getvalue()), 'plot.png'),
        'source': (io.BytesIO(workbook_blob.getvalue()), 'source.xlsx'),
        'candidate': json.dumps({'id': 'single', 'box': [0, 0, 1, 1]}),
        'image_rule': json.dumps({'plot_box': [0, 0, 100, 100], 'scale': 'linear',
                                  'x_ticks': [{'pixel': 0, 'value': 0}, {'pixel': 100, 'value': 10}],
                                  'y_ticks': [{'pixel': 0, 'value': 10}, {'pixel': 100, 'value': 0}]}),
        'source_rule': json.dumps({'sheet': 'Data', 'start_row': 2, 'end_row': 4,
                                   'name_col': 'A', 'x_col': 'B', 'y_col': 'C', 'y_transform': 'direct'}),
    }, content_type='multipart/form-data')
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result['weights'] == [0.4, 0.3, 0.3]
    for run in result['runs']:
        assert run['source_count'] == 2
        assert run['source_unusable_count'] == 1
        assert run['source_covered_count'] == 1
        assert '无候选，请检查' in run['source_comparison_csv']
        assert 'Data,B2,C2' in result['source_csv']


def test_refine_axis_positions_uses_ocr_not_model_pixel_guesses(monkeypatch):
    image = np.full((120, 200, 3), 255, dtype=np.uint8)
    cv2.line(image, (30, 100), (180, 100), (0, 0, 0), 1)
    cv2.line(image, (30, 15), (30, 100), (0, 0, 0), 1)
    _, encoded = cv2.imencode('.png', image)
    def fake_ocr(array):
        if array.shape[0] < 150:
            return [{'text': '-2', 'cx': 50 * 5, 'cy': 30},
                    {'text': '2', 'cx': 150 * 5, 'cy': 30}]
        return [{'text': '0', 'cx': 10 * 2, 'cy': 90 * 2},
                {'text': '1', 'cx': 10 * 2, 'cy': 30 * 2}]
    monkeypatch.setattr('backend.chart_upload._ocr_boxes', fake_ocr)
    result = refine_image_rules(encoded.tobytes(), {'x_ticks': [{'value': -2, 'pixel': 5}, {'value': 2, 'pixel': 10}],
                                                     'y_ticks': [{'value': 0, 'pixel': 5}, {'value': 1, 'pixel': 10}]})
    assert all(abs(a - b) <= 1 for a, b in zip(result['plot_box'], [30, 15, 181, 101]))
    assert [t['pixel'] for t in result['x_ticks']] == [50, 150]
    assert [t['pixel'] for t in result['y_ticks']] == [90, 30]


def test_empty_regions_have_no_match_rate():
    from backend.scatter_coverage import compare_regions
    result = compare_regions([], [{'x': 1, 'y': 2}], 0.1, 0.1)
    assert result['source_coverage'] == 0
    assert result['region_match_rate'] is None
