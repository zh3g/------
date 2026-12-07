"""Regression checks for independent chart reading and source comparison."""
import io
import json
import csv

import pytest
from flask import Flask
from openpyxl import Workbook

from backend.app import _register_routes
from backend.general_chart_workflow import (GeneralChartWorkflowError, extract_source_rows,
                                            propose_source_mapping, score_expected_categories)
from backend import general_chart_reader


def _workbook():
    wb = Workbook()
    sheet = wb.active
    sheet.title = 'Data'
    sheet.append(['Category', 'Value'])
    sheet.append(['A', 10])
    sheet.append(['B', 20])
    sheet.append(['Formula without cache', '=1+1'])
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _compare(points, expected='', confirmed=False):
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    return app.test_client().post('/api/chart-upload/general/compare', data={
        'source': (io.BytesIO(_workbook()), 'source.xlsx'),
        'chart': json.dumps({'points': points}),
        'sheet': 'Data', 'header_row': '1', 'category_column': 'A', 'value_column': 'B',
        'tolerance': '0.1', 'expected_categories': expected,
        'confirm_single_series_units': '1' if confirmed else '0',
    }, content_type='multipart/form-data')


def test_missing_and_extra_do_not_inflate_score():
    response = _compare([{'category': 'A', 'value': 10, 'series': ''},
                         {'category': 'extra', 'value': 3, 'series': ''}], 'A\nB', True)
    assert response.status_code == 200
    data = response.get_json()
    assert (data['score']['correct'], data['score']['total'], data['score']['missing'], data['score']['extra_count']) == (1, 2, 1, 1)
    assert data['score']['accuracy'] == 0.5
    assert 'A2' in data['source_csv'] and 'B2' in data['source_csv']
    assert 'Formula without cache,,Data,A4,B4,review' in data['source_csv']


def test_source_row_selection_scans_read_only_sheet_once(monkeypatch):
    from backend import general_chart_workflow

    class Sheet:
        title = 'Data'
        max_row = 8
        max_column = 2
        calls = []

        def iter_rows(self, **kwargs):
            self.calls.append(kwargs)
            assert kwargs['min_row'] == 2 and kwargs['max_row'] == 8
            for row in range(kwargs['min_row'], kwargs['max_row'] + 1):
                yield (f'category-{row}', row * 10)

    class Workbook:
        sheetnames = ['Data']

        def __init__(self):
            self.sheet = Sheet()

        def __getitem__(self, _name):
            return self.sheet

        def close(self):
            pass

    workbook = Workbook()
    monkeypatch.setattr(general_chart_workflow, 'load_workbook', lambda *args, **kwargs: workbook)

    rows = extract_source_rows(_workbook(), 'Data', 1, 'A', 'B', source_rows=[4, 2])

    assert [row['category_cell'] for row in rows] == ['A2', 'A4']
    assert [row['value'] for row in rows] == [20.0, 40.0]
    assert len(workbook.sheet.calls) == 1


def test_compare_honors_selected_rows_and_returns_cell_provenance():
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    response = app.test_client().post('/api/chart-upload/general/compare', data={
        'source': (io.BytesIO(_workbook()), 'source.xlsx'),
        'chart': json.dumps({'points': [{'category': 'A', 'value': 10}]}),
        'sheet': 'Data', 'header_row': '1', 'category_column': 'A', 'value_column': 'B',
        'source_rows': '[2]', 'tolerance': '0.1'}, content_type='multipart/form-data')
    assert response.status_code == 200
    result = response.get_json()
    assert [row['category'] for row in result['rows']] == ['A']
    assert result['rows'][0]['source_sheet'] == 'Data'
    assert result['rows'][0]['category_cell'] == 'A2'
    assert result['rows'][0]['source_cell'] == 'B2'
    assert 'image_value,source_value,source_sheet' in result['comparison_csv']
    assert 'A,,10,10.0,Data,A2,,B2,0.0,符合' in result['comparison_csv']


def test_explicitly_unrecognized_chart_point_is_not_compared():
    response = _compare([{'category': 'A', 'value': 10, 'status': 'unknown'}])
    assert response.status_code == 200
    assert response.get_json()['rows'][0]['status'] == '待确认'


