"""对同一图用三种相对尺寸生成候选框和源表位置对照。"""
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
COMPARE = HERE / '位置候选独立实验_20261202'
rules = json.loads((HERE / '读取规则_高精度.json').read_text(encoding='utf-8'))
x0, y0, x1, y1 = rules['绘图区像素范围_xyxy']
short_side = min(x1 - x0, y1 - y0)
sizes = [max(1, round(short_side * factor / 304)) for factor in (6, 4, 2)]
weights = (0.3, 0.4, 0.3)
results = []

def run(script, *args):
    process = subprocess.run([sys.executable, str(script), *map(str, args)],
                             check=True, capture_output=True, text=True, encoding='utf-8')
    return json.loads(process.stdout)

for size, weight in zip(sizes, weights):
    extraction = run(HERE / '连通色块有限框提取_独立版.py', '--box-size', size)
    comparison = run(COMPARE / '比较位置候选.py', '--input-dir', extraction['输出目录'],
                     '--x-pixels', 1, '--y-pixels', 4)
    folder = Path(comparison['输出目录'])
    subprocess.run([sys.executable, str(COMPARE / '生成表格对照报告.py'), str(folder)],
                   check=True, encoding='utf-8')
    total = comparison['源表可比较行数']
    results.append({'最大边长像素': size, '权重': weight,
                    '覆盖率': comparison['可比较源表有候选框行数'] / total if total else None,
                    '可比较源表行数': total, '有候选源表行数': comparison['可比较源表有候选框行数'],
                    '无候选框数': comparison['无位置候选框数'], '框数': comparison['框总数'],
                    '图表CSV': str(Path(extraction['输出目录']) / '色块有限框.csv'),
                    '对照目录': str(folder)})

out = HERE / datetime.now().strftime('三种尺寸对照_%Y%m%d_%H%M%S_%f')
out.mkdir()
weighted = sum(r['覆盖率'] * r['权重'] for r in results) if all(r['覆盖率'] is not None for r in results) else None
(out / '汇总.json').write_text(json.dumps({'绘图区短边像素': short_side, '结果': results,
    '加权位置覆盖率': weighted, '说明': '位置候选覆盖率，不是逐点准确率'}, ensure_ascii=False, indent=2), encoding='utf-8')
rows = []
for r in results:
    report = (Path(r['对照目录']) / '图表CSV与源表CSV对照.html').relative_to(HERE)
    link = '../' + quote(report.as_posix(), safe='/')
    rows.append(f"<tr><td>{r['最大边长像素']}</td><td>{r['框数']}</td><td>{r['有候选源表行数']}/{r['可比较源表行数']}</td><td>{r['覆盖率']:.2%}</td><td>{r['无候选框数']}</td><td><a href='{link}'>查看对照</a></td></tr>")
value = f'{weighted:.2%}' if weighted is not None else '无法计算'
page = '''<!doctype html><html lang="zh"><meta charset="utf-8"><title>三种方框结果</title>
<style>body{font:16px sans-serif;margin:30px;color:#172440}table{border-collapse:collapse}th,td{border:1px solid #ccd4df;padding:10px}th{background:#edf2f9}</style>
<h1>三种方框位置对照</h1><p>绘图区短边 %s 像素，三种边长分别按短边的 6/304、4/304、2/304 取整，权重依次为 30%%、40%%、30%%。横向容差 1 像素，纵向容差 4 像素。</p>
<p>加权位置覆盖率：<strong>%s</strong>。此数值表示源表位置附近存在候选框的比例，不能代表逐点准确率。</p>
<table><tr><th>边长（像素）</th><th>框数</th><th>有候选源表行 / 可比较行</th><th>位置覆盖率</th><th>无候选框数</th><th>详情</th></tr>%s</table>
<p>同一源表行可能对应多个框，密集区域的框不是点数。原始表中是否所有行都画入图中尚未确认。</p></html>''' % (short_side, value, ''.join(rows))
(out / '汇总.html').write_text(page, encoding='utf-8')
print(json.dumps({'输出目录': str(out), '结果': results, '加权位置覆盖率': weighted}, ensure_ascii=False, indent=2))

