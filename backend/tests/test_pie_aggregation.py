"""Unit and route tests for aggregation-based pie extraction and comparison."""
import io
import json

import pytest
from flask import Flask
from openpyxl import Workbook

from backend.app import _register_routes
from backend import pie_aggregation as pa
from backend.pie_aggregation import (PieAggregationError, aggregate_pie_source,
                                     auto_detect_aggregation, buckets_from_chart,
                                     compare_pie, parse_bucket_label,
                                     propose_aggregation_rule, validate_rule)


def _workbook():
    wb = Workbook()
    ws = wb.active
    ws.title = 'Data'
    ws.append(['Gene', 'Pathway', 'Evidence'])
    ws.append(['g1', 'P1', 'Y'])
    ws.append(['g2', 'P2', 'Y'])
    ws.append(['g3', 'P2', 'Y'])
    ws.append(['g4', 'P3', 'N'])
    ws.append(['g5', 'P3|P4', 'Y'])
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _buckets():
    return [
        {'label': '1 gene', 'min': 1, 'max': 1},
        {'label': '2 genes', 'min': 2, 'max': 2},
        {'label': '≥3 genes', 'min': 3, 'max': None},
    ]


def _rule(**overrides):
    rule = {
        'sheet': 'Data', 'header_row': 1, 'group_column': 'B',
        'filter_column': 'C', 'filter_required': True,
        'separator': '|', 'buckets': _buckets(),
    }
    rule.update(overrides)
    return rule


def _chart(**overrides):
    chart = {'chart_type': 'pie', 'points': [
        {'category': '1 gene', 'value': 75.0},
        {'category': '2 genes', 'value': 25.0},
        {'category': '≥3 genes', 'value': 0.0},
    ]}
    chart.update(overrides)
    return chart


# --------------------------------------------------------------------------- #
# validate_rule
# --------------------------------------------------------------------------- #
def test_validate_rule_normalizes_fields():
    normalized = validate_rule(_rule(group_column=' b '))
    assert normalized['group_column'] == 'B'
    assert normalized['filter_column'] == 'C'
    assert normalized['group_index'] == 2 and normalized['filter_index'] == 3
    assert normalized['buckets'][2]['max'] is None


def test_validate_rule_reports_missing_fields():
    with pytest.raises(PieAggregationError, match='缺少字段'):
        validate_rule({'sheet': 'Data'})


def test_validate_rule_rejects_overlapping_buckets():
    bad = _buckets()
    bad[1] = {'label': '2 genes', 'min': 1, 'max': 2}
    with pytest.raises(PieAggregationError, match='重叠'):
        validate_rule(_rule(buckets=bad))


def test_validate_rule_rejects_bad_column_and_same_filter():
    with pytest.raises(PieAggregationError, match='列字母'):
        validate_rule(_rule(group_column='1'))
    with pytest.raises(PieAggregationError, match='过滤列不能与分组列相同'):
        validate_rule(_rule(filter_column='B'))


# --------------------------------------------------------------------------- #
# bucket label parsing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(('label', 'expected'), [
    ('1 gene', (1, 1)),
    ('2 genes', (2, 2)),
    ('≥6 genes', (6, None)),
    ('>=10', (10, None)),
    ('no number', None),
])
def test_parse_bucket_label(label, expected):
    assert parse_bucket_label(label) == expected


def test_buckets_from_chart_uses_labels_then_defaults():
    built = buckets_from_chart(_chart())
    assert [b['label'] for b in built] == ['1 gene', '2 genes', '≥3 genes']
    assert built[2] == {'label': '≥3 genes', 'min': 3, 'max': None}
    default = buckets_from_chart({'points': []})
    assert default[0] == {'label': '1', 'min': 1, 'max': 1}
    assert default[-1]['max'] is None and len(default) == pa.DEFAULT_BUCKET_CAP


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
def test_aggregate_groups_splits_and_buckets_with_filter():
    rows = aggregate_pie_source(_workbook(), _rule())
    by_label = {row['category']: row for row in rows}
    assert by_label['1 gene']['count'] == 3 and by_label['1 gene']['value'] == 75.0
    assert by_label['2 genes']['count'] == 1 and by_label['2 genes']['value'] == 25.0
    assert by_label['≥3 genes']['count'] == 0
    assert by_label['≥3 genes']['status'] == 'review'
    assert rows[0]['total_groups'] == 4


