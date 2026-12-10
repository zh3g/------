"""位置候选统计，源数据与图像分块保持独立。"""

import math
import csv
import io
import json
import logging
import re

import numpy as np
import cv2
from flask import has_request_context, request
from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from . import ai, providers
from .vlm_chart_reader import _safe_image_png
from .workbook_candidates import _mask_numeric_text, masked_preview_rows, sheet_dimensions


class ModelJSONError(ValueError):
    """The model replied, but its output was not a usable JSON object."""


def _model_json(prompt, image=None, provider_id=None, *, json_mode=False):
    if provider_id is None and has_request_context():
        provider_id = request.form.get('provider_id')
    provider = providers.get_config(provider_id)
    if not provider:
        raise ValueError('视觉模型尚未配置')
    key = providers.get_api_key(provider['id'])
    if not key and provider['id'] != 'codex-session':
        raise ValueError('视觉模型尚未配置 API Key')
    content = [{'type': 'text', 'text': prompt}]
    if image is not None:
        content.append(ai.image_part(_safe_image_png(image)))
    messages = [{'role': 'user', 'content': content}]
    # A vision request plus strict response_format makes some gateways spend the
    # whole output budget on hidden reasoning and return empty content with
    # finish_reason=length. For image requests, rely on the prompt's JSON
    # contract and local decoding; only text-only calls may use JSON mode.
    use_json_mode = json_mode and image is None
    messages = [{'role': 'user', 'content': content}]
    # Complex line panels can list several series with up to dozens of points;
    # 2500 tokens can end with finish_reason=length and empty content.
    budget = 5000 if image is not None else 4000
    response = (ai.structure_chat(provider, key, messages, max_tokens=budget) if use_json_mode
                else ai.chat(provider, key, messages, max_tokens=budget, compact=True))
    if not response.get('ok') or response.get('finish_reason') in {'length', 'refusal', 'content_filter'}:
        raise ValueError('模型未能生成完整规则，请检查模型配置后重试')
    text = response.get('content', '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.IGNORECASE)
    try:
        data = ai.model_object(text)
    except (ValueError, TypeError):
        raise ModelJSONError('模型返回的规则不是有效 JSON') from None
    if not isinstance(data, dict):
        raise ModelJSONError('模型返回的规则不是 JSON 对象')
    return data


def propose_image_rules(image_bytes, provider_id=None):
    """只向视觉模型提供裁剪图，源表不会用于识图。"""
    prompt = ('仅根据图片识别单张散点图的绘图区和线性坐标轴。'
              '返回严格JSON：{"plot_box":[左,上,右,下],"x_ticks":[{"pixel":像素,"value":数值}],'
              '"y_ticks":[{"pixel":像素,"value":数值}],"x_title":"横轴标题",'
              '"y_title":"纵轴标题","scale":"linear","reason":"依据"}。'
              'plot_box和pixel均使用输入图片像素坐标，左上角为0,0，右下边界不包含。'
              '每轴至少返回两个清晰可见的刻度及其位置。图像不是线性散点图或刻度不清时返回 {"error":"原因"}。'
              '不要猜测文字或数字，不要使用外部数据。')
    result = _model_json(prompt, image_bytes, provider_id=provider_id)
    if result.get('error'):
        raise ValueError('模型无法确定散点图规则：' + str(result['error'])[:200])
    if result.get('scale') != 'linear':
        raise ValueError('当前只支持坐标轴为线性的散点图')
    return refine_image_rules(image_bytes, result)


def refine_image_rules(image_bytes, rules):
    """在模型提供刻度值后，用坐标轴线及 OCR 重新定位；无法校验时保留模型结果。"""
    from .chart_upload import _ocr_boxes
    image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('图像无法读取')
    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    dark = (gray < 110).astype(np.uint8)
    horizontal = cv2.morphologyEx(dark, cv2.MORPH_OPEN,
                                  cv2.getStructuringElement(cv2.MORPH_RECT, (max(12, width // 4), 1)))
    vertical = cv2.morphologyEx(dark, cv2.MORPH_OPEN,
                                cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(12, height // 4))))
    h_contours, _ = cv2.findContours(horizontal, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    v_contours, _ = cv2.findContours(vertical, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    h_lines = [cv2.boundingRect(c) for c in h_contours]
    v_lines = [cv2.boundingRect(c) for c in v_contours]
    intersections = []
    for hx, hy, hw, hh in h_lines:
        for vx, vy, vw, vh in v_lines:
            x, y = vx + vw // 2, hy + hh // 2
            if abs(x - hx) <= 5 and abs(y - (vy + vh - 1)) <= 5 and hw >= width // 4 and vh >= height // 4:
                intersections.append((hw * vh, x, y, hx, hy, hw, vy))
    if not intersections:
        return {**rules, 'position_check': '坐标轴定位不确定，请核对图上红框和刻度'}
    _, x_axis, y_axis, hx, _, hw, top = max(intersections)

    def read_ticks(crop, scale, offset_x, offset_y, axis):
        if crop.size == 0:
            return []
        enlarged = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        expected = [float(t['value']) for t in rules.get(axis + '_ticks', [])]
        found = []
        for text in _ocr_boxes(enlarged):
            if axis == 'y' and not (text['cx'] / scale + offset_x < x_axis and text['cy'] / scale + offset_y <= y_axis):
                continue
            cleaned = text['text'].strip().replace('−', '-').replace('–', '-')
            try:
                value = float(cleaned)
            except ValueError:
                continue
            if not any(abs(value - item) < 1e-6 for item in expected):
                continue
            coordinate = text['cx'] / scale + offset_x if axis == 'x' else text['cy'] / scale + offset_y
            found.append({'pixel': round(coordinate, 2), 'value': value})
        return found

    try:
        x_ticks = read_ticks(image[y_axis + 2:min(height, y_axis + max(16, round(height * .12))), :], 5, 0, y_axis + 2, 'x')
        y_ticks = read_ticks(image, 2, 0, 0, 'y')
    except Exception:
        return {**rules, 'position_check': '坐标刻度自动核验失败，请核对图上红框和刻度'}
    if len({t['value'] for t in x_ticks}) < 2 or len({t['value'] for t in y_ticks}) < 2:
        return {**rules, 'position_check': '清晰刻度不足，请核对图上红框和刻度'}
    return {**rules, 'plot_box': [max(0, x_axis), max(0, top),
                                  min(width, hx + hw), min(height, y_axis + 1)],
            'x_ticks': x_ticks, 'y_ticks': y_ticks,
            'position_check': '已用图像中的坐标轴和刻度文字辅助定位，请核对红框和刻度'}


def workbook_preview(blob):
    try:
        workbook = load_workbook(io.BytesIO(blob), read_only=True, data_only=False)
    except Exception:
        raise ValueError('Excel 无法读取') from None
    sheets = []
    try:
        for sheet in workbook.worksheets[:30]:
            row_count, column_count = sheet_dimensions(sheet)
            preview = []
            figure_labels = []
            for row_number, row in enumerate(sheet.iter_rows(min_row=1, max_row=min(row_count, 50),
                                                              max_col=min(column_count, 60)), start=1):
                cells = []
                for cell in row:
                    value = cell.value
                    if value is None:
                        continue
                    if isinstance(value, str) and re.fullmatch(r'\s*fig(?:ure)?\.?\s*\d+\s*[a-z]\s*', value, re.I):
                        figure_labels.append({'cell': cell.coordinate, 'label': value.strip()})
                    if row_number > 8:
                        continue
                    if isinstance(value, str) and value.startswith('='):
                        shown = '<formula>'
                    elif isinstance(value, (int, float)) and not isinstance(value, bool):
                        shown = '<numeric>'
                    elif re.fullmatch(r'\s*(?:fig(?:ure)?\.?\s*\d+[a-z]?|\d+(?:\.\d+)?\s*MOI|[*×x]?\s*10\s*\^\s*[-+]?\d+)\s*', str(value), re.I):
                        # Figure identifiers, group labels and unit multipliers are
                        # structural metadata, not numerical reference results.
                        shown = str(value).strip()
                    else:
                        shown = _mask_numeric_text(str(value))
                    cells.append({'cell': cell.coordinate, 'text': shown})
                if cells:
                    preview.append({'row': row_number, 'cells': cells})
            sheets.append({'sheet': sheet.title, 'max_row': row_count,
                           'max_column': column_count, 'preview': preview,
                           'figure_labels': figure_labels})
    finally:
        workbook.close()
    return sheets


def _masked_sheets(blob):
    return [{**s, 'preview': masked_preview_rows(s['preview'])} for s in workbook_preview(blob)]


def recommend_panel(image_bytes, blob, candidates, provider_id=None):
    context = {'sheets': _masked_sheets(blob),
               'panels': [{'id': item['id'], 'label': item.get('label'), 'box': item['box'],
                           'chart_types': item.get('chart_types')} for item in candidates]}
    prompt = ('参考图片中各子图的标题、坐标轴、标签和遮蔽数值的工作表预览，尽可能列出所有有结构证据的子图与Excel工作表关系。'
              '只输出JSON {"panel_id":"默认推荐的候选id或null","reason":"总体证据",'
              '"matches":[{"panel_id":"候选id","sheet":"实际工作表名称","range":"推荐区域或空",'
              '"reason":"图表和表头依据","confidence":"高或中"}]}。同一子图可有多个候选工作表。'
              'figure_labels 是 Python 在表中发现的图号标签和单元格，不是数据值；将图中文字编号与标签匹配，'
              '逐个子图查找所有有依据的候选，并在无法判断具体边界时将 range 留空。'
              '没有证据的不要猜，不输出表格数值。简洁输出，避免重复。\n' + json.dumps(context, ensure_ascii=False))
    def request_recommendation(text):
        for attempt in range(2):
            retry_hint = ('\n上次回答无法解析。请只返回一个完整、符合 JSON 标准的对象，'
                          '字符串使用双引号，不要输出注释、Markdown 或额外文字。') if attempt else ''
            try:
                if provider_id is None:
                    return _model_json(text + retry_hint, image_bytes, json_mode=True)
                return _model_json(text + retry_hint, image_bytes, provider_id=provider_id, json_mode=True)
            except ModelJSONError:
                if attempt:
                    raise ModelJSONError('AI 连续两次返回无效的推荐格式，请点击重新推荐') from None

    result = request_recommendation(prompt)
    valid_ids = {item['id'] for item in candidates}
    if result.get('panel_id') not in valid_ids:
        result['panel_id'] = None
    valid_sheets = {item['sheet'] for item in context['sheets']}
    matches=[]
    for item in result.get('matches',[]) if isinstance(result.get('matches'),list) else []:
        if not isinstance(item,dict) or item.get('panel_id') not in valid_ids or item.get('sheet') not in valid_sheets:
            continue
        matches.append({'panel_id':item['panel_id'],'sheet':item['sheet'],
                        'range':str(item.get('range') or '')[:80], 'reason':str(item.get('reason') or '')[:300],
                        'confidence':item.get('confidence') if item.get('confidence') in ('高','中','低') else '未评估'})
        if len(matches)>=100: break
    # A valid response can still mention only one panel despite explicit figure
    # labels for others. Ask the model once about the omitted labels rather than
    # presenting guessed programmatic matches as AI recommendations.
    figure_letters = set()
    for sheet in context['sheets']:
        for entry in sheet.get('figure_labels', []):
            label_match = re.fullmatch(r'\s*fig(?:ure)?\.?\s*\d+\s*([a-z])\s*', entry['label'], re.I)
            if label_match:
                figure_letters.add(label_match.group(1).casefold())
    missing = [item for item in candidates
               if str(item.get('label') or '').strip().casefold() in figure_letters
               and item['id'] not in {match['panel_id'] for match in matches}]
    if matches and missing:
        ids = ', '.join(item['id'] for item in missing)
        extra_prompt = (prompt + '\n上次已返回部分子图。请单独检查这些尚未返回的候选：' + ids +
                        '；仅在图与工作表结构有依据时返回它们的匹配，没有依据则跳过。')
        try:
            extra = request_recommendation(extra_prompt)
            missing_ids = {item['id'] for item in missing}
            for item in extra.get('matches', []) if isinstance(extra.get('matches'), list) else []:
                if not isinstance(item, dict) or item.get('panel_id') not in missing_ids or item.get('sheet') not in valid_sheets:
                    continue
                matches.append({'panel_id': item['panel_id'], 'sheet': item['sheet'],
                                'range': str(item.get('range') or '')[:80], 'reason': str(item.get('reason') or '')[:300],
                                'confidence': item.get('confidence') if item.get('confidence') in ('高','中','低') else '未评估'})
                if len(matches) >= 100:
                    break
        except (ValueError, TypeError, KeyError):
            logging.getLogger(__name__).warning('Could not complete omitted panel recommendations', exc_info=True)
    if result['panel_id'] is None and matches:
        result['panel_id']=matches[0]['panel_id']
    return {'panel_id': result['panel_id'], 'reason': str(result.get('reason') or '')[:300], 'matches':matches}


def propose_source_rules(blob, chart_rules, provider_id=None, selected_sheet=None):
    context = {'x_title': chart_rules.get('x_title'), 'y_title': chart_rules.get('y_title'), 'sheets': _masked_sheets(blob)}
    if selected_sheet:
        context['sheets'] = [sheet for sheet in context['sheets'] if sheet['sheet'] == selected_sheet]
        if not context['sheets']:
            raise ValueError('所选工作表不存在或无法预览')
    prompt = ('根据图表的坐标轴标题和已遮蔽数值的工作簿预览，推荐最可能的源数据位置。'
              '只返回严格JSON：{"sheet":"工作表名","header_row":1,"start_row":2,'
              '"end_row":100,"name_col":"A","x_col":"C","y_col":"G",'
              '"y_transform":"direct 或 neg_log10","reason":"依据"}。'
              '如果纵轴明确为-log10(padj)且表中是padj，使用neg_log10；否则仅明确直接数值时使用direct。'
              '列必须是Excel字母，行号是1起始；只能输出结构坐标，不可输出表内数据。'
              '无法可靠判断时返回 {"error":"原因"}。\n' + json.dumps(context, ensure_ascii=False))
    result = _model_json(prompt, provider_id=provider_id)
    if result.get('error'):
        raise ValueError('模型无法确定源表规则：' + str(result['error'])[:200])
    if selected_sheet and result.get('sheet') != selected_sheet:
        raise ValueError('AI 未能在所选工作表中确定规则')
    return result


def extract_source(blob, rule):
    """根据模型提供的工作表与列位置读取原始单元格。"""
    try:
        workbook = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    except Exception:
        raise ValueError('Excel 无法读取') from None
    try:
        sheet = workbook[rule['sheet']]
        row_count, column_count = sheet_dimensions(sheet)
        start, end = int(rule['start_row']), int(rule['end_row'])
        if not (1 <= start <= end <= row_count and end - start < 100000):
            raise ValueError('源表行范围无效')
        columns = [column_index_from_string(str(rule[key]).upper()) for key in ('name_col', 'x_col', 'y_col')]
        if max(columns) > column_count or min(columns) < 1:
            raise ValueError('源表列范围无效')
        transform = rule['y_transform']
        if transform not in ('direct', 'neg_log10'):
            raise ValueError('源表换算方式无效')
        rows = []
        for row_number, row in enumerate(sheet.iter_rows(min_row=start, max_row=end, max_col=max(columns)), start=start):
            name, x, y = [row[index - 1].value for index in columns]
            try:
                if isinstance(x, bool) or isinstance(y, bool):
                    raise ValueError
                x, y = float(x), float(y)
                if not (math.isfinite(x) and math.isfinite(y)) or (transform == 'neg_log10' and not 0 < y <= 1):
                    raise ValueError
                if transform == 'neg_log10':
                    y = -math.log10(y)
                status = '可用' if name is not None and str(name).strip() else '待复核'
            except (ValueError, TypeError):
                x, y, status = None, None, '待复核'
            rows.append({'name': str(name or ''), 'x': x, 'y': y, 'status': status,
                         'sheet': sheet.title, 'x_cell': f'{get_column_letter(columns[1])}{row_number}',
                         'y_cell': f'{get_column_letter(columns[2])}{row_number}'})
        return rows
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('源表规则无效或工作表不存在：' + str(exc)) from None
    finally:
        workbook.close()


def as_csv(rows, fields):
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def extract_regions(image, plot_box, axes, box_size, minimum_area=5, text_boxes=None):
    """依据图像和刻度规则切分有颜色的散点区域。像素坐标以输入图左上角为原点。"""
    height, width = image.shape[:2]
    x0, y0, x1, y1 = map(int, plot_box)
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height and box_size >= 1):
        raise ValueError('绘图区或方框大小无效')
    transforms = []
    for axis_index, ticks in enumerate(axes):
        if len(ticks) < 2:
            raise ValueError('每个轴至少需要两个刻度')
        pixels = [float(t['pixel']) for t in ticks]
        values = [float(t['value']) for t in ticks]
        axis_limit = width if axis_index == 0 else height
        if (not all(math.isfinite(v) for v in pixels + values) or len(set(pixels)) < 2
                or len(set(values)) < 2 or any(p < 0 or p > axis_limit for p in pixels)):
            raise ValueError('刻度无效')
        transform = np.polyfit(pixels, values, 1)
        if len(ticks) > 2:
            errors = np.abs(np.polyval(transform, pixels) - values)
            if max(errors) > 0.1 * (max(values) - min(values)):
                raise ValueError('刻度位置与数值不一致，请检查图像规则')
        transforms.append(transform)
    hsv = cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    # Segment visible ink relative to the dominant plot background. Neutral
    # strokes need a separate mask because hue is undefined at low saturation.
    hue, saturation, brightness = cv2.split(hsv)
    crop = image[y0:y1, x0:x1]
    background_bgr = np.median(crop[::4, ::4], axis=(0, 1)).astype(int)
    lower = tuple(map(int, np.maximum(background_bgr - 24, 0)))
    upper = tuple(map(int, np.minimum(background_bgr + 24, 255)))
    ink = cv2.inRange(crop, lower, upper) == 0
    background = float(np.median(brightness))
    neutral = (saturation < 40) & (np.abs(brightness.astype(float) - background) > 28)
    neutral = neutral.astype(np.uint8) * 255
    # Remove OCR-confirmed text from the neutral ink mask only. Colored markers
    # remain available even when an annotation is close to a data point.
    for text in text_boxes or []:
        if float(text.get('conf', 0)) < 0.5 or not str(text.get('text', '')).strip():
            continue
        left = max(0, int(math.floor(text['x0'])) - x0 - 1)
        right = min(x1 - x0, int(math.ceil(text['x1'])) - x0 + 2)
        top = max(0, int(math.floor(text['y0'])) - y0 - 1)
        bottom = min(y1 - y0, int(math.ceil(text['y1'])) - y0 + 2)
        if left < right and top < bottom:
            neutral[top:bottom, left:right] = 0
    for kernel in ((max(12, (x1-x0)//4), 1), (1, max(12, (y1-y0)//4))):
        lines = cv2.morphologyEx(neutral, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, kernel))
        neutral = cv2.subtract(neutral, lines)
    masks = [('灰黑色', neutral)]
    for color, lo, hi in [('红色', 0, 10), ('橙色', 11, 22), ('黄色', 23, 37),
                          ('绿色', 38, 89), ('蓝色', 90, 135), ('紫色', 136, 169)]:
        selected = (hue >= lo) & (hue <= hi)
        if color == '红色':
            selected |= hue >= 170
        masks.append((color, (selected & ink & (saturation >= 40) & (brightness >= 30)).astype(np.uint8) * 255))
    regions = []
    for color, mask in masks:
        count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        for component in range(1, count):
            sx, sy, w, h, area = map(int, stats[component])
            if area < minimum_area:
                continue
            for top in range(sy, sy + h, box_size):
                for left in range(sx, sx + w, box_size):
                    part = (labels[top:min(top + box_size, sy + h),
                                   left:min(left + box_size, sx + w)] == component).astype(np.uint8)
                    if not part.any():
                        continue
                    pieces, component_labels, _, _ = cv2.connectedComponentsWithStats(part, 8)
                    for piece in range(1, pieces):
                        py, px = np.where(component_labels == piece)
                        px, py = px + left + x0, py + top + y0
                        xl, xr = int(px.min()), int(px.max())
                        yt, yb = int(py.min()), int(py.max())
                        x_bounds = sorted(float(np.polyval(transforms[0], p)) for p in (xl, xr))
                        y_bounds = sorted(float(np.polyval(transforms[1], p)) for p in (yt, yb))
                        regions.append({'id': len(regions) + 1, 'color': color,
                                        'pixel_box': [xl, yt, xr, yb],
                                        'xmin': x_bounds[0], 'xmax': x_bounds[1],
                                        'ymin': y_bounds[0], 'ymax': y_bounds[1],
                                        'component': f'{color}_{component}'})
    return regions, [abs(float(axis[0])) for axis in transforms]


def compare_regions(regions, source_rows, tolerance_x, tolerance_y):
    """按坐标比较所有源数据与区域，返回双向覆盖统计。"""
    if not all(math.isfinite(t) and t >= 0 for t in (tolerance_x, tolerance_y)):
        raise ValueError('坐标容差必须是非负有限数值')
    valid_rows = []
    invalid_rows = []
    for row in source_rows:
        try:
            x, y = float(row['x']), float(row['y'])
            if row.get('status', '可用') != '可用' or not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError
            valid_rows.append((row, x, y))
        except (KeyError, TypeError, ValueError):
            invalid_rows.append(row)
    x_values = np.array([item[1] for item in valid_rows])
    y_values = np.array([item[2] for item in valid_rows])
    source_hits = np.zeros(len(valid_rows), dtype=int)
    region_results = []
    for region in regions:
        xmin, xmax, ymin, ymax = (float(region[key]) for key in ('xmin', 'xmax', 'ymin', 'ymax'))
        if not all(math.isfinite(n) for n in (xmin, xmax, ymin, ymax)) or xmin > xmax or ymin > ymax:
            raise ValueError('图表区域坐标无效')
        matched = np.flatnonzero((x_values >= xmin - tolerance_x) & (x_values <= xmax + tolerance_x)
                                 & (y_values >= ymin - tolerance_y) & (y_values <= ymax + tolerance_y))
        source_hits[matched] += 1
        region_results.append({**region, 'candidate_count': len(matched),
                               'source_indices': matched.tolist()})
    found = int(np.count_nonzero(source_hits))
    matched_regions = sum(item['candidate_count'] > 0 for item in region_results)
    return {
        'source_count': len(valid_rows), 'source_unusable_count': len(invalid_rows),
        'source_covered_count': found,
        'source_coverage': found / len(valid_rows) if valid_rows else None,
        'region_count': len(regions), 'matched_region_count': matched_regions,
        'unmatched_region_count': len(regions) - matched_regions,
        'region_match_rate': matched_regions / len(regions) if regions else None,
        'regions': region_results, 'source_candidate_counts': source_hits.tolist(),
        'valid_sources': [row for row, _, _ in valid_rows], 'invalid_sources': invalid_rows,
    }


def weighted_rates(results, weights=(0.4, 0.3, 0.3)):
    if len(results) != len(weights) or not math.isclose(sum(weights), 1.0):
        raise ValueError('权重数量或总和无效')
    result = {}
    for key in ('source_coverage', 'region_match_rate'):
        values = [item[key] for item in results]
        result[key] = (sum(value * weight for value, weight in zip(values, weights))
                       if all(value is not None for value in values) else None)
    return result
