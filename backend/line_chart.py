"""Line-chart pipeline: VLM proposes structure, Python reads pixels and XLSX separately."""
from __future__ import annotations

import base64
import csv
import io
import json
import math
import re
from itertools import combinations
from decimal import Decimal, InvalidOperation
from statistics import mean

import cv2
import numpy as np
from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from .scatter_coverage import ModelJSONError, _model_json
from .workbook_candidates import _mask_numeric_text
from .chart_upload import _compare_rows

CSV_FIELDS = ['子图','图表类型','横轴名称','横轴值','横轴单位','系列','数值','数值单位','来源','来源位置','处理方式']


def _category(value):
    text=str(value).strip()
    try:
        number=Decimal(text)
        if number.is_finite(): return format(number.normalize(),'f')
    except InvalidOperation:
        pass
    return text


def _decode(blob):
    image = cv2.imdecode(np.frombuffer(blob, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.shape[0] * image.shape[1] > 25_000_000:
        raise ValueError('图片无效或尺寸过大')
    return image


def image_rules(blob):
    """Only the image is provided to the VLM. Never accept workbook contents here."""
    image = _decode(blob)
    height, width = image.shape[:2]
    prompt = (f'仅分析这张折线子图，不要使用表格或外部数据。图片像素宽{width}高{height}，左上角为0,0。'
        '识别绘图区、图例与轴刻度，只返回严格JSON，示例：'
        '{"plot_box":[左,上,右,下],"x_title":"横轴名","x_unit":"h",'
        '"x_ticks":[{"value":"横轴刻度1","pixel":185},{"value":"横轴刻度2","pixel":289}],'
        '"x_discontinuous":true,"y_title":"纵轴名","y_unit":"实际轴单位",'
        '"y_scale":"linear","y_ticks":[{"value":0,"pixel":366},{"value":50,"pixel":108}],'
        '"series":[{"name":"图中系列名","color_rgb":[0,0,255],"marker":"hollow_circle","point_x_values":["实际点横坐标1","实际点横坐标2"],"point_y_ranges":{"实际点横坐标1":[100,160],"实际点横坐标2":[80,140]},"shared_x_values":[],"possible_shared_x_values":[]}]}。'
        'x_ticks记录全部横轴可见刻度及像素位置，刻度不一定是数据点。'
        '逐条系列观察折线上全部实际可见的点标记，point_x_values只列出该系列确实有点标记的横轴值；'
        '不能只选择方便识别的点，不能省略中间点、首末点、重叠点或本系列较早结束的后续空位。'
        '不能把没有点的刻度、断轴刻度、仅有连线经过的位置当成数据点。每条系列单独列出自己的point_x_values，数量可不同。'
        '点可以位于有刻度或相邻刻度之间；连续线性轴上根据刻度判断点的横轴值，不要把中间点写成刻度。不要从Excel推断或虚构点。'
        '图中有断轴要标记，不能跨断轴插值。'
        'y_ticks必须来自实际可见刻度且pixel为画布y坐标；保留单位倍率。'
        'series列出图中全部系列，颜色用0到255的RGB，marker只能是 hollow_circle、filled_circle、hollow_square、filled_square、hollow_triangle、filled_triangle；'
        '颜色相近时也须逐条给出各自的实际RGB与形状，不要把不同系列合并。'
        'point_y_ranges 按每个横轴值给出该系列点在裁剪图片中可能出现的宽松纵向像素范围 [上,下]，范围只用于缩小搜索而不作为最终点坐标；考虑误差棒、重叠和模型偏差，宁可宽松，无法确定时省略该位置。'
        '纵轴标题包含 % 或百分比时 y_unit 必须为 %；横轴 hr、hours 表示 h。'
        '逐条独立检查每一个时间位置是否有该系列自己的点标记，其他系列有点或横轴有刻度都不能作为本系列有点的证据；特别检查各系列开始、结束和中间是否缺点。'
        'shared_x_values只列出该系列与其他系列确实汇聚到同一个可见标记的位置；同组每个系列都必须列出此位置。横轴相同但纵向不同绝不算重叠。共用点也必须提供point_y_ranges。'
        '如果可能重合但无法确定，在每个相关系列的possible_shared_x_values列出位置，供用户确认；不要把不确定项放进shared_x_values。'
        '每条线各自列出实际点横坐标，图上无法确定的不要猜。'
        '不要输出数据点坐标或从表格推断数值。不确定时返回 {"error":"原因"}。')
    # Image + strict response_format can trigger a long hidden-reasoning turn on
    # some OpenAI-compatible gateways and return finish_reason=length with empty
    # content. The prompt already requires JSON, so keep visual requests in the
    # ordinary chat mode and validate/retry locally instead.
    feedback = ''
    for attempt in range(3):
        try:
            rule = _model_json(prompt + feedback, blob)
        except ModelJSONError:
            if attempt == 2:
                raise
            feedback = '\n上次回答不是有效JSON。请返回一个完整JSON对象，不要输出Markdown或解释。'
            continue
        if rule.get('error'):
            raise ValueError('AI无法确定图片规则：' + str(rule['error'])[:200])
        break
    if re.search(r'%|百分比|percent', str(rule.get('y_title') or ''), re.I):
        rule['y_unit'] = '%'
    if any('point_x_values' not in series for series in rule.get('series', [])):
        raise ValueError('图片规则缺少各系列实际点位置，请重新识图')
    rule = validate_image_rule(rule, width, height)
    return calibrate_axes(image, rule)


def _runs(indices):
    groups=[]
    for value in indices:
        value=int(value)
        if not groups or value>groups[-1][-1]+1: groups.append([value])
        else: groups[-1].append(value)
    return [(g[0]+g[-1])/2 for g in groups if len(g)<=10]


def _align_ticks(ticks, candidates, span, piecewise=False):
    """Match visible tick strokes to model labels.

    A continuous axis is corrected with one affine fit. A discontinuous x axis
    is a sequence of piecewise scales, so an affine fit across a break is
    invalid; in that case labels remain in order and the detected strokes are
    selected by relative position. The model pixel is never used as final.
    """
    ordered=sorted(ticks,key=lambda t:float(t['pixel']))
    targets=np.array([float(t['pixel']) for t in ordered])
    candidates=sorted(candidates)
    if len(ordered)<2 or len(candidates)<len(ordered) or len(candidates)>18:
        raise ValueError('图片刻度线不足或过多，无法校准')
    fits=[]
    for choice in combinations(candidates,len(ordered)):
        actual=np.array(choice)
        slope,offset=np.polyfit(targets,actual,1)
        if not 0.7<=slope<=1.3 or abs(offset)>span*0.3: continue
        error=float(np.max(np.abs(actual-(slope*targets+offset))))
        if error>max(2.5,span*0.012): continue
        score=error+abs(offset)*0.01+abs(slope-1)*3
        fits.append((score,error,choice,'affine'))
    if not fits and piecewise:
        target_span=max(targets[-1]-targets[0],1e-9)
        rank_targets=(targets-targets[0])/target_span
        for choice in combinations(candidates,len(ordered)):
            actual=np.array(choice,dtype=float)
            cand_span=max(actual[-1]-actual[0],1e-9)
            rank_candidates=(actual-actual[0])/cand_span
            error=float(np.max(np.abs(rank_candidates-rank_targets)))
            if error>0.22: continue
            score=error
            fits.append((score,error,choice,'piecewise_order'))
    if not fits:
        raise ValueError('无法将图中刻度线与AI识别的标签可靠对齐')
    fits.sort(key=lambda x:x[0])
    if len(fits)>1 and abs(fits[1][0]-fits[0][0])<0.2 and fits[1][2]!=fits[0][2]:
        raise ValueError('刻度线存在多个可能对应，无法自动确认')
    return [{**tick,'pixel':round(float(pixel),2),'model_pixel':tick['pixel'],
             'alignment':fits[0][3]} for tick,pixel in zip(ordered,fits[0][2])]


def _linear_axis_mapping(ticks):
    points = [(float(t['pixel']), float(t['value'])) for t in ticks]
    p0, v0 = min(points)
    p1, v1 = max(points)
    if not math.isfinite(p1-p0) or abs(p1-p0) < 1e-9 or v0 == v1:
        raise ValueError('纵轴刻度无法用于搜索范围换算')
    return (v1-v0)/(p1-p0), v0-(v1-v0)/(p1-p0)*p0


def _repair_range_order(series):
    """Normalize each AI window to top/bottom; do not alter its extent.

    A model can return [lower, upper] for a visually low point. Sorting is a
    representation repair (both endpoints are unchanged), not a data guess.
    """
    ranges = series.get('point_y_ranges')
    if not isinstance(ranges, dict):
        return
    for key, area in list(ranges.items()):
        if isinstance(area, list) and len(area) == 2:
            low, high = sorted((float(area[0]), float(area[1])))
            ranges[key] = [low, high]


def _calibrate_point_y_ranges(rule, old_ticks, new_ticks):
    """Transform AI pixel search windows using both independently calibrated axes.

    Windows are never copied unchanged after calibration. A non-finite transform or
    a missing point key is an error; silently searching a stale window can read a
    different series and is less safe than asking for a fresh image rule.
    """
    old_slope, old_intercept = _linear_axis_mapping(old_ticks)
    new_slope, new_intercept = _linear_axis_mapping(new_ticks)
    if not all(math.isfinite(v) and abs(v) > 1e-12 for v in (old_slope, new_slope)):
        raise ValueError('坐标轴校准后无法可靠转换点的搜索范围')
    for series in rule['series']:
        ranges = series.get('point_y_ranges', {})
        if not isinstance(ranges, dict):
            raise ValueError('点的纵向搜索范围无效')
        _repair_range_order(series)
        if not ranges:
            # The AI is allowed to omit an uncertain window. Python then searches
            # the full calibrated plot rather than reusing any stale coordinates.
            series['point_y_ranges'] = {}
            series['point_y_ranges_coordinate_space'] = 'not_applicable_full_calibrated_plot'
            continue
        transformed = {}
        for value, area in ranges.items():
            if not isinstance(area, list) or len(area) != 2:
                raise ValueError('点的纵向搜索范围无效')
            values = []
            for pixel in area:
                model_value = old_slope*float(pixel)+old_intercept
                calibrated_pixel = (model_value-new_intercept)/new_slope
                if not math.isfinite(calibrated_pixel):
                    raise ValueError('坐标轴校准后搜索范围不是有限数值')
                values.append(calibrated_pixel)
            top, bottom = sorted(values)
            if not math.isfinite(top+bottom) or bottom-top < 1 or bottom < 0 or top >= rule['plot_box'][3]+9:
                raise ValueError('坐标轴校准后搜索范围无效，不能使用原像素范围')
            transformed[_category(value)] = [max(0.0, top), min(float(rule['plot_box'][3]+8), bottom)]
        series['point_y_ranges'] = transformed
        series['point_y_ranges_coordinate_space'] = 'calibrated_crop_pixels'
        series['point_y_ranges_transform'] = {
            'from': 'AI crop pixels', 'to': 'Python calibrated crop pixels',
            'old_value_per_pixel': old_slope, 'new_value_per_pixel': new_slope,
            'old_intercept': old_intercept, 'new_intercept': new_intercept,
        }


def calibrate_axes(image, rule):
    """Refine visual-model axis guesses against dark axis and tick pixels."""
    h,w=image.shape[:2]; box=rule['plot_box']; gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    dark=(gray<100).astype(np.uint8)
    horizontal=cv2.morphologyEx(dark,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(max(20,int(w*.15)),1)))
    vertical=cv2.morphologyEx(dark,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(1,max(20,int(h*.15)))))
    hs=[cv2.boundingRect(c) for c in cv2.findContours(horizontal,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0]]
    vs=[cv2.boundingRect(c) for c in cv2.findContours(vertical,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0]]
    choices=[]
    # A plotted marker can cover the axis intersection. Scale the allowed gap
    # with the image, but keep it bounded so unrelated lines are not paired.
    axis_gap=max(8,min(24,round(min(w,h)*0.04)))
    for vx,vy,vw,vh in vs:
        axis_x=vx+vw/2
        if abs(axis_x-box[0])>w*.18: continue
        for hx,hy,hw,hh in hs:
            axis_y=hy+hh/2
            if abs(axis_y-box[3])>h*.18 or not vy<=axis_y<=vy+vh+axis_gap: continue
            if hx+hw<=axis_x or hx-axis_x>w*.15: continue
            choices.append((abs(axis_x-box[0])+abs(axis_y-box[3]),axis_x,axis_y,hx+hw,vy))
    if not choices: raise ValueError('无法在图片中可靠定位坐标轴')
    _,axis_x,axis_y,right,top=min(choices)
    ax=int(round(axis_x)); ay=int(round(axis_y))
    x_counts=dark[min(h,ay+3):min(h,ay+14)].sum(axis=0)
    x_candidates=[p for p in _runs(np.flatnonzero(x_counts>=5)) if ax-4<=p<=min(w-1,max(right,box[2])+15)]
    y_counts=dark[:,max(0,ax-12):max(0,ax-3)].sum(axis=1)
    y_candidates=[p for p in _runs(np.flatnonzero(y_counts>=5)) if max(0,top-8)<=p<=min(h-1,ay+5)]
    xticks=_align_ticks(rule['x_ticks'],x_candidates,w,piecewise=bool(rule.get('x_discontinuous')))
    yticks=_align_ticks(rule['y_ticks'],y_candidates,h)
    refined={**rule,'model_plot_box':box,'plot_box':[max(0,ax),max(0,int(top)),min(w-1,max(int(right),int(max(t['pixel'] for t in xticks))+4)),min(h-1,ay)],
             'x_ticks':xticks,'y_ticks':yticks,'position_check':'Python依据图中轴线和刻度线校准像素位置'}
    _calibrate_point_y_ranges(refined, rule['y_ticks'], yticks)
    return validate_image_rule(refined,w,h)


