"""复现 C 子图的三尺寸比较。运行：python 三种方框对照.py。"""
import csv
import argparse
import html
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIMULATION = HERE.parent
PROJECT = SIMULATION.parent.parent
sys.path.insert(0, str(PROJECT))

from backend.scatter_coverage import compare_regions, extract_source, weighted_rates


def write_csv(path, rows, fields):
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def write_comparison_html(path, size, source_rows, image_rows):
    escape = lambda value: html.escape(str(value if value is not None else ''))
    with path.open('w', encoding='utf-8') as stream:
        stream.write('<!doctype html><html lang="zh"><meta charset="utf-8"><title>图表与源表对照</title>'
                     '<style>body{font:15px sans-serif;margin:25px}table{border-collapse:collapse;width:100%}'
                     'td,th{border:1px solid #ccd4df;padding:6px}.bad{background:#ffe1e1;color:#9b0000}</style>'
                     f'<h1>{size} 像素区域对照</h1><p>红色表示没有位置候选或源表值不可比较。'
                     '坐标接近只代表位置候选，不能证明数据身份。</p>'
                     '<h2>图表区域</h2><table><tr><th>框号</th><th>横轴范围</th><th>纵轴范围</th><th>源表候选数</th><th>结果</th></tr>')
        for row in image_rows:
            cls = 'bad' if not row['candidate_count'] else ''
            stream.write(f'<tr class="{cls}"><td>{escape(row["id"])}</td>'
                         f'<td>{escape(row["xmin"])} 至 {escape(row["xmax"])}</td>'
                         f'<td>{escape(row["ymin"])} 至 {escape(row["ymax"])}</td>'
                         f'<td>{escape(row["candidate_count"])}</td><td>{escape(row["result"])}</td></tr>')
        stream.write('</table><h2>源表逐行对照</h2><table><tr><th>点名称</th><th>横轴</th><th>纵轴</th>'
                     '<th>来源</th><th>候选框</th><th>结果</th></tr>')
        for row in source_rows:
            cls = '' if row['result'] == '存在位置候选' else 'bad'
            stream.write(f'<tr class="{cls}"><td>{escape(row["name"])}</td><td>{escape(row["x"])}</td>'
                         f'<td>{escape(row["y"])}</td><td>{escape(row["sheet"])} / '
                         f'{escape(row["x_cell"])}、{escape(row["y_cell"])}</td>'
                         f'<td>{escape(row["region_ids"])}</td><td>{escape(row["result"])}</td></tr>')
        stream.write('</table></html>')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chart-dir', type=Path, help='第 4 步生成图表 CSV 的目录；不提供时自动运行第 4 步')
    args = parser.parse_args()
    if args.chart_dir:
        chart_dir = args.chart_dir.resolve()
    else:
        script = SIMULATION / '4程序输出' / '读取散点.py'
        execution = subprocess.run([sys.executable, str(script)], check=True, capture_output=True,
                                   text=True, encoding='utf-8')
        chart_dir = Path(execution.stdout.strip().splitlines()[-1])
    metadata = json.loads((chart_dir / '图表读取信息.json').read_text(encoding='utf-8'))
    sizes, slopes = metadata['sizes'], metadata['slopes']
    if len(sizes) != 3 or len(set(sizes)) != 3 or len(slopes) != 2:
        raise ValueError('图表 CSV 信息无效')
    source_path = SIMULATION / '1用户输入' / '565613_file04.xlsx'
    rule_path = SIMULATION / '4程序输出' / 'AI给Python的读取规则.json'
    source_rule = json.loads((HERE / '源表提取规则.json').read_text(encoding='utf-8'))
    source = extract_source(source_path.read_bytes(), source_rule)
    output = HERE / datetime.now().strftime('复现结果_%Y%m%d_%H%M%S_%f')
    output.mkdir()
    source_fields = ['name', 'x', 'y', 'status', 'sheet', 'x_cell', 'y_cell']
    write_csv(output / '源表标准数据.csv', source, source_fields)
    summaries = []
    for size in sizes:
        with (chart_dir / f'图表区域_{size}像素.csv').open(encoding='utf-8-sig', newline='') as stream:
            regions = list(csv.DictReader(stream))
        report = compare_regions(regions, source, slopes[0] + 0.0000005, slopes[1] * 4 + 0.0000005)
        image_rows = report.pop('regions')
        counts = report.pop('source_candidate_counts')
        valid_sources = report.pop('valid_sources')
        invalid_sources = report.pop('invalid_sources')
        candidate_ids = [[] for _ in valid_sources]
        for region in image_rows:
            for index in region.pop('source_indices'):
                candidate_ids[index].append(str(region['id']))
            region['result'] = '存在位置候选' if region['candidate_count'] else '无候选，请检查'
        region_fields = ['id', 'color', 'pixel_box', 'xmin', 'xmax', 'ymin', 'ymax',
                         'component', 'candidate_count', 'result']
        write_csv(output / f'图表区域_{size}像素.csv', image_rows, region_fields)
        compared = [{**row, 'candidate_count': count, 'region_ids': ','.join(ids),
                     'result': '存在位置候选' if count else '无候选，请检查'}
                    for row, count, ids in zip(valid_sources, counts, candidate_ids)]
        compared.extend({**row, 'candidate_count': '', 'region_ids': '', 'result': '不可比较'}
                        for row in invalid_sources)
        write_csv(output / f'源表对照_{size}像素.csv', compared,
                  source_fields + ['candidate_count', 'region_ids', 'result'])
        write_comparison_html(output / f'图表与源表对照_{size}像素.html', size, compared, image_rows)
        report['box_size'] = size
        summaries.append(report)
    weighted = weighted_rates(summaries)
    (output / '汇总.json').write_text(json.dumps({'规则来源': str(rule_path), '图表CSV来源': str(chart_dir), '权重': [0.4, 0.3, 0.3],
        '三种结果': summaries, '加权结果': weighted,
        '说明': '位置候选指标，不代表逐点识别准确率'}, ensure_ascii=False, indent=2), encoding='utf-8')
    rows = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td><td>{:.2%}</td><td>{:.2%}</td>'
                   '<td><a href="{}">查看对照</a>　<a href="{}">图表 CSV</a>　<a href="{}">源表对照 CSV</a></td></tr>'.format(
                       row['box_size'], row['region_count'], row['unmatched_region_count'],
                       row['source_coverage'], row['region_match_rate'],
                       html.escape(f"图表与源表对照_{row['box_size']}像素.html"),
                       html.escape(f"图表区域_{row['box_size']}像素.csv"),
                       html.escape(f"源表对照_{row['box_size']}像素.csv")) for row in summaries)
    page = ('<!doctype html><html lang="zh"><meta charset="utf-8"><title>三尺寸对照</title>'
            '<style>body{{font:16px sans-serif;margin:30px}}table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:8px}}</style>'
            '<h1>C 图三尺寸位置对照</h1><p>规则来自预先人工核对的模拟 JSON，权重为 4:3:3。</p>'
            '<p>加权源表位置覆盖率 {:.2%}，加权图表区域候选匹配率 {:.2%}。</p>'
            '<p>位置匹配只是候选关系，密集分块不代表独立点，不能作为逐点准确率。</p>'
            '<table><tr><th>最大边长</th><th>框数</th><th>无候选框</th><th>源表位置覆盖率</th>'
            '<th>区域候选匹配率</th><th>下载</th></tr>{}</table></html>').format(
                weighted['source_coverage'], weighted['region_match_rate'], rows)
    (output / '汇总.html').write_text(page, encoding='utf-8')
    print('结果目录：', output)
    print('加权源表位置覆盖率：', f"{weighted['source_coverage']:.2%}")
    print('加权区域候选匹配率：', f"{weighted['region_match_rate']:.2%}")


if __name__ == '__main__':
    main()