def test_aggregate_without_filter_counts_evidence_n_rows():
    rows = aggregate_pie_source(_workbook(), _rule(filter_required=False))
    by_label = {row['category']: row for row in rows}
    # g4 (P3, N) now joins g5, so P3 grows to size 2; P1 and P4 stay size 1.
    assert by_label['1 gene']['count'] == 2 and by_label['2 genes']['count'] == 2


def test_aggregate_unknown_sheet_and_empty_groups_raise():
    with pytest.raises(PieAggregationError, match='工作表不存在'):
        aggregate_pie_source(_workbook(), _rule(sheet='Missing'))
    wb = Workbook(); ws = wb.active; ws.title = 'Data'
    ws.append(['Gene', 'Pathway', 'Evidence'])
    blank = io.BytesIO(); wb.save(blank)
    with pytest.raises(PieAggregationError, match='没有可用的分组'):
        aggregate_pie_source(blank.getvalue(), _rule())


# --------------------------------------------------------------------------- #
# comparison
# --------------------------------------------------------------------------- #
def test_compare_all_correct():
    rows = aggregate_pie_source(_workbook(), _rule())
    result = compare_pie(_chart(), rows, 0.1)
    assert result['correct'] == 3 and result['total'] == 3
    assert result['accuracy'] == 1.0 and result['missing'] == 0 and result['extra'] == 0
    assert all(item['status'] == '符合' for item in result['rows'])


def test_compare_flags_difference_beyond_tolerance():
    rows = aggregate_pie_source(_workbook(), _rule())
    chart = _chart(points=[
        {'category': '1 gene', 'value': 80.0},
        {'category': '2 genes', 'value': 25.0},
        {'category': '≥3 genes', 'value': 0.0},
    ])
    result = compare_pie(chart, rows, 0.05)  # 5% 相对容差
    first = result['rows'][0]
    # 相对误差 = |80−75|/75 ≈ 6.67%，超过 5% 阈值
    assert first['status'] == '差异' and first['absolute_error'] == 5.0
    assert first['relative_error'] == pytest.approx(0.066667, rel=1e-3)


def test_compare_detects_missing_and_extra():
    rows = aggregate_pie_source(_workbook(), _rule())
    # Image omits the open-ended bucket and adds a slice absent from the source.
    chart = {'chart_type': 'pie', 'points': [
        {'category': '1 gene', 'value': 75.0},
        {'category': '2 genes', 'value': 25.0},
        {'category': 'mystery', 'value': 4.0},
    ]}
    result = compare_pie(chart, rows, 0.1)
    statuses = {item['category']: item['status'] for item in result['rows']}
    assert statuses['mystery'] == '多读'
    assert statuses['≥3 genes'] == '漏读'
    assert result['missing'] == 1 and result['extra'] == 1


def test_compare_rejects_bad_tolerance_and_empty_source():
    rows = aggregate_pie_source(_workbook(), _rule())
    with pytest.raises(PieAggregationError, match='允许误差'):
        compare_pie(_chart(), rows, -1)
    with pytest.raises(PieAggregationError, match='标准聚合结果为空'):
        compare_pie(_chart(), [], 0.1)


def test_compare_near_zero_uses_absolute_floor():
    source_rows = [
        {'category': 'tiny', 'value': 0.5, 'count': 1, 'sheet': 'Data'},
        {'category': 'big', 'value': 99.5, 'count': 199, 'sheet': 'Data'},
    ]
    chart = {'chart_type': 'pie', 'points': [
        {'category': 'tiny', 'value': 0.9},   # 绝对差 0.4 ≤ 0.5 近零下限
        {'category': 'big', 'value': 99.5},
    ]}
    by_cat = {r['category']: r for r in compare_pie(chart, source_rows, 0.08)['rows']}
    assert by_cat['tiny']['status'] == '符合' and by_cat['tiny']['relative_error'] is None

    chart2 = {'chart_type': 'pie', 'points': [
        {'category': 'tiny', 'value': 1.2},   # 绝对差 0.7 > 0.5 近零下限
        {'category': 'big', 'value': 99.5},
    ]}
    by_cat2 = {r['category']: r for r in compare_pie(chart2, source_rows, 0.08)['rows']}
    assert by_cat2['tiny']['status'] == '差异'