def _point_x_pixel(value, ticks, discontinuous):
    key = _category(value)
    for tick in ticks:
        if _category(tick['value']) == key:
            return float(tick['pixel'])
    if discontinuous is not False:
        raise ValueError('断轴或横轴类型不明时，无法换算未标注刻度的数据点')
    try:
        target = float(value)
        ordered = sorted((float(t['value']), float(t['pixel'])) for t in ticks)
    except (ValueError, TypeError):
        raise ValueError('非数值横轴的点必须有对应刻度') from None
    if not math.isfinite(target):
        raise ValueError('横轴数据点无效')
    for (v1, p1), (v2, p2) in zip(ordered, ordered[1:]):
        if v1 < target < v2:
            return p1 + (target-v1)*(p2-p1)/(v2-v1)
    raise ValueError('数据点不在可换算的横轴刻度范围内')


def validate_image_rule(rule, width, height):
    try:
        box = [int(round(float(x))) for x in rule['plot_box']]
        if len(box) != 4 or not (0 <= box[0] < box[2] < width and 0 <= box[1] < box[3] < height):
            raise ValueError('绘图区超出图片')
        if rule['y_scale'] != 'linear':
            raise ValueError('当前仅支持线性纵轴')
        ticks = rule['y_ticks']
        if len(ticks) < 2 or len(ticks) > 30:
            raise ValueError('纵轴刻度不足或过多')
        ys = [(float(t['pixel']), float(t['value'])) for t in ticks]
        if not all(math.isfinite(p) and math.isfinite(v) and 0 <= p < height for p,v in ys):
            raise ValueError('纵轴刻度无效')
        p0,v0 = min(ys); p1,v1 = max(ys)
        if abs(p1-p0) < 10 or v0 == v1:
            raise ValueError('纵轴刻度无法换算')
        if any(abs(v-(v0+(p-p0)*(v1-v0)/(p1-p0))) > max(abs(v1-v0)*0.08,1e-6) for p,v in ys):
            raise ValueError('纵轴刻度位置不一致，请重新定位')
        xs=rule['x_ticks']
        if not 1 <= len(xs) <= 100 or any(not isinstance(t.get('value'),(str,int,float)) or not math.isfinite(float(t['pixel'])) or not 0 <= float(t['pixel']) < width for t in xs):
            raise ValueError('横轴刻度无效')
        if len({_category(t['value']) for t in xs}) != len(xs):
            raise ValueError('横轴类别重复')
        series=rule['series']
        if not 1 <= len(series) <= 12 or len({str(s.get('name','')).strip() for s in series}) != len(series):
            raise ValueError('系列名称缺失或重复')
        hues=[]
        for s in series:
            if not str(s['name']).strip() or s['marker'] not in {'hollow_circle','filled_circle','hollow_square','filled_square','hollow_triangle','filled_triangle'}:
                raise ValueError('系列名称或点标记类型无效：支持圆形、方形和三角形')
            if 'point_x_values' in s:
                values = s['point_x_values']
                if not isinstance(values, list) or not values or len(values) > 200:
                    raise ValueError('系列实际点位置无效')
                normalized = [_category(v) for v in values]
                if len(set(normalized)) != len(normalized):
                    raise ValueError('系列实际点位置不能重复')
                for value in values:
                    _point_x_pixel(value, xs, rule.get('x_discontinuous'))
            for field in ('shared_x_values', 'possible_shared_x_values'):
                shared_values=s.get(field, [])
                if not isinstance(shared_values,list) or len(shared_values)>200:
                    raise ValueError('共用点列表无效')
                allowed={_category(v) for v in s.get('point_x_values', [])}
                if any(_category(v) not in allowed for v in shared_values):
                    raise ValueError('共用点必须属于该系列的实际点')
            y_ranges = s.get('point_y_ranges', {})
            if not isinstance(y_ranges, dict):
                raise ValueError('点的纵向搜索范围无效')
            for area in y_ranges.values():
                if not isinstance(area, list) or len(area)!=2 or not all(isinstance(n,(int,float)) and math.isfinite(n) for n in area) or not 0<=area[0]<area[1]<height:
                    raise ValueError('点的纵向搜索范围超出图片')
            rgb=s['color_rgb']
            if not isinstance(rgb,list) or len(rgb)!=3 or any(not isinstance(c,(int,float)) or not 0 <= c <= 255 for c in rgb):
                raise ValueError('系列颜色无效')
            hsv=cv2.cvtColor(np.uint8([[rgb]]),cv2.COLOR_RGB2HSV)[0,0]
            if hsv[1] < 55 or hsv[2] < 40:
                raise ValueError('灰色或低饱和度系列暂不支持自动找点')
            hues.append(int(hsv[0]))
        for i, hue in enumerate(hues):
            for j, other in enumerate(hues[:i]):
                if min((hue-other)%180,(other-hue)%180)<=8 and series[i]['marker']==series[j]['marker']:
                    raise ValueError('系列颜色和点形状过于相似，无法可靠区分')
        if not str(rule.get('y_unit','')).strip() or not str(rule.get('x_unit','')).strip():
            raise ValueError('图片坐标轴单位不明确')
        return {**rule,'plot_box':box}
    except (KeyError,TypeError,OverflowError) as exc:
        raise ValueError('图片规则缺少必需字段：'+str(exc)) from exc


