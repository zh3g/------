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

from .scatter_coverage import _model_json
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
        '"x_ticks":[{"value":"12","pixel":185},{"value":"24","pixel":289}],'
        '"x_discontinuous":true,"y_title":"纵轴名","y_unit":"10^6 pfu/mL",'
        '"y_scale":"linear","y_ticks":[{"value":0,"pixel":366},{"value":50,"pixel":108}],'
        '"series":[{"name":"2 MOI","color_rgb":[0,0,255],"marker":"hollow_circle"}]}。'
        'x_ticks只写有数据点的可见类别及横轴像素位置；图中有断轴要标记，不能跨断轴插值。'
        'y_ticks必须来自实际可见刻度且pixel为画布y坐标；保留单位倍率。'
        'series列出图中全部系列，颜色用0到255的RGB，marker空心圆用hollow_circle。'
        '不要输出数据点坐标或从表格推断数值。不确定时返回 {"error":"原因"}。')
    rule = _model_json(prompt, blob)
    if rule.get('error'):
        raise ValueError('AI无法确定图片规则：' + str(rule['error'])[:200])
    rule = validate_image_rule(rule, width, height)
    return calibrate_axes(image, rule)


def _runs(indices):
    groups=[]
    for value in indices:
        value=int(value)
        if not groups or value>groups[-1][-1]+1: groups.append([value])
        else: groups[-1].append(value)
    return [(g[0]+g[-1])/2 for g in groups if len(g)<=10]


def _align_ticks(ticks, candidates, span):
    """Match visible tick strokes to model labels with an affine position correction."""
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
        fits.append((score,error,choice))
    if not fits:
        raise ValueError('无法将图中刻度线与AI识别的标签可靠对齐')
    fits.sort(key=lambda x:x[0])
    if len(fits)>1 and abs(fits[1][0]-fits[0][0])<0.2 and fits[1][2]!=fits[0][2]:
        raise ValueError('刻度线存在多个可能对应，无法自动确认')
    return [{**tick,'pixel':round(float(pixel),2),'model_pixel':tick['pixel']} for tick,pixel in zip(ordered,fits[0][2])]


