"""Read an already cropped chart using CWH's image observation and CV refinement."""
import csv
from .cwh_reader.config import AIConfig
import tempfile
from pathlib import Path
from PIL import Image

from . import ai, providers
from .cwh_reader import chart_reader
from .vlm_chart_reader import VLMChartReaderError, _model_failure


def read_crop(image_bytes, chart_id, provider_id=None):
    provider = providers.get_config(provider_id)
    key = providers.get_api_key(provider['id']) if provider else None
    if not provider or (not key and provider["id"] != "codex-session"):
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
        observation = ai.model_object(response.get('content') or '')
        config = (AIConfig("vlm", key, provider["base_url"], provider["model"], provider["id"])
                  if isinstance(observation, dict) and observation.get('chart_type') == 'scatter' else None)
        return read_observation(image_bytes, chart_id, observation, ai_config=config)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise VLMChartReaderError('invalid_response', '曹维宏读图结果解析失败：' + type(exc).__name__) from None


def read_observation(image_bytes, chart_id, observation, *, ai_config=None):
    """Materialize a crop-only model observation using the website's local CV and CSV pipeline."""
    chart_reader._validate_chart(observation)
    observation['panel_id'] = chart_id
    for point in observation['points']:
        point['panel_id'] = chart_id
    with tempfile.TemporaryDirectory(prefix='cwh-chart-') as temp:
        root = Path(temp)
        image_path = root / 'crop.png'
        image_path.write_bytes(image_bytes)
        with Image.open(image_path) as image:
            width, height = image.size
        if observation.get('chart_type') == 'scatter':
            chart_reader.refine_scatter_with_cv_and_som(image_path, observation, root, ai_config=ai_config)
        else:
            chart_reader.refine_bar_y_ratios_with_cv(image_path, observation)
        csv_path = root / 'chart.csv'
        chart_reader.chart_json_to_csv(observation, csv_path)
        with csv_path.open(encoding='utf-8-sig', newline='') as stream:
            csv_rows = list(csv.DictReader(stream))

    kind = str(observation.get('chart_type') or 'other')
    kind = {'grouped_bar': 'bar', 'stacked_bar': 'bar'}.get(kind, kind)
    if kind not in {'bar', 'line', 'pie', 'bar_line', 'scatter'}:
        kind = 'unknown'
    title = str(observation.get('title') or '未知')
    horizontal = chart_reader._horizontal_bar(observation)
    dimension = 'x' if horizontal else 'y'
    axis_title = str(observation.get(dimension + '_label') or '未知')
    axes = {}
    named = chart_reader._named_axes(observation, dimension)
    main = observation.get(dimension + '_axis') or {}
    for key, raw in (named or {str(main.get('axis_id') or 'main'): main}).items():
        ticks = []
        for tick in raw.get('ticks') or []:
            if not isinstance(tick, dict):
                continue
            coord = chart_reader.parse_ratio(tick.get(dimension + '_ratio'))
            value = chart_reader.parse_number(tick.get('value'))
            if coord is not None and 0 <= coord <= 1 and value is not None:
                ticks.append({'value': value, 'coordinate': coord})
        axes[key] = {'value_axis': dimension, 'scale': raw.get('scale') or 'unknown',
                     'ticks': ticks, 'axis_id': key, 'image_height': height, 'image_width': width,
                     'baseline_value': chart_reader.parse_number(raw.get('baseline_value'))}
    if not named:
        axes[''] = next(iter(axes.values()))
    rows, readings = [], []
    for index, row in enumerate(csv_rows):
        axis = axes.get(row.get('axis_id', ''), {'scale': 'unknown', 'value_axis': dimension, 'ticks': [],
                                                'axis_id': row.get('axis_id'), 'image_height': height,
                                                'baseline_value': None})
        ticks = axis['ticks']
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
            coordinate = chart_reader.parse_ratio(row['position_' + dimension + '_ratio'])
            raw_axis = named.get(row.get('axis_id', ''), main)
            verified = not horizontal and bool(coordinates) and chart_reader._within_verified_plot(
                observation['points'][index], raw_axis, coordinate, min(coordinates))
            if coordinate is None or len(coordinates) < 2 or not (min(coordinates) <= coordinate <= max(coordinates) or verified):
                value, state, method = None, 'review', 'unknown'
                reason = '；'.join(filter(None, [reason, '点位超出可确认的刻度范围，未外推']))
            elif (kind == 'bar' and value is not None and axis['scale'] == 'linear'
                  and observation['points'][index].get('cv_position_' + dimension + '_ratio') is not None):
                # Keep the numeric reading even if half a pixel already exceeds
                # the relative comparison tolerance for a bar near zero.
                first, last = min(ticks, key=lambda t: t['coordinate']), max(ticks, key=lambda t: t['coordinate'])
                pixels = (last['coordinate'] - first['coordinate']) * (width if horizontal else height)
                if pixels > 0 and .5 * abs(last['value']-first['value']) / pixels > .05 * abs(value):
                    state = 'review'
                    reason = '；'.join(filter(None, [reason, '半像素对应的读数误差超过估读值的 5%']))
        value_title = (named.get(row.get('axis_id'), {}).get('label') or row.get('axis_id') or axis_title) if horizontal else axis_title
        rows.append({'index': index, 'chart_id': chart_id, 'chart_title': title, 'chart_type': kind,
                     'value_axis_title': value_title, 'category': category, 'series': series,
                     'model_series': series, 'chart_value': value, 'value_source': method,
                     'unit': row['unit'], 'image_unit': row['unit'], 'position': position, 'axis': axis,
                     'confidence': confidence, 'confidence_level': row.get('confidence'), 'status': state, 'reason': reason})
        readings.append({'chart_title': title, 'chart_type': kind, 'value_axis_title': value_title,
                         'series': series, 'unit': row['unit']})
    return rows, readings, observation
