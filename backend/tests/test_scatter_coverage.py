"""散点区域比较的接口回归，使用明确的规则验证原始表格和图像保持独立。"""
import io
import json

from flask import Flask
from openpyxl import Workbook
from PIL import Image, ImageDraw
import numpy as np
import cv2
import pytest

from backend.app import _register_routes
from backend import config
from backend.scatter_coverage import refine_image_rules


def test_source_rule_respects_selected_sheet(monkeypatch):
    from backend import scatter_coverage
    monkeypatch.setattr(scatter_coverage, '_masked_sheets', lambda blob: [
        {'sheet': 'First'}, {'sheet': 'Second'}])
    captured = {}
    def model(prompt, **kwargs):
        captured['prompt'] = prompt
        return {'sheet': 'Second'}
    monkeypatch.setattr(scatter_coverage, '_model_json', model)
    result = scatter_coverage.propose_source_rules(b'workbook', {}, selected_sheet='Second')
    assert result['sheet'] == 'Second'
    assert 'First' not in captured['prompt']


def test_scatter_text_mask_preserves_colored_marker():
    import numpy as np
    from backend.scatter_coverage import extract_regions

    image = np.full((100, 100, 3), 255, dtype=np.uint8)
    image[20:25, 25:40] = (0, 0, 0)
    image[30:35, 45:50] = (0, 0, 255)
    ticks = [{'pixel': 10, 'value': 0}, {'pixel': 90, 'value': 10}]
    text = [{'x0': 24, 'y0': 19, 'x1': 40, 'y1': 25, 'text': 'label', 'conf': 0.9}]
    regions, _ = extract_regions(image, [10, 10, 90, 90], [ticks, ticks], 10, text_boxes=text)
    assert any(region['color'] == '红色' for region in regions)
    assert not any(region['color'] == '灰黑色' for region in regions)


def test_codex_session_recommends_panel_without_api_key(monkeypatch):
    from backend import scatter_coverage

    monkeypatch.setenv("CHARTAUDIT_CODEX_CLI", "codex")
    monkeypatch.setattr(scatter_coverage.providers, "get_api_key", lambda provider_id: None)
    calls = []

    def chat(provider, key, messages, **kwargs):
        assert provider["id"] == "codex-session" and not key
        calls.append(messages[0]["content"])
        return {"ok": True, "content": '{"panel_id":"A","reason":"标签匹配"}'}

    monkeypatch.setattr(scatter_coverage.ai, "chat", chat)
    assert scatter_coverage._model_json("推荐子图", provider_id="codex-session")["panel_id"] == "A"
    image = io.BytesIO()
    Image.new("RGB", (64, 64)).save(image, format="PNG")
    source = io.BytesIO()
    Workbook().save(source)
    result = scatter_coverage.recommend_panel(image.getvalue(), source.getvalue(),
                                             [{"id": "A", "box": [0, 0, 1, 1]}], "codex-session")
    assert result == {"panel_id": "A", "reason": "标签匹配", "matches": []}
    assert [[part["type"] for part in content] for content in calls] == [["text"], ["text", "image_url"]]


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
    assert result['crop_size'] == [100, 100]
    assert result['crop_pixel_box'] == [0, 0, 100, 100]
    assert result['region_box_coordinates'] == 'crop_pixel_xyxy_inclusive'
    assert result['image_rule']['y_ticks'][0]['value'] == 10
    for run in result['runs']:
        assert run['region_boxes']
        for box, row in zip(run['region_boxes'], run['region_rows']):
            assert box['pixel_box'] == json.loads(row['pixel_box'])
            assert box['candidate_count'] == row['candidate_count']
            assert 45 <= box['pixel_box'][0] <= box['pixel_box'][2] <= 49
            assert 45 <= box['pixel_box'][1] <= box['pixel_box'][3] <= 49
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


def test_extract_regions_maps_inclusive_pixels_with_reversed_axis():
    from backend.scatter_coverage import extract_regions
    image = np.full((100, 100, 3), 255, dtype=np.uint8)
    image[30:33, 20:23] = (255, 0, 0)
    axes = ([{'pixel': 0, 'value': 0}, {'pixel': 100, 'value': 10}],
            [{'pixel': 0, 'value': 10}, {'pixel': 100, 'value': 0}])
    regions, slopes = extract_regions(image, [10, 10, 90, 90], axes, 10)
    assert len(regions) == 1
    assert regions[0]['pixel_box'] == [20, 30, 22, 32]
    assert [regions[0][k] for k in ('xmin', 'xmax', 'ymin', 'ymax')] == pytest.approx([2, 2.2, 6.8, 7])
    assert slopes == pytest.approx([0.1, 0.1])


@pytest.mark.parametrize("color", [(0, 0, 0), (100, 100, 100), (0, 180, 0),
                                   (0, 140, 255), (180, 40, 160)])
def test_foreground_colors_leave_axis_lines_out(color):
    from backend.scatter_coverage import extract_regions
    image = np.full((100, 100, 3), 255, dtype=np.uint8)
    image[10:90, 10] = 0
    image[30:33, 20:23] = color
    axis = [{"pixel": 0, "value": 0}, {"pixel": 100, "value": 100}]
    boxes, _ = extract_regions(image, [10, 10, 90, 90], [axis, axis], 10)
    assert [row["pixel_box"] for row in boxes] == [[20, 30, 22, 32]]


def test_som_uses_selected_backend_transport(monkeypatch):
    from backend import ai
    from backend.cwh_reader import ai_client
    from backend.cwh_reader.config import AIConfig
    cfg = AIConfig("vlm", "test", "https://example.invalid/v1", "my-vision", "p-custom")
    def chat(provider, key, messages, **kwargs):
        assert provider["id"] == cfg.provider_id and provider["model"] == cfg.model
        assert key == cfg.api_key and kwargs["compact"]
        return {"ok": True, "content": '结果 {"matches": []}'}
    monkeypatch.setattr(ai, "chat", chat)
    assert ai_client.chat_json(cfg, [], required_keys=("matches",))["parsed"] == {"matches": []}


def test_extract_regions_rejects_inconsistent_linear_ticks():
    from backend.scatter_coverage import extract_regions
    image = np.full((100, 100, 3), 255, dtype=np.uint8)
    axes = ([{'pixel': 0, 'value': 0}, {'pixel': 50, 'value': 9}, {'pixel': 100, 'value': 10}],
            [{'pixel': 0, 'value': 10}, {'pixel': 100, 'value': 0}])
    with pytest.raises(ValueError, match='刻度位置与数值不一致'):
        extract_regions(image, [0, 0, 100, 100], axes, 10)


def test_empty_regions_have_no_match_rate():
    from backend.scatter_coverage import compare_regions
    result = compare_regions([], [{'x': 1, 'y': 2}], 0.1, 0.1)
    assert result['source_coverage'] == 0
    assert result['region_match_rate'] is None