def calibrate_axes(image, rule):
    """Refine visual-model axis guesses against dark axis and tick pixels."""
    h,w=image.shape[:2]; box=rule['plot_box']; gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    dark=(gray<100).astype(np.uint8)
    horizontal=cv2.morphologyEx(dark,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(max(20,int(w*.15)),1)))
    vertical=cv2.morphologyEx(dark,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(1,max(20,int(h*.15)))))
    hs=[cv2.boundingRect(c) for c in cv2.findContours(horizontal,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0]]
    vs=[cv2.boundingRect(c) for c in cv2.findContours(vertical,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0]]
    choices=[]
    for vx,vy,vw,vh in vs:
        axis_x=vx+vw/2
        if abs(axis_x-box[0])>w*.18: continue
        for hx,hy,hw,hh in hs:
            axis_y=hy+hh/2
            if abs(axis_y-box[3])>h*.18 or not vy<=axis_y<=vy+vh+5: continue
            if hx+hw<=axis_x or hx-axis_x>w*.15: continue
            choices.append((abs(axis_x-box[0])+abs(axis_y-box[3]),axis_x,axis_y,hx+hw,vy))
    if not choices: raise ValueError('无法在图片中可靠定位坐标轴')
    _,axis_x,axis_y,right,top=min(choices)
    ax=int(round(axis_x)); ay=int(round(axis_y))
    x_counts=dark[min(h,ay+3):min(h,ay+14)].sum(axis=0)
    x_candidates=[p for p in _runs(np.flatnonzero(x_counts>=5)) if ax-4<=p<=min(w-1,max(right,box[2])+15)]
    y_counts=dark[:,max(0,ax-12):max(0,ax-3)].sum(axis=1)
    y_candidates=[p for p in _runs(np.flatnonzero(y_counts>=5)) if max(0,top-8)<=p<=min(h-1,ay+5)]
    xticks=_align_ticks(rule['x_ticks'],x_candidates,w)
    yticks=_align_ticks(rule['y_ticks'],y_candidates,h)
    refined={**rule,'model_plot_box':box,'plot_box':[max(0,ax),max(0,int(top)),min(w-1,max(int(right),int(max(t['pixel'] for t in xticks))+4)),min(h-1,ay)],
             'x_ticks':xticks,'y_ticks':yticks,'position_check':'Python依据图中轴线和刻度线校准像素位置'}
    return validate_image_rule(refined,w,h)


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
            if not str(s['name']).strip() or s['marker'] != 'hollow_circle':
                raise ValueError('当前仅支持具有明确系列名称的空心圆标记')
            rgb=s['color_rgb']
            if not isinstance(rgb,list) or len(rgb)!=3 or any(not isinstance(c,(int,float)) or not 0 <= c <= 255 for c in rgb):
                raise ValueError('系列颜色无效')
            hsv=cv2.cvtColor(np.uint8([[rgb]]),cv2.COLOR_RGB2HSV)[0,0]
            if hsv[1] < 55 or hsv[2] < 40:
                raise ValueError('灰色或低饱和度系列暂不支持自动找点')
            hues.append(int(hsv[0]))
        for i, hue in enumerate(hues):
            if any(min((hue-other)%180,(other-hue)%180)<=40 for other in hues[:i]):
                raise ValueError('系列颜色过于接近，无法可靠区分')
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
            for row in sh.iter_rows(min_row=1,max_row=min(sh.max_row,50),max_col=min(sh.max_column,60)):
                cells=[]
                for c in row:
                    v=c.value
                    if v is None: continue
                    if isinstance(v,(int,float)) and not isinstance(v,bool): text='<numeric>'
                    elif isinstance(v,str) and v.startswith('='): text='<formula>'
                    elif re.fullmatch(r'\s*(?:fig(?:ure)?\.?\s*\d+\s*[a-z]|\d+(?:\.\d+)?\s*MOI)\s*',str(v),re.I): text=str(v).strip()
                    elif re.fullmatch(r'\s*[*×x]?\s*10\s*\^\s*[-+]?\d+\s*',str(v),re.I): text=str(v).strip()
                    else: text=_mask_numeric_text(str(v))
                    cells.append({'cell':c.coordinate,'text':text})
                if cells: preview.append(cells)
            sheets.append({'sheet':sh.title,'max_row':sh.max_row,'max_column':sh.max_column,'preview':preview})
        return sheets
    finally:
        workbook.close()


def source_rules(blob, image_rule, selected_sheet='', panel_label=''):
    structure=workbook_structure(blob,selected_sheet)
    label = re.sub(r'^panel[-_ ]*', '', str(panel_label), flags=re.I).strip()
    if not selected_sheet and re.fullmatch(r'[a-z]', label, re.I):
        matches = [sheet for sheet in structure if any(
            re.fullmatch(r'\s*fig(?:ure)?\.?\s*\d+\s*' + re.escape(label) + r'\s*', cell['text'], re.I)
            for row in sheet['preview'] for cell in row)]
        if len(matches) == 1:
            structure = matches
    context={'sheets':structure,'chart':{'panel_label':panel_label,'x_title':image_rule.get('x_title'),'x_unit':image_rule.get('x_unit'),
             'y_title':image_rule.get('y_title'),'y_unit':image_rule.get('y_unit'),
             'series':[s['name'] for s in image_rule['series']]}}
    prompt=('仅根据图表标题、图例与遮蔽数值的工作簿结构，定位对应Excel数据区域。'
      '不得给出数据数值。返回严格JSON，格式：'
      '{"sheet":"工作表名","x_column":"H","rows":[6,7,8],"x_unit":"h",'
      '"y_unit":"10^6 pfu/mL","series":[{"name":"2 MOI","value_columns":["I","J","K"],"aggregate":"mean"}],"reason":"依据"}。'
      '系列名称必须和图中一致；value_columns为同一系列的重复值列；只在结构明确有重复时使用mean。'
      '子图标签应与 Fig 编号字母对应；如果只提供一张候选表，请在该表内寻找对应区域。'
      '数值单位及倍率必须有表头依据；无明确单位填空字符串。不能可靠判断时返回 {"error":"原因"}。\n'+json.dumps(context,ensure_ascii=False))
    expected = {str(s['name']).strip().casefold() for s in image_rule['series']}
    feedback = ''
    for _ in range(2):
        rule = _model_json(prompt + feedback)
        if rule.get('error'):
            raise ValueError('AI无法确定源表规则：' + str(rule['error'])[:200])
        if selected_sheet and rule.get('sheet') != selected_sheet:
            raise ValueError('AI推荐的工作表与用户选择不一致')
        if rule.get('sheet') not in {sheet['sheet'] for sheet in structure}:
            raise ValueError('AI推荐的工作表不在候选范围内')
        actual = {str(s.get('name','')).strip().casefold() for s in rule.get('series',[])}
        if expected == actual:
            return rule
        feedback = '\n上次结果遗漏或增加了系列。必须覆盖图片中的所有系列：' + ', '.join(sorted(expected)) + '，请重新检查表头并返回完整规则。'
    raise ValueError('源表规则没有覆盖图中全部系列，请检查或重新选择工作表')