def workbook_structure(blob, selected_sheet=''):
    """Expose labels and structure, never the raw numeric cell values."""
    try:
        workbook=load_workbook(io.BytesIO(blob),read_only=True,data_only=False)
    except Exception as exc:
        raise ValueError('Excel无法读取') from exc
    try:
        if selected_sheet and selected_sheet not in workbook.sheetnames:
            raise ValueError('选择的工作表不存在')
        sheets=[]
        targets=[workbook[selected_sheet]] if selected_sheet else workbook.worksheets[:30]
        for sh in targets:
            preview=[]
            occupied={}
            for row in sh.iter_rows(min_row=1,max_row=min(sh.max_row,2000),max_col=min(sh.max_column,100)):
                cells=[]
                for c in row:
                    v=c.value
                    if v is None: continue
                    if (isinstance(v,(int,float)) and not isinstance(v,bool)) or (isinstance(v,str) and v.startswith('=')):
                        col=re.sub(r'\d+$','',c.coordinate)
                        occupied.setdefault(col,[]).append(c.row)
                    if isinstance(v,(int,float)) and not isinstance(v,bool): text='<numeric>'
                    elif isinstance(v,str) and v.startswith('='): text='<formula>'
                    elif re.fullmatch(r'\s*(?:fig(?:ure)?\.?\s*\d+\s*[a-z]|\d+(?:\.\d+)?\s*MOI)\s*',str(v),re.I): text=str(v).strip()
                    elif re.fullmatch(r'\s*[*×x]?\s*10\s*\^\s*[-+]?\d+\s*',str(v),re.I): text=str(v).strip()
                    else: text=_mask_numeric_text(str(v))
                    cells.append({'cell':c.coordinate,'text':text})
                if cells: preview.append(cells)
            sheets.append({'sheet':sh.title,'max_row':sh.max_row,'max_column':sh.max_column,'preview':preview,'occupied_rows':occupied,'scanned_rows':min(sh.max_row,50)})
        return sheets
    finally:
        workbook.close()


def validate_source_alignment(blob, image_rule, source_rule, panel_label='', figure_number='', structure=None):
    """Reject explicit conflicts; never infer a chart match from values."""
    image_unit = str(image_rule.get('y_unit') or '').strip()
    source_unit = str(source_rule.get('y_unit') or '').strip()
    def unit_key(value):
        value = re.sub(r'\s+', '', value.casefold()).replace('×','x').replace('⁶','^6')
        return value.replace('percent', '%').replace('百分比', '%')
    if image_unit and source_unit and unit_key(image_unit) != unit_key(source_unit):
        raise ValueError('图表纵轴单位与源表规则不一致：图表为 %s，源表为 %s；请重新推荐源表' % (image_unit, source_unit))
    label = re.sub(r'^panel[-_ ]*', '', str(panel_label or ''), flags=re.I).strip().casefold()
    if not re.fullmatch(r'[a-z]', label):
        return
    structure = structure if structure is not None else workbook_structure(blob, source_rule.get('sheet', ''))
    sheet = next((item for item in structure if item['sheet'] == source_rule.get('sheet')), None)
    if not sheet:
        raise ValueError('源表工作表不存在，请重新推荐')
    groups = source_rule.get('series') or []
    starts = [group.get('row_start') for group in groups if isinstance(group.get('row_start'), int)]
    if not starts:
        starts = [row for row in source_rule.get('rows', []) if isinstance(row, int)]
    if not starts:
        return
    data_row = min(starts)
    tags=[]
    for row in sheet['preview']:
        for cell in row:
            match = re.fullmatch(r'\s*fig(?:ure)?\.?\s*(\d+)\s*([a-z])\s*', cell['text'], re.I)
            loc = re.fullmatch(r'([A-Z]+)(\d+)', cell['cell'], re.I)
            if match and loc and int(loc.group(2)) <= data_row:
                tags.append((int(loc.group(2)), column_index_from_string(loc.group(1).upper()), match.group(1), match.group(2).casefold(), cell['cell'], cell['text']))
    if not tags:
        return
    header_row = max(tag[0] for tag in tags)
    tags = sorted((tag for tag in tags if tag[0] == header_row), key=lambda tag:tag[1])
    columns = [source_rule.get('x_column', '')] + [col for group in groups for col in group.get('value_columns', [])]
    for column in columns:
        if not isinstance(column, str) or not re.fullmatch(r'[A-Za-z]{1,3}', column):
            continue
        index = column_index_from_string(column.upper())
        left = [tag for tag in tags if tag[1] <= index]
        if not left:
            continue
        tag = left[-1]
        if tag[3] != label or (figure_number and tag[2] != str(figure_number)):
            requested = ('Fig ' + str(figure_number) if figure_number else '子图 ') + label
            raise ValueError('图号与源表区域不一致：当前为 %s，%s 列位于 %s（%s）区域，请重新推荐' % (requested, column.upper(), tag[5], tag[4]))


