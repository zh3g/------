"""按图像规则逐像素定位折线图的空心圆标记，独立生成图片和源表 CSV。"""
from pathlib import Path
import csv
import json
import math
from statistics import mean
import cv2
import numpy as np
from PIL import Image, ImageDraw
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent
FIELDS = ['子图','图表类型','横轴名称','横轴值','横轴单位','系列','数值','数值单位','来源','来源位置','处理方式']

def load(name):
    return json.loads((ROOT/name).read_text(encoding='utf-8-sig'))

def resolved(path):
    result = (ROOT/path).resolve()
    if not result.is_file():
        raise ValueError('输入文件不存在：' + str(result))
    return result

def detect_image(rule):
    if rule['标记检测']['形状'] != 'hollow_circle' or rule['纵轴']['尺度'] != 'linear':
        raise ValueError('当前程序仅支持空心圆标记和线性纵轴')
    path = resolved(rule['图片'])
    image = cv2.imdecode(np.fromfile(str(path),dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('无法打开图片')
    height,width = image.shape[:2]
    x0,y0,x1,y1 = map(int,rule['搜索区域_xyxy'])
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError('搜索区域无效')
    a,b = rule['纵轴']['刻度']
    p0,p1,v0,v1 = float(a['像素']),float(b['像素']),float(a['数值']),float(b['数值'])
    if p0 == p1 or not all(math.isfinite(v) for v in (p0,p1,v0,v1)):
        raise ValueError('纵轴刻度无效')
    axis_min,axis_max = sorted((p0,p1))
    hsv = cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    settings = rule['标记检测']
    rows, details = [], []
    for series in rule['系列']:
        mask = np.zeros((height,width),dtype=np.uint8)
        for lower,upper in series['HSV范围']:
            mask |= cv2.inRange(hsv,np.array(lower,dtype=np.uint8),np.array(upper,dtype=np.uint8))
        for category in rule['横轴']['类别']:
            expected = float(category['参考x'])
            half = int(rule['横轴']['搜索半宽'])
            left,right = max(x0,int(expected-half)),min(x1,int(expected+half+1))
            if right-left < 3:
                raise ValueError('横轴搜索区域过窄')
            used = None
            found = []
            for threshold in (settings['主要阈值'],settings['补充检测阈值']):
                circles = cv2.HoughCircles(mask[y0:y1,left:right],cv2.HOUGH_GRADIENT,dp=1,minDist=9,
                    param1=80,param2=float(threshold),minRadius=int(settings['最小半径']),maxRadius=int(settings['最大半径']))
                found=[] if circles is None else [
                    {'x':float(c[0])+left,'y':float(c[1])+y0,'半径':float(c[2])}
                    for c in circles[0]
                    if abs(float(c[0])+left-expected) <= float(rule['横轴']['中心容差']) and axis_min <= float(c[1])+y0 <= axis_max
                ]
                if found:
                    used=threshold
                    break
            selected = found[0] if len(found)==1 else None
            state = '已识别' if selected else ('多个候选' if found else '未找到')
            value = None if not selected else v0 + (selected['y']-p0)*(v1-v0)/(p1-p0)
            position = '' if not selected else f"原图像素({selected['x']:g},{selected['y']:g})"
            rows.append(dict(zip(FIELDS,[rule['子图'],rule['图表类型'],rule['横轴']['名称'],category['值'],rule['横轴']['单位'],series['名称'],value,rule['纵轴']['单位'],'图像',position,'HSV像素分离+圆标记检测+线性纵轴换算'])))
            details.append({'系列':series['名称'],'横轴值':category['值'],'参考x':expected,'搜索区域':[left,y0,right,y1],
                            '检测阈值':used,'候选':found,'选中':selected,'状态':state,'图像读数':value})
    return image, rows, details

def read_source(rule):
    if rule['处理方式'] != 'mean':
        raise ValueError('当前程序只支持按重复值计算均值')
    workbook = load_workbook(resolved(rule['表格']),read_only=True,data_only=True)
    try:
        sheet=workbook[rule['工作表']]
        rows=[]
        for group in rule['系列']:
            for index in rule['数据行']:
                x=sheet[f"{rule['横轴']['列']}{int(index)}"]
                cells=[sheet[f'{col}{int(index)}'] for col in group['数据列']]
                if x.value is None or not cells or any(isinstance(c.value,bool) or not isinstance(c.value,(int,float)) or not math.isfinite(c.value) for c in cells):
                    raise ValueError('源表存在空值或非数值：'+','.join(c.coordinate for c in cells))
                location=f"{sheet.title}!{x.coordinate}; "+','.join(c.coordinate for c in cells)
                rows.append(dict(zip(FIELDS,[rule['子图'],rule['图表类型'],rule['横轴']['名称'],x.value,rule['横轴']['单位'],group['名称'],mean(c.value for c in cells),rule['数值单位'],'Excel',location,'重复值算术平均'])))
        return rows
    finally:
        workbook.close()

def save_csv(path,rows):
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=FIELDS)
        writer.writeheader(); writer.writerows(rows)

def main():
    image_rule=load('图片读取规则.json')
    source_rule=load('表格读取规则.json')
    if image_rule['子图'] != source_rule['子图'] or image_rule['纵轴']['单位'] != source_rule['数值单位'] or image_rule['横轴']['单位'] != source_rule['横轴']['单位']:
        raise ValueError('子图或单位不一致，禁止直接比较')
    image, chart_rows, details=detect_image(image_rule)
    source_rows=read_source(source_rule)
    out=ROOT/'自动运行结果'
    out.mkdir(exist_ok=True)
    save_csv(out/'图像读数.csv',chart_rows)
    save_csv(out/'源表标准数据.csv',source_rows)
    (out/'自动找点详情.json').write_text(json.dumps({'说明':'Python 只使用图片、坐标轴、类别与颜色规则计算点位；没有使用Excel数值。','结果':details},ensure_ascii=False,indent=2),encoding='utf-8')
    canvas=Image.fromarray(cv2.cvtColor(image,cv2.COLOR_BGR2RGB))
    draw=ImageDraw.Draw(canvas)
    for i,item in enumerate(details,1):
        p=item['选中']
        if not p:
            continue
        x,y=p['x'],p['y']
        color=(255,90,0) if item['系列']==image_rule['系列'][0]['名称'] else (235,0,160)
        draw.ellipse((x-8,y-8,x+8,y+8),outline=color,width=3)
        draw.text((x+9,y-15),str(i),fill=color)
    canvas.crop(tuple(image_rule['裁剪框_xyxy'])).save(out/'C图_Python自动找点.png')
    print('图像点：',sum(d['状态']=='已识别' for d in details),'/',len(details),'；源表点：',len(source_rows))
    for item in details:
        print(item['系列'],item['横轴值'],item['状态'],item['选中'])
    print('结果目录：',out)

if __name__=='__main__':
    main()
