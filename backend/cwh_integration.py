"""Read an already cropped chart using CWH's image observation and CV refinement."""
import csv
import json
import tempfile
from pathlib import Path

from . import ai, providers
from .cwh_reader import chart_reader
from .vlm_chart_reader import VLMChartReaderError, _model_failure


def read_crop(image_bytes, chart_id):
    provider = providers.get_config(providers.BUILTIN_ID)
    key = providers.get_api_key(provider['id']) if provider else None
    if not provider or not key:
        raise VLMChartReaderError('missing_api_key', '请先配置视觉模型 API Key')
    messages = [
        {'role': 'system', 'content': chart_reader.CHART_READ_SYSTEM_PROMPT},
        {'role': 'user', 'content': [
            {'type': 'text', 'text': chart_reader.CHART_READ_USER_TEMPLATE.format(panel_id=chart_id)},
            ai.image_part(image_bytes),
        ]},
    ]
    response = ai.chat(provider, key, messages, max_tokens=8000, timeout=180, compact=True)
    if not response.get('ok'):
        raise _model_failure(response)
    if response.get('finish_reason') == 'length':
        raise VLMChartReaderError('truncated_response', '视觉模型输出被截断，请重试')
    try:
        observation = json.loads(response.get('content') or '')
        chart_reader._validate_chart(observation)
        observation['panel_id'] = chart_id
        for point in observation['points']:
            point['panel_id'] = chart_id
        with tempfile.TemporaryDirectory(prefix='cwh-chart-') as temp:
            root = Path(temp)
            image_path = root / 'crop.png'
            image_path.write_bytes(image_bytes)
            if observation.get('chart_type') == 'scatter':
                chart_reader.refine_scatter_with_cv_and_som(image_path, observation, root, ai_config=None)
            else:
                chart_reader.refine_bar_y_ratios_with_cv(image_path, observation)
            csv_path = root / 'chart.csv'
            chart_reader.chart_json_to_csv(observation, csv_path)
            with csv_path.open(encoding='utf-8-sig', newline='') as stream:
                csv_rows = list(csv.DictReader(stream))
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise VLMChartReaderError('invalid_response', '曹维宏读图结果解析失败：' + type(exc).__name__) from None

    kind = str(observation.get('chart_type') or 'other')
    kind = {'grouped_bar': 'bar', 'stacked_bar': 'bar'}.get(kind, kind)
    if kind not in {'bar', 'line', 'pie', 'bar_line', 'scatter'}:
        kind = 'unknown'
    title = str(observation.get('title') or '未知')
    axis_title = str(observation.get('y_label') or '未知')
    axis_raw = observation.get('y_axis') or {}
    ticks = []
    for tick in axis_raw.get('ticks') or []:
        try:
            ticks.append({'value': float(tick['value']), 'coordinate': float(tick['y_ratio'])})
        except (ValueError, TypeError, KeyError):
            continue
    axis = {'value_axis': 'y', 'scale': axis_raw.get('scale') or 'unknown', 'ticks': ticks}
    rows, readings = [], []
    for index, row in enumerate(csv_rows):
        category = row['category'] or '未知'
        series = row['series'] or '单系列'
        value = float(row['value']) if row['value'] else None
        position = None
        if row['position_x_ratio'] and row['position_y_ratio']:
            position = {'x': float(row['position_x_ratio']), 'y': float(row['position_y_ratio'])}
        method = {'printed_label': 'printed', 'axis_position': 'estimated'}.get(row['value_source'], 'unknown')
        state = 'recognized' if row['review_status'] == 'ok' and value is not None else 'review'
        confidence = None  # CWH reports qualitative levels, not calibrated percentages.
        reason = row['note'] or ('读数待复核' if state == 'review' else '')
        if method == 'estimated':
            coordinates = [t['coordinate'] for t in ticks]
            y = float(row['position_y_ratio']) if row['position_y_ratio'] else None
            if y is None or len(coordinates) < 2 or not min(coordinates) <= y <= max(coordinates):
                value, state, method = None, 'review', 'unknown'
                reason = '；'.join(filter(None, [reason, '点位超出可确认的刻度范围，未外推']))
        rows.append({'index': index, 'chart_id': chart_id, 'chart_title': title, 'chart_type': kind,
                     'value_axis_title': axis_title, 'category': category, 'series': series,
                     'model_series': series, 'chart_value': value, 'value_source': method,
                     'unit': row['unit'], 'image_unit': row['unit'], 'position': position, 'axis': axis,
                     'confidence': confidence, 'status': state, 'reason': reason})
        readings.append({'chart_title': title, 'chart_type': kind, 'value_axis_title': axis_title,
                         'series': series, 'unit': row['unit']})
    return rows, readings, observation