def source_rules(blob, image_rule, selected_sheet='', panel_label='', figure_number=''):
    structure=workbook_structure(blob,selected_sheet)
    label = re.sub(r'^panel[-_ ]*', '', str(panel_label), flags=re.I).strip()
    if not selected_sheet and figure_number and re.fullmatch(r'[a-z]', label, re.I):
        matches = [sheet for sheet in structure if any(
            re.fullmatch(r'\s*fig(?:ure)?\.?\s*' + re.escape(str(figure_number)) + r'\s*' + re.escape(label) + r'\s*', cell['text'], re.I)
            for row in sheet['preview'] for cell in row)]
        if len(matches) == 1:
            structure = matches
    context={'sheets':structure,'chart':{'panel_label':panel_label,'figure_number_from_filename':figure_number,'x_title':image_rule.get('x_title'),'x_unit':image_rule.get('x_unit'),
             'y_title':image_rule.get('y_title'),'y_unit':image_rule.get('y_unit'),
             'series':[s['name'] for s in image_rule['series']]}}
    prompt=('仅根据图表标题、图例与遮蔽数值的工作簿结构，定位对应Excel数据区域。'
      '不得给出数据数值。返回严格JSON，字段如下（尖括号是说明，不要照抄）：'
      '{"sheet":"<实际工作表名>","x_column":"<横轴列字母>","rows":[<横轴实际数据行>],'
      '"x_unit":"<横轴单位>","y_unit":"<纵轴单位>","value_scale":1,"unit_evidence":"<图号、轴标题和源表表头依据>",'
      '"series":[{"name":"<图中系列名>","row_start":<该系列首个实际数值行>,"row_end":<该系列最后实际数值行>,'
      '"value_columns":["<该系列重复值列字母>"],"aggregate":"mean或direct"}],"reason":"依据"}。'
      '系列名称必须和图中一致；每个系列填写完整的行范围 row_start 到 row_end，不能只选前几行；不同系列行范围可以不同。'
      'occupied_rows是每列有数字或公式的行号，不含数值；结合该信息找出数据区域完整起止。Python会按所选列过滤全空白重复值行。'
      'value_columns为系列数值列，直接值一列时aggregate为direct，多个重复值求平均时为mean；不要将空白行当作数据。'
      '表头“Fig 1d”等文字中的数字不是数值；若系列表头与数据表头分行（例如第2行系列、第3行重复编号、第4行数值），'
      'row_start应取第一行真实数值，不要把系列名、重复编号或时间表头当数据行。'
      '子图标签应与 Fig 编号字母对应；如果只提供一张候选表，请在该表内寻找对应区域。'
      '图中百分比单位为%时，请结合匹配图号及表头判断源表是否同为百分数；value_scale只能是1或100。'
      '仅当源表表头明确说明0到1比例/proportion/fraction且图轴为%时，才可设置value_scale=100，否则必须为1；unit_evidence须写明依据。'
      '不要按数值大小推断单位或比例。数值单位及倍率必须有明确依据；无明确单位填空字符串。不能可靠判断时返回 {"error":"原因"}。\n'+json.dumps(context,ensure_ascii=False))
    expected = {str(s['name']).strip().casefold() for s in image_rule['series']}
    feedback = ''
    for attempt in range(3):
        # Same gateway issue as the image prompt: strict JSON mode on a long
        # structured prompt can consume the whole budget in hidden reasoning and
        # return empty content. The prompt already demands strict JSON, so use
        # the ordinary chat path and validate locally.
        rule = _model_json(prompt + feedback)
        if rule.get('error'):
            feedback = ('\n上次返回错误：' + str(rule['error'])[:300] +
                        '。请只依据 occupied_rows、图号和表头重新判断；同一工作簿可包含多张图，'
                        '不要因其他图的数据块而拒绝，也不要因提示中的字面示例误判。')
            continue
        if selected_sheet and rule.get('sheet') != selected_sheet:
            feedback = '\nAI推荐的工作表必须与用户选择一致：' + selected_sheet
            continue
        if rule.get('sheet') not in {sheet['sheet'] for sheet in structure}:
            feedback = '\nAI推荐的工作表不在候选范围内，请重新选择。'
            continue
        try:
            validate_source_alignment(blob, image_rule, rule, panel_label, figure_number, structure)
        except ValueError as exc:
            feedback = '\n上次规则冲突：' + str(exc) + '。请重新核对真实图号、数据区域和单位，返回正确规则。'
            continue
        actual = {str(s.get('name','')).strip().casefold() for s in rule.get('series',[])}
        if expected == actual:
            ranges_ok = all(isinstance(s.get('row_start'),int) and isinstance(s.get('row_end'),int) and s['row_start']<=s['row_end'] for s in rule.get('series',[]))
            if ranges_ok:
                sheet_info = next((sheet for sheet in structure if sheet['sheet']==rule['sheet']), None)
                omitted = []
                corrections = []
                if sheet_info:
                    x_rows = set(sheet_info.get('occupied_rows', {}).get(rule.get('x_column','').upper(), []))
                    for group in rule['series']:
                        occupied = sorted({int(row) for col in group.get('value_columns',[])
                                           for row in sheet_info.get('occupied_rows',{}).get(col.upper(),[])})
                        blocks=[]
                        for row in occupied:
                            # Gaps up to two rows are common because every series has
                            # blank spacer rows; only a gap >=3 marks another figure.
                            if not blocks or row > blocks[-1][-1] + 2:
                                blocks.append([row])
                            else:
                                blocks[-1].append(row)
                        def intersects(block):
                            return block[-1] >= group['row_start'] and block[0] <= group['row_end']
                        overlap = [block for block in blocks if intersects(block)]
                        target = overlap[0] if overlap else (
                            min(blocks,key=lambda block:min(abs(block[0]-group['row_start']),abs(block[-1]-group['row_end']))) if blocks else [])
                        if target:
                            prefixed = [row for row in target if row in x_rows]
                            if len(prefixed) >= 2 and (prefixed[0] < group['row_start'] or prefixed[-1] > group['row_end']):
                                first_cell = next((f"{col}{prefixed[0]}" for col in group.get('value_columns',[])
                                                   if prefixed[0] in sheet_info.get('occupied_rows',{}).get(col.upper(),[])), str(prefixed[0]))
                                omitted.append(f"{group['name']} 的连续测量块从第 {prefixed[0]} 行（如 {first_cell}）到第 {prefixed[-1]} 行，"
                                               f"规则范围是 {group['row_start']} 到 {group['row_end']}")
                                if len(overlap) == 1:
                                    corrections.append((group, prefixed[0], prefixed[-1]))
                if omitted:
                    if attempt == 2 and len(corrections) == len(omitted):
                        for group, start, end in corrections:
                            group.update(row_start=start, row_end=end)
                        try:
                            validate_source_alignment(blob, image_rule, rule, panel_label, figure_number, structure)
                        except ValueError as exc:
                            feedback = str(exc)
                            continue
                        rule['reason'] = (rule.get('reason') or '') + '。Python 按选定列中唯一相交的连续数据块校正了行边界。'
                        return rule
                    feedback = ('\n源表范围审计发现遗漏的已占用行：' + '；'.join(omitted) +
                                '。请根据遮蔽结构重新给出完整 row_start/row_end，不能漏掉首行或边界数据。')
                    continue
                return rule
            feedback = '\n上次结果未提供每个系列完整的 row_start 和 row_end。请检查 occupied_rows 并为每个系列返回起止行；不要只列前几行。'
            continue
        feedback = '\n上次结果遗漏或增加了系列。必须覆盖图片中的所有系列：' + ', '.join(sorted(expected)) + '，请重新检查表头并返回完整规则。'
    raise ValueError('AI 多次尝试后仍无法确定源表规则：' + (feedback.strip()[:300] or '请检查或重新选择工作表'))