def test_duplicate_and_series_are_not_marked_correct():
    response = _compare([{'category': 'A', 'value': 10, 'series': ''},
                         {'category': 'A', 'value': 10, 'series': ''},
                         {'category': 'B', 'value': 20, 'series': 'test'}])
    assert response.status_code == 200
    assert [x['status'] for x in response.get_json()['rows']] == ['待确认'] * 3


def test_score_requires_complete_unique_source_and_confirmation():
    response = _compare([{'category': 'A', 'value': 10, 'series': ''}], 'A\nB', False)
    assert response.status_code == 422
    try:
        score_expected_categories([], ['A', 'a'], [{'category': 'A'}])
    except ValueError as exc:
        assert '重复' in str(exc)
    else:
        raise AssertionError('重复清单必须拒绝')


def test_image_only_model_input_and_csv_unknown(monkeypatch):
    from PIL import Image
    image = io.BytesIO()
    Image.new('RGB', (20, 20), 'white').save(image, format='PNG')
    captured = {}
    monkeypatch.setattr(general_chart_reader.providers, 'get_config', lambda _: {'id': 'ecloud'})
    monkeypatch.setattr(general_chart_reader.providers, 'get_api_key', lambda _: 'test-key')
    def fake_chat(provider, key, messages, **kwargs):
        captured['messages'] = messages
        return {'ok': True, 'content': json.dumps({'chart_type': 'bar', 'numeric_axis': {'scale': 'linear', 'axis':'y',
            'ticks': [{'value':0, 'coordinate':1}, {'value':10, 'coordinate':0}]}, 'points': [
            {'category': 'A', 'value': 999, 'position': {'x':.2, 'y':.65}, 'unit':'mg', 'series':None, 'value_source':'axis_position'},
            {'category': 'B', 'value': None, 'unit': 'mg', 'series': '', 'value_source': 'unknown'},
        ]})}
    monkeypatch.setattr(general_chart_reader.ai, 'chat', fake_chat)
    result = general_chart_reader.read_chart_direct(image.getvalue(), chart_id='panel-A')
    messages = captured['messages']
    assert len(messages) == 1 and len(messages[0]['content']) == 2
    assert [part['type'] for part in messages[0]['content']] == ['text', 'image_url']
    assert 'Dataset S3' not in json.dumps(messages)
    rows = list(csv.DictReader(io.StringIO(general_chart_reader.chart_points_csv(result))))
    assert rows[0]['value'] == '3.5' and rows[0]['value_source'] == 'estimated'
    assert rows[1]['value'] == '' and rows[1]['value_source'] == 'unknown'


def test_long_table_matches_category_and_series():
    wb = Workbook(); ws = wb.active; ws.title = 'Data'
    ws.append(['category', 'series', 'value'])
    ws.append(['A', 'control', 10]); ws.append(['A', 'treatment', 20])
    output = io.BytesIO(); wb.save(output)
    app = Flask(__name__); app.testing = True; _register_routes(app)
    response = app.test_client().post('/api/chart-upload/general/compare', data={
        'source': (io.BytesIO(output.getvalue()), 'source.xlsx'),
        'chart': json.dumps({'points': [{'category':'A','series':'control','value':10},
                                       {'category':'A','series':'treatment','value':10}]}),
        'sheet':'Data', 'header_row':'1', 'category_column':'A', 'series_column':'B',
        'value_column':'C', 'tolerance':'0.1'}, content_type='multipart/form-data')
    assert response.status_code == 200
    result = response.get_json()
    assert [row['status'] for row in result['rows']] == ['符合', '差异']
    assert [row['source_cell'] for row in result['rows']] == ['C2', 'C3']
    assert 'series_cell' in result['source_csv'] and 'B2' in result['source_csv']


