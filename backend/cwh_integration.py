"""Read an already cropped chart using CWH's image observation and CV refinement."""
import csv
import io
import re
from .cwh_reader.config import AIConfig
import tempfile
from pathlib import Path
from PIL import Image

from . import ai, providers
from .cwh_reader import chart_reader
from .vlm_chart_reader import VLMChartReaderError, _model_failure


def read_crop(image_bytes, chart_id, provider_id=None, *, _allow_grid=True, figure_context=None):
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
    if figure_context:
        original, box = figure_context
        with Image.open(io.BytesIO(original)) as figure:
            w, h = figure.size
            if tuple(box) != (0, 0, w, h):
                coords = [round(v / size, 4) for v, size in zip(box, (w,h,w,h))]
                figure.thumbnail((1800,1800))
                buf = io.BytesIO()
                figure.convert("RGB").save(buf, format="PNG")
                messages[1]["content"].extend([
                    {"type":"text","text":f"第一张是待测裁剪图，所有点和刻度坐标只能相对第一张。第二张是整张原图，目标框为 {coords}。"
                     "仅用第二张补读第一张共用的图例、同一行的类别文字、同列共享的数值轴标题和印刷的面板号。"
                     "同一类别跨多个分区时分别填写 subtitle、signature。堆叠图用 segment 标记色段名称，category、series 保留柱的分组。"
                     "勿读取其他子图的数据点或借用其刻度。"},
                    ai.image_part(buf.getvalue())])
    compact_points = False
    grid_checked = False
    # Structural correction and a compact response each get one retry.
    corrected = False
    while True:
        response = ai.chat(provider, key, messages, max_tokens=8000, timeout=180, compact=True)
        if not response.get('ok'):
            raise _model_failure(response)
        if response.get('finish_reason') == 'length':
            if _allow_grid and not grid_checked:
                grid_checked=True
                grid = _horizontal_grid_boxes(image_bytes)
                if len(grid)==4:
                    return _read_horizontal_grid(image_bytes,chart_id,provider_id,grid)
            if not compact_points:
                compact_points = True
                messages.append({'role':'user','content':'本图的点较多。保留原有轴和图例 JSON，把 points 中每项压缩为固定顺序的数组：'
                    '[category,series,axis_id,position_x_ratio,position_y_ratio,printed_value,confidence,review_status]。'
                    '堆叠图在数组末尾再加 segment_start_ratio。只有表示柱高的印刷读数才填 printed_value，其余填 null。'
                    '不写逐点解释。不能确认的点标 review。'})
                continue
            raise VLMChartReaderError('truncated_response', '视觉模型输出被截断，请重试')
        try:
            observation = ai.model_object(response.get('content') or '')
            if compact_points and isinstance(observation, dict):
                for index, point in enumerate(observation.get('points') or []):
                    if isinstance(point,list) and (len(point)==8 or
                            (len(point)==9 and observation.get('chart_type')=='stacked_bar')):
                        entry=dict(zip(('category','series','axis_id','position_x_ratio','position_y_ratio',
                                        'printed_value','confidence','review_status'),point))
                        entry['value_source']='printed_label' if entry['printed_value'] is not None else 'axis_position'
                        if len(point)==9:
                            entry['segment_start_ratio']=point[8]
                        observation['points'][index]=entry
            chart_reader._validate_chart(observation)
            points = observation["points"]
            categories = observation.get("categories") or []
            if (observation.get("chart_type") == "bar" and categories
                    and all(isinstance(c, str) and c.strip() for c in categories)
                    and all(isinstance(p.get("category"), str) for p in points)
                    and len({str(p.get("series") or "") for p in points}) == 1
                    and len({p["category"] for p in points}) == len(points)):
                seen = {p.get("category") for p in points}
                missing = [c for c in dict.fromkeys(categories) if c not in seen]
                if missing and not corrected:
                    corrected = True
                    messages.append({"role":"user","content":
                        "你列出的横轴类别未全部出现在 points。请逐个类别重读，包含无可见柱身的类别；"
                        "仅在能确认零刻度且柱端与基线重合时给零点位置。无法确认的保留一条 review，不要省略。"})
                    continue
                for category in missing:
                    points.append(dict(category=category, series=points[0].get("series"),
                                       confidence="low", review_status="review", value_source="unknown",
                                       note="已识别类别，但未能确认该柱的位置"))
            if not corrected and chart_reader._horizontal_bar(observation):
                keys = [(p.get('category'), p.get('series'), p.get('axis_id')) for p in observation['points']]
                no_scale = not chart_reader._named_axes(observation, 'x') and len(
                    (observation.get('x_axis') or {}).get('ticks', [])) < 2
                if no_scale or len(set(keys)) < len(keys):
                    corrected = True
                    messages.append({'role': 'user', 'content': '请重新核对横向条形的数值轴。如果同一组类别在多个独立绘图区重复，'
                                     '给每个绘图区填独立 x_axes 和点的 axis_id。抄录各轴印刷的刻度，包括倾斜标签，'
                                     '横坐标相对整张裁剪图。每个点保留图示类别与对应子标题。'})
                    continue
            break
        except (TypeError, ValueError):
            if corrected:
                raise VLMChartReaderError('invalid_response', '视觉模型两次返回的图读结构均无法解析') from None
            corrected = True
            messages.append({'role':'user','content':'请重新读取同一图像，返回一个完整 JSON 对象。'
                             'points 必须是非空数组。每根数值轴的 ticks 都是对象数组，axis_id 使用字符串，'
                             '横向柱每组的数值轴刻度填写 x_ratio。面板存在上下或左右多个绘图区时分别标明。'})
    try:
        if (_allow_grid and not grid_checked and chart_reader._horizontal_bar(observation) and len(observation["points"])>=16):
            grid=_horizontal_grid_boxes(image_bytes)
            if len(grid)==4:
                return _read_horizontal_grid(image_bytes,chart_id,provider_id,grid)
        config = (AIConfig("vlm", key, provider["base_url"], provider["model"], provider["id"])
                  if isinstance(observation, dict) and observation.get('chart_type') == 'scatter' else None)
        return read_observation(image_bytes, chart_id, observation, ai_config=config)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise VLMChartReaderError('invalid_response', '曹维宏读图结果解析失败：' + type(exc).__name__) from None