def _mask_hue(hsv, rgb):
    ref=cv2.cvtColor(np.uint8([[rgb]]),cv2.COLOR_RGB2HSV)[0,0]
    h=int(ref[0]); low_s=max(100,int(ref[1]*0.35)); low_v=max(45,int(ref[2]*0.3))
    distance=np.minimum((hsv[:,:,0].astype(np.int16)-h)%180,(h-hsv[:,:,0].astype(np.int16))%180)
    if int(ref[1]) < 70:
        # Light series can be close to white in RGB but retain a distinct hue.
        low_s=min(low_s,45)
    return ((distance<=20)&(hsv[:,:,1]>=low_s)&(hsv[:,:,2]>=low_v)).astype(np.uint8)*255


def _series_masks(image, series):
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB).astype(np.float32)
    references = [cv2.cvtColor(np.uint8([[s['color_rgb']]]), cv2.COLOR_RGB2LAB)[0,0].astype(np.float32) for s in series]
    distances = np.stack([np.sum((lab-ref)**2, axis=2) for ref in references])
    closest = np.argmin(distances, axis=0)
    return [cv2.bitwise_and(_mask_hue(hsv, s['color_rgb']), np.uint8(closest == i)*255) for i,s in enumerate(series)]


def _connected_candidates(mask, left, right, top, bottom, x, tolerance, min_radius, max_radius, marker):
    """Find marker-like connected components, including solid circles and squares.

    This complements Hough detection: a small filled square has no hole, and a
    marker touching a line may not yield a Hough circle. Components that are
    line-like (very elongated or extremely large) are ignored; touching series
    labels are outside the narrow x window in normal use.
    """
    roi = mask[top:bottom, left:right]
    if roi.size == 0:
        return []
    contours, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    found = []
    for contour in contours:
        area = cv2.contourArea(contour)
        if area < max(4.0, math.pi * min_radius * min_radius * .25):
            continue
        (cx, cy), radius = cv2.minEnclosingCircle(contour)
        cx += left
        cy += top
        if abs(cx-x) > tolerance or not min_radius*.65 <= radius <= max_radius*1.3:
            continue
        xb, yb, wb, hb = cv2.boundingRect(contour)
        ratio = max(wb, hb) / max(1, min(wb, hb))
        if ratio > 2.2 or wb > max_radius*3 or hb > max_radius*3:
            continue
        fill = area / max(1.0, wb*hb)
        if marker.startswith('hollow_') and fill > .72:
            continue
        if marker.startswith('filled_') and fill < .22:
            continue
        found.append({'x':float(cx),'y':float(cy),'radius':float(max(wb,hb)/2),
                      'score':round(min(1.0,fill+.35),3),'method':'connected_component'})
    return found


def _intensity_marker_candidates(image, mask, left, right, top, bottom, x, tolerance,
                                 min_radius, max_radius, marker):
    """Recover a hollow marker whose outline is antialiased to near-white.

    The local gray image must contain a closed darker ring around a light
    center. This is shape evidence only; no axis or workbook values are used.
    """
    if not marker.startswith('hollow_'):
        return []
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    roi = gray[top:bottom, left:right]
    if roi.size == 0:
        return []
    found=[]
    for radius in range(max(min_radius,3), max_radius+1):
        yy,xx=np.mgrid[-radius:radius+1,-radius:radius+1]
        dist=np.hypot(xx,yy)
        inner=dist <= max(1,radius*.35)
        ring=(dist>=radius*.6)&(dist<=radius*1.15)
        for cy in range(radius,roi.shape[0]-radius):
            cx_vals=np.arange(radius,roi.shape[1]-radius)
            if not len(cx_vals): continue
            for cx in cx_vals:
                if abs((cx+left)-x)>tolerance: continue
                patch=roi[cy-radius:cy+radius+1,cx-radius:cx+radius+1].astype(float)
                if patch.shape!=dist.shape: continue
                center=float(patch[inner].mean()); rim=float(patch[ring].mean())
                if center-rim < 20: continue
                if float(patch[ring].std()) > 55: continue
                if rim > 225: continue
                found.append({'x':float(cx+left),'y':float(cy+top),'radius':float(radius),
                              'score':round(min(1.0,(center-rim)/80),3),
                              'method':'intensity_ring',
                              'ring_evidence':{'center_gray':round(center,1),'rim_gray':round(rim,1)}})
    found.sort(key=lambda item:item['score'],reverse=True)
    unique=[]
    for item in found:
        if all(math.hypot(item['x']-other['x'],item['y']-other['y']) > max(3,item['radius'])
               for other in unique):
            unique.append(item)
    return unique[:3]


def _reference_ring_evidence(item, mask):
    radius=float(item.get('radius') or 0)
    if radius <= 0:
        return None
    yy,xx=np.mgrid[-12:13,-12:13]
    distance=np.hypot(xx,yy)
    y0,y1=max(0,int(item['y'])-12),min(mask.shape[0],int(item['y'])+13)
    x0,x1=max(0,int(item['x'])-12),min(mask.shape[1],int(item['x'])+13)
    local=mask[y0:y1,x0:x1]>0
    if local.shape!=distance.shape:
        return None
    ring=(distance>=radius*.55)&(distance<=radius*1.25)
    hole=distance<radius*.4
    ring_ratio=float(local[ring].mean()) if ring.any() else 0
    hole_ratio=float(1-local[hole].mean()) if hole.any() else 0
    if ring_ratio>=.28 and hole_ratio>=.68:
        return {'ring_fraction':round(ring_ratio,3),'hole_fraction':round(hole_ratio,3)}
    return None


def _dedupe_candidates(found):
    ordered = sorted(found, key=lambda item:item.get('score',0), reverse=True)
    unique = []
    for item in ordered:
        if all(math.hypot(item['x']-other['x'], item['y']-other['y']) > max(3, min(item['radius'],other['radius']))
               for other in unique):
            unique.append(item)
    return unique