def _mask_hue(hsv, rgb):
    ref=cv2.cvtColor(np.uint8([[rgb]]),cv2.COLOR_RGB2HSV)[0,0]
    h=int(ref[0]); low_s=max(100,int(ref[1]*0.35)); low_v=max(45,int(ref[2]*0.3))
    distance=np.minimum((hsv[:,:,0].astype(np.int16)-h)%180,(h-hsv[:,:,0].astype(np.int16))%180)
    return ((distance<=20)&(hsv[:,:,1]>=low_s)&(hsv[:,:,2]>=low_v)).astype(np.uint8)*255


def detect_points(blob,rule,panel):
    image=_decode(blob); h,w=image.shape[:2]; rule=validate_image_rule(rule,w,h)
    box=rule['plot_box']; x0,y0,x1,y1=box
    y_ticks=[(float(t['pixel']),float(t['value'])) for t in rule['y_ticks']]
    p0,v0=min(y_ticks);p1,v1=max(y_ticks)
    hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    rows=[]; markings=[]
    crop_side=min(x1-x0,y1-y0)
    min_radius=max(3,round(crop_side*0.01)); max_radius=max(min_radius+2,min(20,round(crop_side*0.03)))
    half=max(12,min(35,round((x1-x0)*0.05)))
    center_tol=max(2.5,min(10,(x1-x0)*0.009))
    for series in rule['series']:
        mask=_mask_hue(hsv,series['color_rgb'])
        for tick in rule['x_ticks']:
            x=float(tick['pixel']); left=max(0,int(x-half));right=min(w,int(x+half+1))
            top=max(0,y0-8);bottom=min(h,y1+9)
            found=[]; used=None
            for threshold in (8,5):
                circles=cv2.HoughCircles(mask[top:bottom,left:right],cv2.HOUGH_GRADIENT,1,minDist=max(7,min_radius*2),
                    param1=80,param2=threshold,minRadius=min_radius,maxRadius=max_radius)
                found=[] if circles is None else [{'x':float(c[0])+left,'y':float(c[1])+top,'radius':float(c[2])}
                    for c in circles[0] if abs(float(c[0])+left-x)<=center_tol and min(p0,p1) <= float(c[1])+top <= max(p0,p1)]
                if found: used=threshold; break
            selected=found[0] if len(found)==1 else None
            value=None if selected is None else v0+(selected['y']-p0)*(v1-v0)/(p1-p0)
            status='recognized' if selected else 'review'
            reason='' if selected else ('多个候选点' if found else '没有检测到圆点')
            rows.append({'chart_id':panel,'chart_type':'line','category':_category(tick['value']),'series':series['name'],
               'chart_value':value,'unit':rule['y_unit'],'image_unit':rule['y_unit'],'value_axis_title':rule.get('y_title',''),
               'status':status,'reason':reason,'value_source':'python_pixel_circle','position':selected,
               'candidates':found,'threshold':used})
            if selected:
                markings.append({'series':series['name'],'category':str(tick['value']),'x':selected['x'],'y':selected['y']})
    return rows,markings