# --------------------------------------------------------------------------- #
# AI proposal (model is mocked, workbook preview is real and masked)
# --------------------------------------------------------------------------- #
def _unmatched_chart():
    # 计数桶标签，但图读值在该工作簿任何候选下都无法拟合（fit 超 AUTO_FIT_MAX），
    # 迫使自动探测返回 None，从而进入 AI 分支。
    return {'chart_type': 'pie', 'points': [
        {'category': '1 gene', 'value': 90.0},
        {'category': '2 genes', 'value': 8.0},
        {'category': '≥3 genes', 'value': 2.0},
    ]}


def test_propose_aggregation_rule_builds_valid_rule(monkeypatch):
    captured = {}

    def fake_model_json(prompt):
        captured['prompt'] = prompt
        return {'sheet': 'Data', 'header_row': 1, 'group_column': 'B',
                'filter_column': 'C', 'filter_required': True, 'separator': '|',
                'reason': 'pathway column', 'uncertain': False}

    monkeypatch.setattr(pa, '_model_json', fake_model_json)
    rule = propose_aggregation_rule(_workbook(), _unmatched_chart())
    assert rule['group_column'] == 'B' and rule['filter_required'] is True
    assert rule['separator'] == '|' and rule['uncertain'] is False
    assert len(rule['buckets']) == 3
    # Masked preview must never leak real pathway names or values.
    assert 'P3|P4' not in captured['prompt'] and 'g1' not in captured['prompt']


def test_propose_aggregation_rule_propagates_model_error(monkeypatch):
    monkeypatch.setattr(pa, '_model_json', lambda prompt: {'error': 'no clue'})
    with pytest.raises(PieAggregationError, match='无法确定聚合位置'):
        propose_aggregation_rule(_workbook(), _unmatched_chart())


def test_propose_aggregation_rule_rejects_invalid_coordinates(monkeypatch):
    monkeypatch.setattr(pa, '_model_json', lambda prompt: {
        'sheet': 'Data', 'header_row': 1, 'group_column': 'ZZZ',
        'filter_required': False, 'separator': '|', 'uncertain': False})
    with pytest.raises(PieAggregationError, match='聚合位置无效'):
        propose_aggregation_rule(_workbook(), _unmatched_chart())


# --------------------------------------------------------------------------- #
# weighted mode (summarized wide tables)
# --------------------------------------------------------------------------- #
def _weighted_workbook():
    wb = Workbook()
    ws = wb.active
    ws.title = 'Sum'
    ws.append(['Category', 'Condition', 'Count'])
    ws.append(['A', 'ND', 70])
    ws.append(['B', 'ND', 20])
    ws.append(['C', 'ND', 10])
    ws.append(['A', 'D', 50])
    ws.append(['B', 'D', 50])
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _weighted_rule(**overrides):
    rule = {
        'mode': 'weighted', 'sheet': 'Sum', 'header_row': 1,
        'group_column': 'A', 'value_column': 'C',
        'filter_column': 'B', 'filter_required': True, 'filter_value': 'ND',
        'separator': ',',
        'buckets': [{'label': 'A'}, {'label': 'B'}, {'label': 'C'}],
    }
    rule.update(overrides)
    return rule


def test_weighted_sums_and_shares():
    rows = aggregate_pie_source(_weighted_workbook(), _weighted_rule())
    by = {r['category']: r for r in rows}
    assert by['A']['count'] == 70 and by['A']['value'] == 70.0
    assert by['B']['value'] == 20.0 and by['C']['value'] == 10.0
    assert rows[0]['total_groups'] == 3


def test_weighted_text_filter_switches_condition():
    rows = aggregate_pie_source(_weighted_workbook(),
                                _weighted_rule(filter_value='D'))
    by = {r['category']: r for r in rows}
    # D condition: A=50, B=50, C missing -> denominator 100, C is a review row.
    assert by['A']['value'] == 50.0 and by['B']['value'] == 50.0
    assert by['C']['value'] == 0.0 and by['C']['status'] == 'review'


def test_weighted_compare_all_correct():
    rows = aggregate_pie_source(_weighted_workbook(), _weighted_rule())
    chart = {'chart_type': 'pie', 'points': [
        {'category': 'A', 'value': 70.0},
        {'category': 'B', 'value': 20.0},
        {'category': 'C', 'value': 10.0},
    ]}
    result = compare_pie(chart, rows, 0.08)
    assert result['correct'] == 3 and result['accuracy'] == 1.0