def _shape_candidates(mask, left, right, top, bottom, x, tolerance, min_radius, max_radius, marker):
    roi = mask[top:bottom, left:right]
    if roi.size == 0:
        return [], None
    if marker == 'hollow_circle':
        circles_found=[]
        for threshold in (8, 5):
            circles=cv2.HoughCircles(roi,cv2.HOUGH_GRADIENT,1,minDist=max(7,min_radius*2),
                param1=80,param2=threshold,minRadius=min_radius,maxRadius=max_radius)
            circles_found=[] if circles is None else [{'x':float(c[0])+left,'y':float(c[1])+top,'radius':float(c[2])}
                for c in circles[0] if abs(float(c[0])+left-x)<=tolerance]
            if circles_found: break
        components=_connected_candidates(mask,left,right,top,bottom,x,tolerance,min_radius,max_radius,marker)
        merged=_dedupe_candidates(circles_found+components)
        # A Hough result can sit on a label glyph or error-bar end. Keep a
        # hollow-circle candidate only when the reference-color ring is present
        # and the center is mostly empty; otherwise the service must not guess.
        verified=[]
        for candidate in merged:
            cx,cy,radius=candidate['x'],candidate['y'],candidate['radius']
            yy,xx=np.mgrid[-12:13,-12:13]
            distance=np.hypot(xx,yy)
            y0,y1=max(0,int(cy)-12),min(mask.shape[0],int(cy)+13)
            x0,x1=max(0,int(cx)-12),min(mask.shape[1],int(cx)+13)
            local=mask[y0:y1,x0:x1]>0
            if local.shape!=distance.shape: continue
            ring=(distance>=radius*.55)&(distance<=radius*1.25)
            hole=distance<radius*.4
            ring_ratio=float(local[ring].mean()) if ring.any() else 0
            hole_ratio=float(1-local[hole].mean()) if hole.any() else 0
            if ring_ratio>=.28 and hole_ratio>=.68:
                candidate['ring_evidence']={'ring_fraction':round(ring_ratio,3),'hole_fraction':round(hole_ratio,3)}
                verified.append(candidate)
        return verified, ('hough+component' if circles_found and components else ('hough' if circles_found else 'component'))
    scores=[]
    for radius in range(min_radius, max_radius+1):
        size=2*radius+1
        if size > min(roi.shape): continue
        template=np.zeros((size,size),np.uint8)
        thickness=-1 if marker.startswith('filled_') else max(1,round(radius*.35))
        if marker.endswith('circle'):
            cv2.circle(template,(radius,radius),max(1,radius-1),255,thickness)
        elif marker.endswith('square'):
            cv2.rectangle(template,(1,1),(size-2,size-2),255,thickness)
        else:
            polygon=np.array([[radius,1],[1,size-2],[size-2,size-2]],np.int32)
            cv2.drawContours(template,[polygon],0,255,thickness)
        result=cv2.matchTemplate(roi,template,cv2.TM_CCOEFF_NORMED)
        ys,xs=np.where(result>=.48)
        for py,px in zip(ys,xs):
            cx=float(px+radius+left); cy=float(py+radius+top)
            if abs(cx-x)<=tolerance: scores.append((float(result[py,px]),cx,cy,radius))
    scores.sort(reverse=True)
    found=[]
    for score,cx,cy,radius in scores:
        if all(abs(cy-item['y'])>max(4,radius) for item in found):
            found.append({'x':cx,'y':cy,'radius':float(radius),'score':round(score,3)})
    if found:
        best=found[0]['score']
        found=[item for item in found if item['score']>=best-.06]
    return found, 'shape_template'


def _refine_shared_origin(image, anchor, rule):
    """Estimate the center of a bright enclosed marker and of the axis stroke."""
    ticks = sorted((float(t['pixel']), float(t['value'])) for t in rule['y_ticks'])
    axis_y, axis_value = ticks[-1]
    radius = float(anchor.get('radius', 0))
    if axis_value != 0 or radius < 3 or abs(anchor['y'] - axis_y) > radius:
        return anchor, None
    x, y = round(anchor['x']), round(anchor['y'])
    pad = math.ceil(radius) + 2
    if min(x,y) < pad or y+pad >= image.shape[0] or x+pad >= image.shape[1]:
        return anchor, None
    patch = image[y-pad:y+pad+1, x-pad:x+pad+1].min(axis=2)
    threshold = 200
    _, labels, stats, _ = cv2.connectedComponentsWithStats((patch >= threshold).astype(np.uint8))
    label = labels[pad, pad]
    if not label:
        return anchor, None
    left, top, width, height, area = stats[label]
    if min(left,top) == 0 or max(left+width,top+height) >= patch.shape[0] or area < 5:
        return anchor, None
    yy, xx = np.where(labels == label)
    weights = patch[yy, xx].astype(float) - threshold + 1
    center_y = float(np.average(yy, weights=weights)) + y-pad
    center_x = float(np.average(xx, weights=weights)) + x-pad
    if math.hypot(center_x-anchor['x'],center_y-anchor['y']) > radius/2:
        return anchor, None
    plot_left, _, plot_right, _ = rule['plot_box']
    # Take the median across the stroke away from the marker and end ticks.
    margin = max(8, round((plot_right-plot_left)*0.1))
    axis_top = round(axis_y)-4
    axis_bottom = round(axis_y)+5
    if axis_top < 0 or axis_bottom > image.shape[0] or plot_right-plot_left <= 2*margin:
        return anchor, None
    strip = image[axis_top:axis_bottom,plot_left+margin:plot_right-margin]
    darkness = 255 - np.median(cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY), axis=1)
    if darkness.max() < 150 or darkness[0] > 80 or darkness[-1] > 80:
        return anchor, None
    baseline = float(np.average(np.arange(axis_top,axis_bottom), weights=darkness))
    top_y, top_value = ticks[0]
    value = (baseline-center_y)*top_value/(baseline-top_y)
    return {**anchor, 'x':center_x, 'y':center_y, 'method':'subpixel_marker_aperture'}, value