def extract_table(blob, rule):
    try: wb=load_workbook(io.BytesIO(blob),read_only=True,data_only=True)
    except Exception as exc: raise ValueError('无法读取Excel') from exc
    try:
        sh=wb[rule['sheet']]; rows=rule['rows']; groups=rule['series']
        if not isinstance(rows,list) or not 1<=len(rows)<=1000 or len(set(rows))!=len(rows): raise ValueError('源表行号无效')
        if not isinstance(groups,list) or not 1<=len(groups)<=12: raise ValueError('源表系列无效')
        if not rule.get('x_unit') or not rule.get('y_unit'): raise ValueError('源表单位不明确')
        xcol=column_index_from_string(rule['x_column'].upper())
        parsed=[]
        for g in groups:
            if g['aggregate']!='mean' or not 1<=len(g['value_columns'])<=20: raise ValueError('当前仅支持明确的重复值均值')
            cols=[column_index_from_string(c.upper()) for c in g['value_columns']]
            if max([xcol]+cols)>min(sh.max_column,500): raise ValueError('源表列越界')
            parsed.append((g,cols))
        if any(not isinstance(i,int) or isinstance(i,bool) or not 1<=i<=min(sh.max_row,100000) for i in rows):
            raise ValueError('源表行越界')
        needed=set(rows); maxcol=max([xcol]+[c for _,cols in parsed for c in cols]); data={}
        # ReadOnlyWorksheet.cell() restarts XML parsing on every access. Stream once.
        for index, cells in enumerate(sh.iter_rows(min_row=min(rows),max_row=max(rows),max_col=maxcol,values_only=True),start=min(rows)):
            if index in needed:
                data[index] = (cells[xcol-1], [[cells[c-1] for c in cols] for _,cols in parsed])
        output=[]
        for group_index,(g,cols) in enumerate(parsed):
            for index in rows:
                x,values=data.get(index,(None,[[] for _ in parsed])); vals=values[group_index]
                ready=x is not None and bool(vals) and all(isinstance(v,(float,int)) and not isinstance(v,bool) and math.isfinite(v) for v in vals)
                output.append({'category':_category(x) if x is not None else '', 'series':g['name'],
                    'value':mean(vals) if ready else None,'unit':rule['y_unit'],'status':'ready' if ready else 'review',
                    'reason':'' if ready else '源表重复值缺失、非数字或公式无缓存', 'source_sheet':sh.title,
                    'source_cell':','.join(f'{get_column_letter(c)}{index}' for c in cols),
                    'x_cell':f'{get_column_letter(xcol)}{index}','replicates':vals})
        return output
    except (KeyError,TypeError,ValueError) as exc:
        raise ValueError('源表规则无效：'+str(exc)) from exc
    finally: wb.close()


def _csv(rows,kind,rule,panel):
    f=io.StringIO(newline=''); writer=csv.DictWriter(f,fieldnames=CSV_FIELDS);writer.writeheader()
    for r in rows:
        pos=r.get('position') or {}
        loc=(f"({pos['x']:.2f},{pos['y']:.2f})" if pos else '') if kind=='图像' else f"{r['source_sheet']}!{r['x_cell']}; {r['source_cell']}"
        writer.writerow(dict(zip(CSV_FIELDS,[panel,'line',rule.get('x_title',''),r['category'],rule.get('x_unit',''),r['series'],
          r.get('chart_value') if kind=='图像' else r.get('value'),r.get('unit',''),kind,loc,
          ('像素圆检测+线性刻度换算' if kind=='图像' else '重复值算术平均')+'；'+(r.get('reason') or r.get('status',''))])))
    return f.getvalue()


def run(blob, workbook_blob, image_rule, source_rule, panel):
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
    standards=extract_table(workbook_blob,source_rule)
    comparison,metric=_compare_rows(charts,standards,{'unit':source_rule['y_unit']},range_complete=True,selection_source='用户选择')
    return {'chart_rows':charts,'standard_rows':standards,'comparison':comparison,'metric':metric,'markings':markings,
            'chart_csv':_csv(charts,'图像',image_rule,panel),'standard_csv':_csv(standards,'Excel',image_rule,panel),
            'image_rule':image_rule,'source_rule':source_rule}
