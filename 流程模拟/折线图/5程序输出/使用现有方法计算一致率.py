"""将已确认的两份 CSV 转为项目现有比较函数的输入，输出逐点结果。"""
from pathlib import Path
import csv
import json
import sys

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
sys.path.insert(0, str(PROJECT))
from backend.chart_upload import _compare_rows, REL5, ABS5, NEAR_ZERO

INPUT = HERE.parent / '4程序输出' / '自动运行结果'

def read(name):
    with (INPUT / name).open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))

def key(row):
    return row['子图'], row['图表类型'], row['横轴名称'], row['横轴单位'], row['系列'], row['横轴值']

image = read('图像读数.csv')
source = read('源表标准数据.csv')
if not image or not source:
    raise ValueError('输入 CSV 为空')
if len({key(r) for r in image}) != len(image) or len({key(r) for r in source}) != len(source):
    raise ValueError('时间或系列重复，无法唯一匹配')
units = {r['数值单位'] for r in image + source}
if len(units) != 1:
    raise ValueError('图表与源表数值单位不一致')
unit = next(iter(units))
charts = [{'category':r['横轴值'], 'series':r['系列'], 'chart_type':r['图表类型'],
           'chart_value':float(r['数值']), 'status':'recognized', 'unit':unit, 'image_unit':unit,
           'chart_id':r['子图'], 'position':r['来源位置'], 'value_source':'Python 像素自动找点',
           'reason':'图上位置由 Python 自动检测，规则由助手给出；本次不是独立盲测'} for r in image if r['数值'].strip()]
standards = [{'category':r['横轴值'], 'series':r['系列'], 'value':float(r['数值']),
              'status':'ready', 'unit':unit, 'source_sheet':'Experimental replicates',
              'source_cell':r['来源位置'], 'reason':''} for r in source]
comparison, metric = _compare_rows(charts, standards, {'unit':unit}, range_complete=True,
                                   selection_source='用户确认')
report = []
for r in comparison:
    report.append({'子图':'C','时间_h':r.get('category',''),'系列':r.get('series',''),
        '图像读数':r.get('chart_value'),'源表均值':r.get('value'),
        '单位':unit,'绝对误差':r.get('absolute_error'),'相对误差':r.get('relative_error'),
        '判定':{'matched':'一致','different':'超出容差','not_read':'图上未读到','review':'待复核','unmatched_chart':'图上额外点'}.get(r.get('comparison_status'),r.get('comparison_status')),
        '图像位置':r.get('chart_position'),'源表来源':r.get('source_cell'),'判定依据':r.get('comparison_reason','')})
path = HERE / 'C图_逐点核验结果.csv'
with path.open('w',encoding='utf-8-sig',newline='') as f:
    writer=csv.DictWriter(f,fieldnames=list(report[0]))
    writer.writeheader(); writer.writerows(report)
result = {'指标':metric,'规则':{'相对误差阈值':REL5,'近零阈值':NEAR_ZERO,'近零绝对误差阈值':ABS5},
          '说明':'图像点由 Python 按图片规则自动检测；横轴搜索范围、颜色范围和刻度来自助手规则，本次不是独立盲测。判断只表示图像读数与源表的容差一致情况。',
          '逐点结果':report}
(HERE/'C图_核验汇总.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print('现有方法计算结果：',metric['display'])
for r in report:
    print(r['时间_h'],r['系列'],r['判定'],r['相对误差'])