def detect_points(blob,rule,panel):
    image=_decode(blob); h,w=image.shape[:2]; rule=validate_image_rule(rule,w,h)
    box=rule['plot_box']; x0,y0,x1,y1=box
    y_ticks=[(float(t['pixel']),float(t['value'])) for t in rule['y_ticks']]
    p0,v0=min(y_ticks);p1,v1=max(y_ticks)
    masks=_series_masks(image,rule['series'])
    rows=[]; markings=[]
    crop_side=min(x1-x0,y1-y0)
    min_radius=max(3,round(crop_side*0.01)); max_radius=max(min_radius+2,min(20,round(crop_side*0.03)))
    half=max(12,min(35,round((x1-x0)*0.05)))
    center_tol=max(2.5,min(10,(x1-x0)*0.009))
    probe_values = {_category(tick['value']) for tick in rule['x_ticks']}
    probe_values.update(_category(value) for series in rule['series'] for value in series.get('point_x_values', []))
    for series,mask in zip(rule['series'],masks):
        point_values = series.get('point_x_values', [tick['value'] for tick in rule['x_ticks']])
        declared_values = {_category(value) for value in point_values}
        # Probe interior positions suggested by the axis or another series.
        # The location is only a search hint and still needs its own marker.
        if not rule.get('x_discontinuous') and len(point_values) >= 2:
            positions = [_point_x_pixel(value,rule['x_ticks'],False) for value in point_values]
            leftmost, rightmost = min(positions), max(positions)
            point_values = [*point_values, *(value for value in sorted(probe_values-declared_values)
                            if leftmost<_point_x_pixel(value,rule['x_ticks'],False)<rightmost)]
        y_ranges = {_category(k):v for k,v in series.get('point_y_ranges',{}).items()}
        for value in point_values:
            probe = _category(value) not in declared_values
            x=_point_x_pixel(value,rule['x_ticks'],rule.get('x_discontinuous')); left=max(0,int(x-half));right=min(w,int(x+half+1))
            plot_top=max(0,y0-8); plot_bottom=min(h,y1+9)
            area=y_ranges.get(_category(value))
            # The marker needs room around its center: an AI range describes
            # possible centers, not a crop boundary for the marker itself.
            padding=max_radius+3
            windows=[]
            if area:
                for extra in (padding, padding*2, padding*4):
                    window=(max(plot_top,int(area[0])-extra), min(plot_bottom,int(area[1])+extra+1))
                    if window not in windows: windows.append(window)
            else:
                windows=[(plot_top,plot_bottom)]
            found=[]; used=None; range_fallback=False
            top,bottom=windows[0]
            for index,(top,bottom) in enumerate(windows):
                possible,method=_shape_candidates(mask,left,right,top,bottom,x,center_tol,min_radius,max_radius,series['marker'])
                possible=[c for c in possible if min(p0,p1)<=c['y']<=max(p0,p1)]
                if possible:
                    found=possible; used=method; range_fallback=index>0
                    break
            # Intensity-only detection is less specific than shape matching;
            # do not accept it before all bounded shape searches have run.
            if not found and not probe:
                for index,(top,bottom) in enumerate(windows):
                    possible=_intensity_marker_candidates(image,mask,left,right,top,bottom,x,center_tol,min_radius,max_radius,series['marker'])
                    possible=[c for c in possible if min(p0,p1)<=c['y']<=max(p0,p1) and _reference_ring_evidence(c,mask)]
                    if possible:
                        found=possible; used='intensity_ring'; range_fallback=index>0
                        break
            if len(found) > 1:
                # Zoomed/overlapping series can produce two concentric detections
                # of the same ring. Merge them; distinct centers still stay review.
                kept=[]
                for item in found:
                    if all(math.hypot(item['x']-other['x'],item['y']-other['y'])
                           > max(4,min(item['radius'],other['radius'])*.8) for other in kept):
                        kept.append(item)
                found=kept
            selected=found[0] if len(found)==1 else None
            if probe and (not selected or not series['marker'].startswith('hollow_')
                          or not _reference_ring_evidence(selected,mask)):
                continue
            chart_value=None if selected is None else v0+(selected['y']-p0)*(v1-v0)/(p1-p0)
            status='recognized' if selected else 'review'
            reason='' if selected else ('多个候选点' if found else '没有检测到指定形状的数据点')
            rows.append({'chart_id':panel,'chart_type':'line','category':_category(value),'series':series['name'],
               'chart_value':chart_value,'unit':rule['y_unit'],'image_unit':rule['y_unit'],'value_axis_title':rule.get('y_title',''),
               'status':status,'reason':reason,'value_source':'python_pixel_marker','position':selected,
               'candidates':found,'threshold':used,'range_fallback':range_fallback,
               'search_window':[left,top,right,bottom]})
            if selected:
                markings.append({'series':series['name'],'category':str(value),'x':selected['x'],'y':selected['y']})
    # Model identifies potential shared series; pixels must support one common
    # center in both axes. Never consult the workbook when locating the point.
    series_rules={s['name']:s for s in rule['series']}
    for category in {r['category'] for r in rows}:
        group=[]
        for row in rows:
            if row['category'] != category: continue
            sr=series_rules[row['series']]
            certain=category in {_category(v) for v in sr.get('shared_x_values', [])}
            possible=category in {_category(v) for v in sr.get('possible_shared_x_values', [])}
            if certain or possible: group.append((row,sr,certain))
        if len(group)<2: continue
        anchors=[r['position'] for r,_,_ in group if r.get('position')]
        if not anchors: continue
        anchor=anchors[0]
        tolerance=max(3,float(anchor.get('radius',3)))
        if any(math.hypot(p['x']-anchor['x'],p['y']-anchor['y'])>tolerance for p in anchors[1:]): continue
        expected_x=_point_x_pixel(category,rule['x_ticks'],rule.get('x_discontinuous'))
        if abs(anchor['x']-expected_x)>center_tol: continue
        areas=[{_category(k):v for k,v in sr.get('point_y_ranges',{}).items()}.get(category) for _,sr,_ in group]
        if any(not area or not area[0]<=anchor['y']<=area[1] for area in areas): continue
        names=[r['series'] for r,_,_ in group]
        certain=all(item[2] for item in group)
        anchor, refined_value = _refine_shared_origin(image, anchor, rule)
        shared_value = refined_value if refined_value is not None else v0+(anchor['y']-p0)*(v1-v0)/(p1-p0)
        for row,_,_ in group:
            shared={'series':next(n for n in names if n!=row['series']), 'series_names':names,
                    'x':anchor['x'],'y':anchor['y'],'confirmed_by_ai':certain,'chart_value':shared_value}
            row['shared_visible_point']=shared
            if certain:
                row.update(status='recognized',position=dict(anchor),
                           chart_value=shared_value,
                           reason='AI判断共用点；多个系列使用同一图像位置',value_source='ai_shared_pixel')
            else:
                row.update(status='review',position=None,chart_value=None,
                           reason='疑似共用点，请确认是否按同一图像位置比较')
        markings=[m for m in markings if not (m['category']==category and m['series'] in names)]
        markings.append({'series': '、'.join(names),'category':category,'x':anchor['x'],'y':anchor['y'],
                         'shared':True,'series_count':len(names),'requires_confirmation':not certain})
    # Independently detected centers from different series cannot be treated
    # as separate observations if they occupy the same two-dimensional point.
    ambiguous=set()
    for i, first in enumerate(rows):
        p=first.get('position')
        if not p or first.get('shared_visible_point'): continue
        for j in range(i):
            other=rows[j]; q=other.get('position')
            if q and not other.get('shared_visible_point') and first['series'] != other['series'] and math.hypot(p['x']-q['x'],p['y']-q['y']) <= max(3,min(p['radius'],q['radius'])):
                ambiguous.update((i,j))
    for i in ambiguous:
        rows[i].update({'status':'review','reason':'多个系列的点重叠，无法可靠区分','chart_value':None,'position':None})
    if ambiguous:
        markings=[m for m in markings if not any(rows[i]['series']==m['series'] and rows[i]['category']==_category(m['category']) for i in ambiguous)]
    return rows,markings