def test_weighted_requires_value_column_and_rejects_duplicate_label():
    missing = {k: v for k, v in _weighted_rule().items() if k != 'value_column'}
    with pytest.raises(PieAggregationError, match='value_column'):
        validate_rule(missing)
    bad = _weighted_rule(buckets=[{'label': 'A'}, {'label': 'A'}])
    with pytest.raises(PieAggregationError, match='不能重复'):
        validate_rule(bad)


def test_count_mode_rejects_label_only_bucket():
    with pytest.raises(PieAggregationError, match='label/min/max'):
        validate_rule(_rule(buckets=[{'label': 'x'}]))


# --------------------------------------------------------------------------- #
# CSV helpers
# --------------------------------------------------------------------------- #
def test_csv_helpers_round_trip():
    rows = aggregate_pie_source(_workbook(), _rule())
    source_csv = pa.source_rows_csv(rows)
    assert source_csv.startswith('category,value,count,sheet,total_groups,status')
    assert '1 gene,75.0,3,Data,4,ready' in source_csv
    comparison = compare_pie(_chart(), rows, 0.1)
    detail_csv = pa.comparison_csv(comparison)
    assert detail_csv.startswith('category,image_value,source_value,source_count,sheet,absolute_error,relative_error,status')


# --------------------------------------------------------------------------- #
# End-to-end routes via Flask test client
# --------------------------------------------------------------------------- #
def _client():
    app = Flask(__name__)
    app.testing = True
    _register_routes(app)
    return app.test_client()


def test_pie_proposal_route(monkeypatch):
    monkeypatch.setattr(pa, '_model_json', lambda prompt: {
        'sheet': 'Data', 'header_row': 1, 'group_column': 'B',
        'filter_column': 'C', 'filter_required': True, 'separator': '|',
        'reason': 'ok', 'uncertain': False})
    response = _client().post('/api/chart-upload/general/pie-proposal', data={
        'source': (io.BytesIO(_workbook()), 'source.xlsx'),
        'chart': json.dumps(_unmatched_chart()),
    }, content_type='multipart/form-data')
    assert response.status_code == 200
    assert response.get_json()['group_column'] == 'B'


def test_pie_compare_route_returns_score_and_csv():
    response = _client().post('/api/chart-upload/general/pie-compare', data={
        'source': (io.BytesIO(_workbook()), 'source.xlsx'),
        'chart': json.dumps(_chart()),
        'rule': json.dumps(_rule()),
        'tolerance': '0.1',
    }, content_type='multipart/form-data')
    assert response.status_code == 200
    data = response.get_json()
    assert data['score']['accuracy'] == 1.0
    assert data['score']['correct'] == 3 and data['total_groups'] == 4
    assert 'category,value,count' in data['source_csv']
    assert len(data['rows']) == 3


def test_pie_compare_route_requires_source():
    response = _client().post('/api/chart-upload/general/pie-compare', data={
        'chart': json.dumps(_chart()), 'rule': json.dumps(_rule()),
    }, content_type='multipart/form-data')
    assert response.status_code == 400


# --------------------------------------------------------------------------- #
# Deterministic auto-detection (no AI call)
# --------------------------------------------------------------------------- #
def _detect_workbook():
    # 第 1 行是标题（仅 A 列），第 2 行才是真正的表头，模拟 661373 的长表结构。
    wb = Workbook()
    ws = wb.active
    ws.title = 'Cells'
    ws.append(['Number of cells per cluster', None, None])
    ws.append(['Cell_Type', 'state', 'total_cells'])
    ws.append(['NA1', 'DIABETIC', 100])
    ws.append(['NA2', 'DIABETIC', 60])
    ws.append(['CHO', 'DIABETIC', 40])
    ws.append(['NA1', 'NON_DIABETIC', 200])
    ws.append(['NA2', 'NON_DIABETIC', 100])
    ws.append(['CHO', 'NON_DIABETIC', 100])
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _detect_chart(values):
    return {'chart_type': 'pie', 'points': [
        {'category': 'NA1', 'value': values[0]},
        {'category': 'NA2', 'value': values[1]},
        {'category': 'CHO', 'value': values[2]},
    ]}


