"""复现 B 子图柱状图的源表提取、8% 相对误差逐点验收与双诊断审计。"""
import argparse
import csv
import html
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIMULATION = HERE.parent
PROJECT = SIMULATION.parent.parent
sys.path.insert(0, str(PROJECT))

from backend.chart_diagnostics import diagnose
from backend.chart_upload import _compare_rows
from backend.workbook_candidates import extract_standard_rows, inspect_workbook, standard_csv, validate_candidate

RELATIVE_LIMIT = 0.08


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def _fmt_num(val, digits=4) -> str:
    if val is None or val == '':
        return '—'
    try:
        return f'{float(val):.{digits}f}'
    except (TypeError, ValueError):
        return str(val)


def _fmt_pct(val, digits=2) -> str:
    if val is None or val == '':
        return '—'
    try:
        return f'{float(val) * 100:.{digits}f}%'
    except (TypeError, ValueError):
        return str(val)


def write_detail_html(path: Path, comparison: list[dict], diagnostics: dict, metric: dict) -> None:
    esc = lambda v: html.escape(str(v if v is not None else ''))
    rows_html = []
    for idx, row in enumerate(comparison, 1):
        status = row.get('comparison_status', '')
        cls = '' if status == 'matched' else 'bad'
        tol = row.get('tolerance') or {}
        rows_html.append(
            f'<tr class="{cls}">'
            f'<td>{idx}</td>'
            f'<td>{esc(row.get("category"))}</td>'
            f'<td>{esc(row.get("series"))}</td>'
            f'<td>{_fmt_num(row.get("chart_value"), 2)} {esc(row.get("chart_unit") or row.get("unit"))}</td>'
            f'<td>{_fmt_num(row.get("value"), 3)} {esc(row.get("unit"))}</td>'
            f'<td>{_fmt_num(row.get("absolute_error"), 4)}</td>'
            f'<td>{_fmt_pct(row.get("relative_error"), 2)}</td>'
            f'<td>±{_fmt_num(tol.get("absolute_limit"), 4)}</td>'
            f'<td>{esc(row.get("source_cell"))}</td>'
            f'<td>{"一致" if status == "matched" else esc(status)}</td>'
            f'<td>{esc(row.get("comparison_reason") or row.get("reason") or "")}</td>'
            f'</tr>'
        )

    at = diagnostics.get('axis_truncation') or {}
    amp_rows = []
    for item in at.get('visual_amplification') or []:
        amp_rows.append(
            f'<tr>'
            f'<td>{esc(" vs ".join(item.get("bars") or []))}</td>'
            f'<td>{_fmt_num((item.get("values") or [None, None])[0], 3)} / {_fmt_num((item.get("values") or [None, None])[1], 3)}</td>'
            f'<td>{_fmt_num(item.get("data_gap_percent"), 2)}%</td>'
            f'<td>{_fmt_num(item.get("visible_gap_percent"), 2)}%</td>'
            f'<td>{_fmt_num(item.get("amplification_factor"), 3)}x</td>'
            f'</tr>'
        )

    gs = diagnostics.get('group_swap') or {}
    gs_rows = []
    for pair in gs.get('pairs') or []:
        orig = pair.get('original') or {}
        swap = pair.get('swapped') or {}
        gs_rows.append(
            f'<tr>'
            f'<td>{esc(" ↔ ".join(pair.get("series") or []))}</td>'
            f'<td>{esc(orig.get("hits"))}/{esc(orig.get("denominator"))} (MAE={_fmt_num(orig.get("mean_absolute_error"), 3)})</td>'
            f'<td>{esc(swap.get("hits"))}/{esc(swap.get("denominator"))} (MAE={_fmt_num(swap.get("mean_absolute_error"), 3)})</td>'
            f'<td>{esc(pair.get("status"))}</td>'
            f'<td>{esc(pair.get("reason"))}</td>'
            f'</tr>'
        )

    page = (
        '<!doctype html><html lang="zh"><meta charset="utf-8"><title>柱状图与源表逐点对照</title>'
        '<style>'
        'body{font:15px/1.6 "Microsoft YaHei",sans-serif;margin:28px;color:#0f172a;background:#fff}'
        'h1,h2{color:#0f172a}table{border-collapse:collapse;width:100%;margin:12px 0 24px}'
        'td,th{border:1px solid #cbd5e1;padding:8px 10px;text-align:left}'
        'th{background:#f1f5f9}.bad{background:#ffe1e1;color:#9b0000}'
        '.note{background:#f8fafc;border-left:4px solid #0284c7;padding:10px 14px;margin:12px 0}'
        '</style>'
        f'<h1>B 子图（分组柱状图）与源表逐点对照</h1>'
        f'<div class="note"><strong>{esc(metric.get("name"))}：</strong>{esc(metric.get("display"))}<br>'
        f'{esc(metric.get("note"))}</div>'
        '<h2>1. 逐点容差核验明细</h2>'
        '<table><tr><th>#</th><th>类别</th><th>系列</th><th>图读数值</th><th>源表数值</th>'
        '<th>绝对误差</th><th>相对误差</th><th>容差上限</th><th>源表单元格溯源</th><th>结论</th><th>备注</th></tr>'
        + ''.join(rows_html)
        + '</table>'
        f'<h2>2. 纵轴截断诊断（状态：{esc(at.get("status"))}）</h2>'
        f'<p>证据：{esc("；".join(at.get("evidence") or []))}</p>'
        '<table><tr><th>柱对</th><th>源表值</th><th>数据差距%</th><th>视觉高度差%</th><th>视觉放大倍数</th></tr>'
        + ''.join(amp_rows)
        + '</table>'
        f'<h2>3. 组别互换诊断（状态：{esc(gs.get("status"))}）</h2>'
        f'<p>结论：{esc(gs.get("reason"))}</p>'
        '<table><tr><th>系列对</th><th>原映射命中 / MAE</th><th>互换映射命中 / MAE</th><th>状态</th><th>说明</th></tr>'
        + ''.join(gs_rows)
        + '</table></html>'
    )
    path.write_text(page, encoding='utf-8')


