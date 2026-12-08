"""根据已有逐点结果生成易读的本地 HTML 报告。"""
from pathlib import Path
import csv
import html
import json
import re

root = Path(__file__).resolve().parent
with (root / 'C图_逐点核验结果.csv').open(encoding='utf-8-sig', newline='') as f:
    rows = list(csv.DictReader(f))
summary = json.loads((root / 'C图_核验汇总.json').read_text(encoding='utf-8'))
metric = summary['指标']
escape = html.escape
issues = [r for r in rows if r['判定'] == '超出容差']

def number(value):
    return f'{float(value):.4f}'

def percent(value):
    return f'{float(value) * 100:.2f}%'

table_rows = []
for r in rows:
    bad = r['判定'] == '超出容差'
    table_rows.append(f'''<tr class="{'bad' if bad else 'good'}"><td>{escape(r['时间_h'])} 小时</td><td>{escape(r['系列'])}</td><td>{number(r['图像读数'])}</td><td>{number(r['源表均值'])}</td><td>{number(r['绝对误差'])}</td><td class="emphasis">{percent(r['相对误差'])}</td><td><span class="badge">{escape(r['判定'])}</span></td><td><code>{escape(r['源表来源'])}</code></td></tr>''')

details = []
for r in issues:
    details.append(f'''<article class="issue"><div class="issue-title"><strong>{escape(r['时间_h'])} 小时 · {escape(r['系列'])}</strong><span>超出容差</span></div><p>图上估读 <b>{number(r['图像读数'])}</b>，源表均值 <b>{number(r['源表均值'])}</b>，相差 <b>{number(r['绝对误差'])}</b>，相对误差 <b>{percent(r['相对误差'])}</b>，超过 5% 的容差。</p><p class="muted">源表：<code>{escape(r['源表来源'])}</code>；图上：{escape(r['图像位置'])}。</p></article>''')

marks = []
for row in rows:
    m = re.search(r'\((\d+(?:\.\d+)?),(\d+(?:\.\d+)?)\)', row['图像位置'])
    if m:
        x,y=m.groups()
        color='#dc2626' if row['判定']=='超出容差' else '#16803c'
        marks.append(f'<circle cx="{x}" cy="{y}" r="8" fill="none" stroke="{color}" stroke-width="3"/>')

issue_details = ''.join(details) if details else '<p>当前没有超出 5% 容差的数据点。</p>'
issue_locations = '涉及时间：' + '、'.join(dict.fromkeys(r['时间_h'] + ' 小时' for r in issues)) if issues else '没有点超出 5% 容差'

document = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>C 子图核验结果</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f3f6fb;color:#1b2b44;font:15px/1.65 "Microsoft YaHei",sans-serif}}main{{max-width:1180px;margin:auto;padding:36px 22px 70px}}h1{{font-size:28px;margin:0 0 6px}}h2{{font-size:20px;margin:0 0 12px}}h3{{font-size:16px;margin:0 0 5px}}p{{margin:6px 0}}.muted{{color:#65748b;font-size:13px}}.hero{{display:grid;grid-template-columns:1.3fr 1fr 1fr;gap:14px;margin:24px 0}}.stat,.card{{background:#fff;border:1px solid #dfe7f1;border-radius:14px;padding:19px;box-shadow:0 2px 8px #17365e09}}.stat strong{{display:block;font-size:28px;line-height:1.3;margin:6px 0;color:#244f97}}.stat.alert strong{{color:#b42318}}.section{{margin:18px 0}}.banner{{border:1px solid #fecaca;background:#fff2f1;border-radius:12px;padding:14px 18px;color:#842b25}}.issue{{border:1px solid #f3b8b4;background:#fff5f4;border-left:5px solid #dc2626;border-radius:10px;padding:14px 16px;margin:10px 0}}.issue-title{{display:flex;justify-content:space-between;gap:12px;color:#b42318}}.issue-title strong{{font-size:16px}}.layout{{display:grid;grid-template-columns:1fr 1fr;gap:18px;align-items:start}}.diagram{{width:100%;max-height:490px;border:1px solid #e2e8f0;border-radius:8px;background:white}}.key{{display:flex;gap:18px;flex-wrap:wrap;font-size:13px}}.dot{{display:inline-block;width:12px;height:12px;border-radius:50%;margin-right:5px;vertical-align:middle;border:3px solid}}.red{{border-color:#dc2626}}.green{{border-color:#16803c}}.table-wrap{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{text-align:left;padding:11px 9px;border-bottom:1px solid #e4ebf4;white-space:nowrap}}th{{background:#f5f8fc;color:#52657d}}tr.bad{{background:#fff1f0;color:#93251e}}tr.bad .emphasis{{font-weight:700;color:#bb1a1a}}.badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-weight:600;background:#e7f6ed;color:#087647}}.bad .badge{{background:#fee2e2;color:#b42318}}code{{font:12px Consolas,monospace;white-space:normal;overflow-wrap:anywhere}}.notes{{color:#586b84}}a{{color:#2454a2}}@media(max-width:800px){{.hero,.layout{{grid-template-columns:1fr}}main{{padding:22px 12px 50px}}}}
</style></head><body><main>
<h1>C 子图核验结果</h1><p class="muted">两条折线 · 3 个时间点 · 工作表 Experimental replicates</p>
<div class="hero"><div class="stat"><span>读数一致率</span><strong>{metric['numerator']} / {metric['denominator']} <small>（{metric['value']*100:.1f}%）</small></strong><span class="muted">按 ±5% 规则，与源表均值对照</span></div><div class="stat alert"><span>超出容差</span><strong>{len(issues)} 项</strong><span class="muted">{escape(issue_locations)}</span></div><div class="stat"><span>一致</span><strong>{sum(r['判定']=='一致' for r in rows)} 项</strong><span class="muted">共检查 {len(rows)} 项</span></div></div>
<div class="banner"><strong>红色表示“这次图像估读和源表均值的差距超过 5%”。</strong>它提示你检查图上取点和源表对应，不表示论文数据一定有错。</div>
<section class="card section"><h2>需要重点查看的项</h2><div class="layout"><div>{issue_details}</div><div><svg class="diagram" viewBox="538 304 539 480" role="img" aria-label="C 子图，红圈为超出容差的候选点，绿圈为容差内的候选点"><image href="../1用户输入/673995v2_fig1.png" x="0" y="0" width="1077" height="1600"/>{''.join(marks)}</svg><div class="key"><span><i class="dot red"></i>超出 5% 容差</span><span><i class="dot green"></i>容差内</span></div><p class="muted">标记依据 Python 自动检测的原图像素位置。12 小时的两个点靠得较近，圆圈可能重叠。</p></div></div></section>
<section class="card section"><h2>全部数据对照</h2><p class="muted">单位统一为 ×10⁶ pfu/mL。源表均值由每组 3 个实验重复值计算。</p><div class="table-wrap"><table><thead><tr><th>时间</th><th>系列</th><th>图像估读</th><th>源表均值</th><th>绝对误差</th><th>相对误差</th><th>结果</th><th>源表位置</th></tr></thead><tbody>{''.join(table_rows)}</tbody></table></div></section>
<section class="card section notes"><h2>怎么看这个结果</h2><p><strong>相对误差</strong> = |图像估读 − 源表均值| ÷ |源表均值|。本例标准值都大于 1，所以使用相对误差 ≤ 5% 的规则；小于 1 的标准值，项目另用绝对误差 ≤ 0.05。</p><p>本次图上坐标由 Python 根据图片像素自动检测；横轴搜索位置、颜色和刻度由助手提供。结果表示<strong>本次图像读数与源表的一致情况</strong>，不是独立盲测准确率。误差线代表什么统计量，仍需结合论文图注确认。</p><p><a href="C图_逐点核验结果.csv">下载逐点结果 CSV</a>　<a href="../4程序输出/自动运行结果/图像读数.csv">图像读数 CSV</a>　<a href="../4程序输出/自动运行结果/源表标准数据.csv">源表数据 CSV</a></p></section>
</main></body></html>'''
(root / 'C图_核验结果报告.html').write_text(document,encoding='utf-8')
print('已生成：', root / 'C图_核验结果报告.html')