def extract_table(blob, rule):
    try:
        wb=load_workbook(io.BytesIO(blob),read_only=True,data_only=True)
        raw_wb=load_workbook(io.BytesIO(blob),read_only=True,data_only=False)
    except Exception as exc: raise ValueError('无法读取Excel') from exc
    try:
        sh=wb[rule['sheet']]; groups=rule['series']
        if not isinstance(groups,list) or not 1<=len(groups)<=12: raise ValueError('源表系列无效')
        if not rule.get('x_unit') or not rule.get('y_unit'): raise ValueError('源表单位不明确')
        value_scale = rule.get('value_scale', 1)
        if type(value_scale) not in (int, float) or value_scale not in (1, 100):
            raise ValueError('单位换算仅支持明确的有据换算：1或比例转百分数100')
        if value_scale == 100 and (rule['y_unit'].strip() != '%' or not str(rule.get('unit_evidence') or '').strip()):
            raise ValueError('比例转百分数必须明确给出源表比例表头和图轴百分比依据')
        xcol=column_index_from_string(rule['x_column'].upper())
        parsed=[]
        for g in groups:
            rows=g.get('rows',rule.get('rows'))
            if 'row_start' in g or 'row_end' in g:
                start,end=g.get('row_start'),g.get('row_end')
                if not isinstance(start,int) or not isinstance(end,int) or start<1 or end<start or end-start>=1000:
                    raise ValueError('系列数据范围无效')
                rows=list(range(start,end+1))
            if not isinstance(rows,list) or not 1<=len(rows)<=1000 or len(set(rows))!=len(rows): raise ValueError('源表行号无效')
            if any(not isinstance(i,int) or isinstance(i,bool) or not 1<=i<=min(sh.max_row,100000) for i in rows): raise ValueError('源表行越界')
            if g['aggregate'] not in ('mean','direct') or not 1<=len(g['value_columns'])<=20: raise ValueError('源表值列或读取方式无效')
            if g['aggregate']=='direct' and len(g['value_columns'])!=1: raise ValueError('直接读取需要且仅需要一列')
            cols=[column_index_from_string(c.upper()) for c in g['value_columns']]
            if max([xcol]+cols)>min(sh.max_column,500): raise ValueError('源表列越界')
            parsed.append((g,cols,rows))
        needed={row for _,_,rows in parsed for row in rows}; maxcol=max([xcol]+[c for _,cols,_ in parsed for c in cols]); data={}
        # ReadOnlyWorksheet.cell() restarts XML parsing on every access. Stream once.
        raw_rows=raw_wb[rule['sheet']].iter_rows(min_row=min(needed),max_row=max(needed),max_col=maxcol,values_only=True)
        values_rows=sh.iter_rows(min_row=min(needed),max_row=max(needed),max_col=maxcol,values_only=True)
        for index, (cells,raw_cells) in enumerate(zip(values_rows,raw_rows),start=min(needed)):
            if index in needed:
                data[index] = (cells[xcol-1], [[cells[c-1] for c in cols] for _,cols,_ in parsed],
                               [[raw_cells[c-1] for c in cols] for _,cols,_ in parsed])
        output=[]
        for group_index,(g,cols,rows) in enumerate(parsed):
            for index in rows:
                x,values,raw_values=data.get(index,(None,[[] for _ in parsed],[[] for _ in parsed])); vals=values[group_index]

                formulas = [f'{get_column_letter(c)}{index}' for c,v in zip(cols,raw_values[group_index]) if isinstance(v,str) and v.startswith('=')]
                uncached = [cell for cell,v in zip(formulas,vals) if not isinstance(v,(float,int)) or isinstance(v,bool) or not math.isfinite(v)]
                if x is None:
                    reason = '横轴单元格为空，无法确定类别'
                elif uncached:
                    reason = '公式单元格没有可用缓存结果：'+','.join(uncached)
                elif not all(isinstance(v,(float,int)) and not isinstance(v,bool) and math.isfinite(v) for v in vals):
                    reason = '源表重复值存在空白、非数字或非有限数值'
                else:
                    reason = ''
                ready=not reason
                # Blank replicate cells in a selected range are not observations
                # for this series; formula cells and partially filled rows stay.
                if not ready and not formulas and not any(
                        isinstance(v,(float,int)) and not isinstance(v,bool) and math.isfinite(v) for v in vals):
                    continue
                output.append({'category':_category(x) if x is not None else '', 'series':g['name'],
                    'value':mean(vals)*value_scale if ready else None,'unit':rule['y_unit'],'status':'ready' if ready else 'review',
                    'reason':reason, 'formula_cells':formulas, 'uncached_formula_cells':uncached, 'source_sheet':sh.title,
                    'source_cell':','.join(f'{get_column_letter(c)}{index}' for c in cols),
                    'x_cell':f'{get_column_letter(xcol)}{index}','replicates':vals,'aggregate':g['aggregate'],
                    'value_scale':value_scale,'unit_evidence':rule.get('unit_evidence','')})
        return output
    except (KeyError,TypeError,ValueError) as exc:
        raise ValueError('源表规则无效：'+str(exc)) from exc
    finally:
        wb.close()
        raw_wb.close()


def _csv(rows,kind,rule,panel):
    f=io.StringIO(newline=''); writer=csv.DictWriter(f,fieldnames=CSV_FIELDS);writer.writeheader()
    for r in rows:
        pos=r.get('position') or {}
        loc=(f"({pos['x']:.2f},{pos['y']:.2f})" if pos else '') if kind=='图像' else f"{r['source_sheet']}!{r['x_cell']}; {r['source_cell']}"
        writer.writerow(dict(zip(CSV_FIELDS,[panel,'line',rule.get('x_title',''),r['category'],rule.get('x_unit',''),r['series'],
          r.get('chart_value') if kind=='图像' else r.get('value'),r.get('unit',''),kind,loc,
          ('像素点检测+线性刻度换算' if kind=='图像' else ('直接读取' if r.get('aggregate')=='direct' else '重复值算术平均')
           + ('；比例按明确表头依据×100' if r.get('value_scale')==100 else ''))+'；'+(r.get('reason') or r.get('status',''))])))
    return f.getvalue()


def run(blob, workbook_blob, image_rule, source_rule, panel, shared_confirmations=None):
    def time_unit(value):
        value = str(value or '').strip().casefold()
        return 'h' if value in ('h', 'hr', 'hrs', 'hour', 'hours') else value
    if time_unit(image_rule.get('x_unit')) != time_unit(source_rule.get('x_unit')):
        raise ValueError('图表与源表横轴单位不同')
    expected = {str(s['name']).strip().casefold() for s in image_rule.get('series', [])}
    actual = {str(s.get('name', '')).strip().casefold() for s in source_rule.get('series', [])}
    if expected != actual:
        raise ValueError('源表规则没有覆盖图中全部系列，请检查规则')
    charts, markings=detect_points(blob,image_rule,panel)
    # Only explicit user confirmations can reuse an image-supported position.
    confirmations=shared_confirmations or []
    if not isinstance(confirmations,list) or any(not isinstance(item,dict) for item in confirmations):
        raise ValueError('共用点确认格式无效')
    confirmed={(_category(item.get('category','')),str(item.get('series',''))) for item in confirmations}
    available={(r['category'],r['series']) for r in charts if r.get('shared_visible_point') and r['status']=='review'}
    if confirmed - available:
        raise ValueError('共用点已变化，请重新预演后确认')
    for row in charts:
        if (row['category'],row['series']) not in confirmed:
            continue
        pos=row['shared_visible_point']
        row.update(status='recognized',chart_value=pos['chart_value'],
                   position={'x':pos['x'],'y':pos['y']},reason='用户确认共用可见点',value_source='user_confirmed_shared_pixel')
    for marking in markings:
        if marking.get('requires_confirmation'):
            members = [r for r in charts if r['category']==marking['category'] and r.get('shared_visible_point')]
            marking['requires_confirmation'] = any(r['status']=='review' for r in members)
    standards=extract_table(workbook_blob,source_rule)
    expected_keys = {(r['category'], r['series']) for r in standards}
    # Keep rejected model proposals visible as diagnostics. A source-backed
    # miss or an extra with a confirmed pixel reading still belongs in comparison.
    rejected = [r for r in charts if (r['category'],r['series']) not in expected_keys
                and r['status']=='review' and not r.get('shared_visible_point')]
    rejected_keys = {(r['category'],r['series']) for r in rejected}
    charts = [r for r in charts if (r['category'],r['series']) not in rejected_keys]
    comparison,metric=_compare_rows(charts,standards,{'unit':source_rule['y_unit']},range_complete=True,selection_source='用户选择',relative_tolerance=0.08)
    metric['relative_tolerance'] = 0.08
    metric['near_zero_absolute_tolerance'] = 0.05
    metric['tolerance_rule'] = '绝对误差 <= max(0.08×|源表值|, 0.05)'
    metric['name'] = '标准点读数一致率（±8%及近零规则；非盲测准确率）' if metric.get('state') == 'complete' else '暂定一致率（±8%及近零规则；漏读/待复核不计为一致）'
    metric['note'] = ('分母为规则范围内有实际测量值或公式的全部应比较源表数据点；系列自身全空白的格点不当作必读点，'
                      '公式无缓存、图上漏读、重叠和无法区分点均计入。绝对误差须不超过max(8%×|源表值|, 0.05)，未扩大容差。'
                      '范围由AI提出，不是独立盲测准确率。')
    metric['chart_expected_count'] = len(charts)
    metric['source_expected_count'] = len(standards)
    metric['unmapped_chart_count'] = sum(1 for r in charts if (r['category'],r['series']) not in expected_keys)
    return {'chart_rows':charts,'standard_rows':standards,'comparison':comparison,'metric':metric,'markings':markings,
            'rejected_image_proposals':rejected,
            'chart_csv':_csv(charts,'图像',image_rule,panel),'standard_csv':_csv(standards,'Excel',image_rule,panel),
            'image_rule':image_rule,'source_rule':source_rule}