def test_auto_detect_picks_header_group_value_and_filter():
    # DIABETIC：total=200，NA1=50%、NA2=30%、CHO=20%
    rule = auto_detect_aggregation(_detect_workbook(), _detect_chart([50.0, 30.0, 20.0]))
    assert rule['mode'] == 'weighted'
    assert rule['sheet'] == 'Cells' and rule['header_row'] == 2
    assert rule['group_column'] == 'A' and rule['value_column'] == 'C'
    assert rule['filter_column'] == 'B' and rule['filter_required'] is True
    assert rule['filter_value'] == 'DIABETIC'
    assert [b['label'] for b in rule['buckets']] == ['NA1', 'NA2', 'CHO']


def test_auto_detect_fits_filter_value_from_chart():
    # NON_DIABETIC：total=400，NA1=50%、NA2=25%、CHO=25%
    rule = auto_detect_aggregation(_detect_workbook(), _detect_chart([50.0, 25.0, 25.0]))
    assert rule['filter_value'] == 'NON_DIABETIC'


def test_auto_detect_rule_aggregates_correctly():
    rule = auto_detect_aggregation(_detect_workbook(), _detect_chart([50.0, 30.0, 20.0]))
    by = {r['category']: r for r in aggregate_pie_source(_detect_workbook(), rule)}
    assert by['NA1']['value'] == 50.0 and by['NA1']['count'] == 100
    assert by['NA2']['value'] == 30.0 and by['CHO']['value'] == 20.0


def test_auto_detect_returns_none_for_count_buckets():
    chart = {'chart_type': 'pie', 'points': [
        {'category': '1 gene', 'value': 40.0},
        {'category': '2 genes', 'value': 60.0},
    ]}
    assert auto_detect_aggregation(_detect_workbook(), chart) is None


def test_auto_detect_returns_none_without_printed_values():
    chart = {'chart_type': 'pie', 'points': [
        {'category': 'NA1'}, {'category': 'NA2'}, {'category': 'CHO'},
    ]}
    assert auto_detect_aggregation(_detect_workbook(), chart) is None


def test_propose_prefers_deterministic_detection(monkeypatch):
    # 若自动探测命中，绝不应调用 AI 模型。
    def forbidden(prompt):
        raise AssertionError('auto-detection hit must not call the model')
    monkeypatch.setattr(pa, '_model_json', forbidden)
    rule = propose_aggregation_rule(_detect_workbook(), _detect_chart([50.0, 30.0, 20.0]))
    assert rule['filter_value'] == 'DIABETIC' and rule['uncertain'] is False


def _count_detect_workbook():
    # 明细行：Gene 唯一，Pathway 多值逗号分隔，Evidence 为 Y/空（空行过滤后排除）。
    wb = Workbook()
    ws = wb.active
    ws.title = 'Detail'
    ws.append(['Gene', 'Pathway', 'Evidence'])
    ws.append(['g1', 'P1', 'Y'])
    ws.append(['g2', 'P1, P2', 'Y'])
    ws.append(['g3', 'P1', 'Y'])
    ws.append(['g4', 'P2', 'Y'])
    ws.append(['g5', 'P3', 'Y'])
    ws.append(['g6', 'P4', None])
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def test_auto_detect_count_picks_group_separator_and_filter():
    # 过滤 Evidence=Y：P1=3、P2=2、P3=1，共 3 个通路，三桶各一，占比均为 33.33%。
    chart = {'chart_type': 'pie', 'points': [
        {'category': '1 gene', 'value': 33.33},
        {'category': '2 genes', 'value': 33.33},
        {'category': '≥3 genes', 'value': 33.33},
    ]}
    rule = auto_detect_aggregation(_count_detect_workbook(), chart)
    assert rule['mode'] == 'count' and rule['sheet'] == 'Detail'
    assert rule['group_column'] == 'B' and rule['separator'] == ','
    assert rule['filter_column'] == 'C' and rule['filter_required'] is True
    assert rule['filter_value'] == 'Y'
    by = {r['category']: r for r in aggregate_pie_source(_count_detect_workbook(), rule)}
    assert by['1 gene']['count'] == 1 and by['2 genes']['count'] == 1
    assert by['≥3 genes']['count'] == 1
    assert by['1 gene']['value'] == pytest.approx(33.33, abs=0.02)