def _horizontal_grid_boxes(image_bytes):
    from .cwh_reader.bar_rectangles import titled_grid
    import cv2
    import numpy as np
    image=cv2.imdecode(np.frombuffer(image_bytes,np.uint8),cv2.IMREAD_COLOR) if image_bytes else None
    return titled_grid(image) if image is not None else []


def _read_horizontal_grid(image_bytes,chart_id,provider_id,grid):
    """Read each physical plot at its own scale and project its evidence onto the displayed crop."""
    rows,readings,points,axes=[],[],[],{}
    with Image.open(io.BytesIO(image_bytes)) as im:
        width,height=im.size
        for title,(left,top,right,bottom) in grid:
            buf=io.BytesIO()
            im.crop((left,top,right,bottom)).save(buf,format="PNG")
            local,local_readings,obs=read_crop(buf.getvalue(),chart_id,provider_id,_allow_grid=False)
            if not chart_reader._horizontal_bar(obs) or not local or len(local)!=len(obs["points"]):
                raise VLMChartReaderError("invalid_response","独立绘图区未获得完整横向柱记录")
            printed=obs.get("title")
            if isinstance(printed,str) and "".join(printed.split()).casefold()=="".join(title.split()).casefold():
                title=printed
            def remap(v,dim):
                if v is None:
                    return None
                start,extent,total=(left,right-left,width) if dim=="x" else (top,bottom-top,height)
                return round((start+float(v)*extent)/total,7)
            for row,reading,p in zip(local,local_readings,obs["points"]):
                name=title if row["series"] in ("单系列","未知",title) else f"{title} / {row['series']}"
                axis=dict(row["axis"],axis_id=title,image_width=width,image_height=height)
                axis["ticks"]=[dict(t,coordinate=remap(t["coordinate"],"x")) for t in axis["ticks"]]
                position=row.get("position")
                row.update(index=len(rows),series=name,model_series=name,value_axis_title=title,axis=axis,
                           position={k:remap(v,k) for k,v in position.items()} if position else None)
                if row.get("category_anchor"):
                    row["category_anchor"]={k:remap(v,k) for k,v in row["category_anchor"].items()}
                point=dict(p,axis_id=title,series=name)
                for dim in ("x","y"):
                    for prefix in ("","vlm_","cv_"):
                        k=prefix+"position_"+dim+"_ratio"
                        if k in point:
                            point[k]=remap(point[k],dim)
                points.append(point)
                axes[title]=dict(axis_id=title,label=title,scale=axis["scale"],baseline_value=axis.get("baseline_value"),
                                 ticks=[dict(value=t["value"],x_ratio=t["coordinate"]) for t in axis["ticks"]])
                rows.append(row)
                readings.append(dict(reading,series=name,value_axis_title=title))
    observation=dict(panel_id=chart_id,chart_type="grouped_bar",bar_orientation="horizontal",points=points,
                     title="",x_axes=axes,categories=list(dict.fromkeys(p["category"] for p in points)),
                     series=list(dict.fromkeys(p["series"] for p in points)),legend=[],
                     cv_refinement=dict(image_size=dict(width=width,height=height),independent_plots=len(grid)))
    return rows,readings,observation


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
            if len(observation.get("series") or observation.get("legend") or [])==2:
                from .cwh_reader.bar_rectangles import complete_survey_slots
                complete_survey_slots(chart_reader._imread_unicode(image_path), observation)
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
        point = observation["points"][index]
        sublabel = point.get("subtitle")
        if (isinstance(sublabel,str) and re.fullmatch(r"k\s*=\s*\d+\s*[,; ]+\s*w\s*=\s*\d+",sublabel.strip(),re.I)
                and not re.search(r"\bk\s*=",category,re.I)):
            category += " " + sublabel.strip()
        segment = point.get("segment")
        if observation.get("chart_type") == "stacked_bar" and isinstance(segment,str) and segment.strip():
            if series not in ("单系列", segment) and not category.endswith(" · " + series):
                category += " · " + series
            series = segment.strip()
        if horizontal and all(isinstance(point.get(k),str) and point[k].strip() for k in ("signature","subtitle")):
            category = " · ".join((category, point["signature"].strip(), point["subtitle"].strip()))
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
            verified = verified or observation['points'][index].get('rectangle_axis_verified') is True or row.get("tick_extrapolated")=="true"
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
                    # The independent cap and dot measurements establish the
                    # reading. Its comparison still uses calibrated pixel tolerance.
                    if not point.get('whisker_measurement'):
                        state = 'review'
                    reason = '；'.join(filter(None, [reason, '半像素对应的读数误差超过估读值的 5%']))
        value_title = axis_title
        if horizontal:
            # An axis ID may name a facet (e.g. Moisture). Its shared printed
            # axis title identifies the measurement when no local label is given.
            local_title = named.get(row.get('axis_id'), {}).get('label')
            if local_title and local_title != '未知':
                value_title = local_title
            elif axis_title == '未知':
                value_title = row.get('axis_id') or axis_title
        category_anchor = observation["points"][index].get("category_anchor") if position is None else None
        if horizontal and kind == 'bar' and value is None and position is None and not category_anchor:
            y = chart_reader.parse_ratio(observation["points"][index].get('position_y_ratio'))
            zero = [t['coordinate'] for t in axis['ticks'] if t['value'] == 0]
            if y is not None and 0 <= y <= 1 and len(zero) == 1 and axis['scale'] == 'linear':
                category_anchor = {'x': zero[0], 'y': y}
        rows.append({'index': index, 'chart_id': chart_id, 'chart_title': title, 'chart_type': kind,
                     'tick_extrapolated': row.get('tick_extrapolated') == 'true',
                     'value_axis_title': value_title, 'category': category, 'series': series,
                     'model_series': series, 'chart_value': value, 'value_source': method,
                     'unit': row['unit'], 'image_unit': row['unit'], 'position': position, 'axis': axis,
                     **({'category_anchor':category_anchor} if category_anchor and kind=='bar' else {}),
                     'confidence': confidence, 'confidence_level': row.get('confidence'), 'status': state, 'reason': reason})
        readings.append({'chart_title': title, 'chart_type': kind, 'value_axis_title': value_title,
                         'series': series, 'unit': row['unit']})
    return rows, readings, observation