def test_numeric_categories_past_first_hundred_and_dimensionless_sheet(monkeypatch):
    from backend import scatter_coverage
    from zipfile import ZipFile
    import re
    wb = Workbook()
    ws = wb.active
    ws.append(["Category", "Value"])
    wb.create_sheet("Empty")
    for i in range(105):
        ws.append([i, i + 10000])
    original, rewritten = io.BytesIO(), io.BytesIO()
    wb.save(original)
    with ZipFile(original) as src, ZipFile(rewritten, "w") as dest:
        for item in src.infolist():
            data = src.read(item)
            if item.filename.startswith("xl/worksheets/sheet"):
                data = re.sub(rb"<dimension [^>]*/>", b"", data)
            dest.writestr(item, data)

    def suggest(prompt, provider_id):
        assert provider_id == "example"
        assert "10004" not in prompt
        return {"sheet": ws.title, "header_row": 1, "category_column": "A", "value_column": "B",
                "series_column": None, "reason": "表头明确", "uncertain": False}
    monkeypatch.setattr(scatter_coverage, "_model_json", suggest)
    blob = rewritten.getvalue()
    empty = next(s for s in scatter_coverage.workbook_preview(blob) if s["sheet"] == "Empty")
    assert (empty["max_row"], empty["max_column"], empty["preview"]) == (0, 0, [])
    result = propose_source_mapping(blob, {"points": [{"category": str(i)} for i in range(105)]}, "example")
    assert result["selected_rows"] == list(range(2, 107))
    assert extract_source_rows(blob, ws.title, 1, "A", "B", source_rows=[106])[0]["value"] == 10104


def test_multiseries_score_counts_missing_and_extra():
    source = [{'category': 'A', 'series': 'control'}, {'category': 'A', 'series': 'treated'}]
    results = [{'category': 'A', 'series': 'control', 'status': '符合'},
               {'category': 'B', 'series': 'control', 'status': '差异'}]
    score = score_expected_categories(results, ['A | control', 'A | treated'], source, multi_series=True)
    assert (score['correct'], score['total'], score['missing'], score['extra_count']) == (1, 2, 1, 1)
    assert score['accuracy'] == 0.5


def _proposal_workbook():
    wb = Workbook(); ws = wb.active; ws.title = 'Data'
    ws.append(['Category', 'Series', 'Value'])
    ws.append(['A', 'control', 987654])
    output = io.BytesIO(); wb.save(output)
    return output.getvalue()


def test_source_proposal_returns_valid_series_column_without_exposing_values(monkeypatch):
    from backend import scatter_coverage
    captured = {}
    def fake_model_json(prompt, provider_id=None):
        captured['prompt'] = prompt
        return {'sheet': 'Data', 'header_row': 1, 'category_column': 'A',
                'series_column': 'B', 'value_column': 'C', 'reason': '系列表头', 'uncertain': False}
    monkeypatch.setattr(scatter_coverage, '_model_json', fake_model_json)

    result = propose_source_mapping(_proposal_workbook(), {'points': [{'category': 'A'}]})

    assert result['series_column'] == 'B'
    assert result['selected_rows'] == [2]
    assert result['uncertain'] is False
    assert '987654' not in captured['prompt']
    assert 'control' not in captured['prompt']
    assert '<numeric>' in captured['prompt'] and '<masked>' in captured['prompt']


def test_source_proposal_without_series_returns_empty_series_column(monkeypatch):
    from backend import scatter_coverage
    monkeypatch.setattr(scatter_coverage, '_model_json', lambda prompt, provider_id=None: {
        'sheet': 'Data', 'header_row': 1, 'category_column': 'A', 'value_column': 'C',
        'series_column': None, 'reason': '单系列', 'uncertain': False})

    result = propose_source_mapping(_proposal_workbook(), {'points': [{'category': 'A'}]})

    assert result['series_column'] is None


@pytest.mark.parametrize('series_column', ['A', 'D', 'A1'])
def test_source_proposal_rejects_conflicting_or_out_of_range_series_column(monkeypatch, series_column):
    from backend import scatter_coverage
    monkeypatch.setattr(scatter_coverage, '_model_json', lambda prompt, provider_id=None: {
        'sheet': 'Data', 'header_row': 1, 'category_column': 'A', 'value_column': 'C',
        'series_column': series_column, 'reason': 'test', 'uncertain': False})

    with pytest.raises(GeneralChartWorkflowError, match='位置无效'):
        propose_source_mapping(_proposal_workbook(), {'points': []})