def write_summary_html(path: Path, summary: dict) -> None:
    esc = lambda v: html.escape(str(v if v is not None else ''))
    metric = summary['指标']
    at = summary['诊断']['axis_truncation']
    gs = summary['诊断']['group_swap']
    err = summary['误差统计']

    page = (
        '<!doctype html><html lang="zh"><meta charset="utf-8"><title>柱状图核验汇总</title>'
        '<style>'
        'body{font:16px/1.6 "Microsoft YaHei",sans-serif;margin:30px;color:#0f172a}'
        'table{border-collapse:collapse;margin-top:14px}td,th{border:1px solid #ccc;padding:9px 12px;text-align:left}'
        'th{background:#f1f5f9}.ok{color:#15803d;font-weight:bold}'
        '</style>'
        '<h1>B 子图柱状图复现与源表核验汇总</h1>'
        '<p>图读使用人工复核的原图柱顶描边中心和 OpenCV 校准后的刻度。源表由 Python 独立读取原始 XLSX 单元格。</p>'
        f'<p><strong>{esc(metric.get("name"))}：</strong><span class="ok">{esc(metric.get("display"))}</span></p>'
        f'<p>平均绝对误差（MAE）：{_fmt_num(err.get("mae"), 4)}%　｜　最大绝对误差：{_fmt_num(err.get("max_abs_error"), 4)}%　｜　最大相对误差：{_fmt_pct(err.get("max_rel_error"), 2)}</p>'
        '<table>'
        '<tr><th>核验项</th><th>结果</th><th>说明 / 下载</th></tr>'
        f'<tr><td>逐点容差比对</td><td class="ok">{esc(metric.get("display"))}</td>'
        '<td><a href="图表与源表对照.html">查看详细对照</a>　<a href="检测预览.png">查看柱顶示意图</a>　<a href="图表读数.csv">图表读数 CSV</a>　'
        '<a href="源表标准数据.csv">源表标准 CSV</a>　<a href="源表对照.csv">源表对照 CSV</a></td></tr>'
        f'<tr><td>纵轴截断诊断</td><td class="ok">{esc(at.get("status"))}</td>'
        f'<td>{esc("；".join(at.get("evidence") or []))}</td></tr>'
        f'<tr><td>组别互换诊断</td><td class="ok">{esc(gs.get("status"))}</td>'
        f'<td>{esc(gs.get("reason"))}</td></tr>'
        '</table></html>'
    )
    path.write_text(page, encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chart-dir', type=Path, help='第 4 步生成图表 CSV 的目录；不提供时自动运行第 4 步')
    args = parser.parse_args()

    if args.chart_dir:
        chart_dir = args.chart_dir.resolve()
    else:
        script = SIMULATION / '4程序输出' / '读取柱状图.py'
        execution = subprocess.run(
            [sys.executable, str(script)],
            check=True,
            capture_output=True,
            text=True,
            encoding='utf-8',
        )
        chart_dir = Path(execution.stdout.strip().splitlines()[-1])

    metadata = json.loads((chart_dir / '图表读取信息.json').read_text(encoding='utf-8'))
    chart_rows = metadata['chart_rows']
    observation = metadata['refined_observation']

    source_path = SIMULATION / '1用户输入' / '642752_file02.xlsx'
    source_rule_raw = json.loads((HERE / '源表提取规则.json').read_text(encoding='utf-8'))
    candidate_input = {k: v for k, v in source_rule_raw.items() if k != '说明'}

    xlsx_bytes = source_path.read_bytes()
    sheets = inspect_workbook(xlsx_bytes)
    candidate = validate_candidate(candidate_input, sheets, blob=xlsx_bytes)
    candidate, standard_rows, range_complete = extract_standard_rows(xlsx_bytes, candidate, sheets)

    comparison, metric = _compare_rows(
        chart_rows,
        standard_rows,
        candidate,
        range_complete,
        None,
        '用户确认候选',
        relative_tolerance=RELATIVE_LIMIT,
    )
    # Acceptance here is strictly relative. The shared comparator also supports
    # a pixel floor for its regular UI, so recompute the verdict for paired rows.
    for row in comparison:
        if row.get('comparison_status') not in {'matched', 'different'}:
            continue
        chart_value, source_value = float(row['chart_value']), float(row['value'])
        limit = RELATIVE_LIMIT * abs(source_value)
        row['tolerance'] = {'rule': 'strict_relative', 'relative_limit': RELATIVE_LIMIT,
                            'absolute_limit': limit, 'pixel_floor': 0.0}
        row['comparison_status'] = 'matched' if abs(chart_value - source_value) <= limit else 'different'
    accepted = sum(row['comparison_status'] == 'matched' for row in comparison)
    total = len(standard_rows)
    fraction = accepted / total if total else 0
    metric.update(name='逐柱一致率（相对误差 ≤ 8%）', numerator=accepted, denominator=total,
                  value=fraction, display=f'{accepted}/{total}（{fraction:.1%}）',
                  note='按 |图读数 − 源表值| ÷ |源表值| 逐柱验收，阈值 8%，无像素容差下限。')

    chart_info = {
        'chart_id': metadata['chart_id'],
        'chart_title': observation.get('title') or '未知',
        'chart_types': ['bar'],
        'chart_series': list(observation.get('series') or []),
        'chart_legend_series': list(observation.get('series') or []),
        'image_unit': observation.get('y_unit') or '%',
        'value_axis_title': observation.get('y_label') or '未知',
        'method': 'cwh-vlm-cv',
        'observation': observation,
    }
    diagnostics = diagnose(chart_info, chart_rows, comparison)

    output = HERE / datetime.now().strftime('复现结果_%Y%m%d_%H%M%S_%f')
    output.mkdir(parents=True, exist_ok=True)

    (output / '源表标准数据.csv').write_text(standard_csv(standard_rows), encoding='utf-8-sig', newline='')
    shutil.copy2(chart_dir / '图表读数.csv', output / '图表读数.csv')
    if (chart_dir / '检测预览.png').is_file():
        shutil.copy2(chart_dir / '检测预览.png', output / '检测预览.png')

    compare_fields = [
        'category', 'series', 'chart_value', 'value', 'unit',
        'absolute_error', 'relative_error', 'tolerance_limit',
        'comparison_status', 'comparison_reason', 'source_sheet', 'source_cell',
        'category_cell', 'series_cell', 'series_match_basis',
    ]
    compare_rows_flat = [
        {
            **row,
            'tolerance_limit': (row.get('tolerance') or {}).get('absolute_limit'),
        }
        for row in comparison
    ]
    write_csv(output / '源表对照.csv', compare_rows_flat, compare_fields)

    abs_errors = [float(r['absolute_error']) for r in comparison if r.get('absolute_error') is not None]
    rel_errors = [float(r['relative_error']) for r in comparison if r.get('relative_error') is not None]
    err_stats = {
        'compared_count': len(abs_errors),
        'matched_count': sum(1 for r in comparison if r.get('comparison_status') == 'matched'),
        'mae': sum(abs_errors) / len(abs_errors) if abs_errors else None,
        'max_abs_error': max(abs_errors) if abs_errors else None,
        'max_rel_error': max(rel_errors) if rel_errors else None,
    }

    summary = {
        '规则来源': '4程序输出/AI给Python的读取规则.json',
        '源表规则来源': '5程序提取原本的csv/源表提取规则.json',
        '图表CSV来源': f'4程序输出/{chart_dir.name}',
        '指标': metric,
        '误差统计': err_stats,
        '诊断': diagnostics,
        '逐点对照': compare_rows_flat,
        '说明': '按原图标注的柱顶描边中心读取 B 图。源表由 Python 独立提取，逐点执行 8% 相对误差验收。',
    }
    (output / '汇总.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    write_detail_html(output / '图表与源表对照.html', comparison, diagnostics, metric)
    write_summary_html(output / '汇总.html', summary)

    print('结果目录：', output)
    print('一致率：', metric.get('display'))
    print('平均绝对误差（MAE）：', f"{err_stats['mae']:.4f}%")
    print('纵轴截断诊断：', diagnostics['axis_truncation']['status'])
    print('组别互换诊断：', diagnostics['group_swap']['status'])


if __name__ == '__main__':
    main()