def _multiseries_proposal_workbook(duplicate_series_column=False):
    wb = Workbook(); ws = wb.active; ws.title = 'Data'
    ws.append(['Category', 'Series', 'Value', 'Other' if duplicate_series_column else None])
    ws.append(['A', 'Control', 987654, 'Control' if duplicate_series_column else None])
    ws.append(['A', 'Treatment', 123456, 'Treatment' if duplicate_series_column else None])
    output = io.BytesIO(); wb.save(output)
    return output.getvalue()


def test_missing_series_column_is_inferred_from_unique_masked_preview_match(monkeypatch):
    from backend import scatter_coverage
    captured = {}
    def fake_model_json(prompt, provider_id=None):
        captured['prompt'] = prompt
        return {'sheet': 'Data', 'header_row': 1, 'category_column': 'A', 'value_column': 'C',
                'reason': '图例系列位于 B 列', 'uncertain': False}
    monkeypatch.setattr(scatter_coverage, '_model_json', fake_model_json)
    chart = {'points': [{'category': 'A', 'series': 'Control', 'value': 2},
                        {'category': 'A', 'series': 'Treatment', 'value': 4}]}

    result = propose_source_mapping(_multiseries_proposal_workbook(), chart)

    assert result['series_column'] == 'B'
    assert result['uncertain'] is False
    assert 'series_column' in captured['prompt'] and '必须包含' in captured['prompt']
    assert '987654' not in captured['prompt'] and '123456' not in captured['prompt']
    context = json.loads(captured['prompt'].split('\n')[-1])
    assert context['series'] == ['Control', 'Treatment']
    assert 'Control' not in str(context['sheets']) and 'Treatment' not in str(context['sheets'])
    assert '<masked>' in captured['prompt']


def test_prompt_redacts_preamble_and_body_text_but_keeps_detected_headers(monkeypatch):
    from backend import scatter_coverage
    wb = Workbook(); ws = wb.active; ws.title = 'Data'
    ws.append(['Metadata', 'PRIVATE NOTE'])
    ws.append(['Category', 'Series', 'Value'])
    ws.append(['A', 'Control', 987654])
    ws.append(['A', 'Treatment', 123456])
    output = io.BytesIO(); wb.save(output)
    captured = {}
    def fake_model_json(prompt, provider_id=None):
        captured['prompt'] = prompt
        return {'sheet': 'Data', 'header_row': 2, 'category_column': 'A', 'value_column': 'C',
                'reason': 'test', 'uncertain': False}
    monkeypatch.setattr(scatter_coverage, '_model_json', fake_model_json)
    chart = {'points': [{'category': 'A', 'series': 'Control', 'value': 2},
                        {'category': 'A', 'series': 'Treatment', 'value': 4}]}

    result = propose_source_mapping(output.getvalue(), chart)

    assert result['series_column'] == 'B'
    assert 'Category' in captured['prompt'] and 'Series' in captured['prompt']
    assert 'Metadata' not in captured['prompt'] and 'PRIVATE NOTE' not in captured['prompt']
    context = json.loads(captured['prompt'].split('\n')[-1])
    assert context['series'] == ['Control', 'Treatment']
    assert 'Control' not in str(context['sheets']) and 'Treatment' not in str(context['sheets'])
    assert '987654' not in captured['prompt'] and '123456' not in captured['prompt']


@pytest.mark.parametrize(('duplicate_column', 'labels'), [
    (True, ['Control', 'Treatment']),
    (False, ['Control', 'Not in preview']),
])
def test_missing_series_column_without_unique_match_is_empty_and_uncertain(monkeypatch, duplicate_column, labels):
    from backend import scatter_coverage
    monkeypatch.setattr(scatter_coverage, '_model_json', lambda prompt, provider_id=None: {
        'sheet': 'Data', 'header_row': 1, 'category_column': 'A', 'value_column': 'C',
        'reason': '未给出系列列', 'uncertain': False})
    chart = {'points': [{'category': 'A', 'series': label, 'value': i}
                        for i, label in enumerate(labels, start=1)]}

    result = propose_source_mapping(_multiseries_proposal_workbook(duplicate_column), chart)

    assert result['series_column'] is None
    assert result['uncertain'] is True
