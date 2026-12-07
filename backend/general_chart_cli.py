"""Repeatable selected-panel workflow. The reader never receives workbook values."""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime
from pathlib import Path

from .app import _crop_chart_candidate, _enhance_crop_artifacts
from .general_chart_reader import read_chart_direct, chart_points_csv
from .general_chart_workflow import extract_source_rows, propose_source_mapping


def main():
    from run_local import load_model_key
    parser = argparse.ArgumentParser(description='裁剪所选子图，AI 读图，整理源表并比较')
    parser.add_argument('--provider-id', help='已配置供应商 ID')
    parser.add_argument('--image', required=True)
    parser.add_argument('--source', required=True)
    parser.add_argument('--box', required=True, help='选中子图的归一化坐标，格式 x0,y0,x1,y1')
    parser.add_argument('--sheet', required=True, help='人工确认的源工作表')
    parser.add_argument('--header', type=int, required=True)
    parser.add_argument('--category-col', required=True)
    parser.add_argument('--value-col', required=True)
    parser.add_argument('--tolerance', type=float, default=0.1)
    parser.add_argument('--output', default='流程模拟/通用图/运行结果')
    args = parser.parse_args()
    if not 0 <= args.tolerance <= 1e9:
        parser.error('允许误差必须是非负数')
    try:
        box = [float(x) for x in args.box.split(',')]
    except ValueError:
        parser.error('box 应为四个逗号分隔的数字')
    if len(box) != 4 or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
        parser.error('box 应为 0 到 1 之间有效的 x0,y0,x1,y1')
    from . import db
    db.init_db()
    load_model_key()
    image_path, source_path = Path(args.image), Path(args.source)
    crop, provenance = _crop_chart_candidate(image_path.read_bytes(), image_path.name,
                                              {'id': 'selected', 'box': box, 'page': 1, 'sibling_boxes': []})
    enhanced, enhancement, _ = _enhance_crop_artifacts(crop, provenance['crop_artifact'])
    chart = read_chart_direct(enhanced, chart_id='selected', provider_id=args.provider_id)
    # Persist the image-only result before loading or proposing workbook data.
    output = Path(args.output) / datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    output.mkdir(parents=True, exist_ok=False)
    (output / '原始裁剪.png').write_bytes(crop)
    (output / '增强裁剪.png').write_bytes(enhanced)
    (output / '图读结果.json').write_text(json.dumps(chart, ensure_ascii=False, indent=2), encoding='utf-8')
    (output / '图表.csv').write_text(chart_points_csv(chart), encoding='utf-8-sig')
    blob = source_path.read_bytes()
    try:
        proposal = propose_source_mapping(blob, chart, provider_id=args.provider_id)
    except Exception as exc:
        proposal = {'error': str(exc), 'note': '使用命令行中人工确认的位置'}
    (output / 'AI源表建议.json').write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding='utf-8')
    source = extract_source_rows(blob, args.sheet, args.header, args.category_col, args.value_col)
    with (output / '标准源表.csv').open('w', encoding='utf-8-sig', newline='') as f:
        fields = ['category', 'value', 'sheet', 'category_cell', 'value_cell', 'status']
        writer = csv.DictWriter(f, fieldnames=fields); writer.writeheader(); writer.writerows(source)
    lookup = {}
    for row in source:
        lookup.setdefault(row['category'].strip().casefold(), []).append(row)
    comparison = []
    category_counts = {}
    for point in chart['points']:
        key = point['category'].strip().casefold()
        category_counts[key] = category_counts.get(key, 0) + 1
    for point in chart['points']:
        key = point['category'].strip().casefold()
        candidates = lookup.get(key, [])
        value = point.get('value')
        matched = (bool(key) and category_counts[key] == 1 and not point.get('series', '').strip()
                   and len(candidates) == 1 and candidates[0]['value'] is not None and value is not None)
        delta = value - candidates[0]['value'] if matched else None
        comparison.append({'category': point['category'], 'image_value': value,
                           'source_value': candidates[0]['value'] if len(candidates) == 1 else None,
                           'sheet': args.sheet, 'source_cell': candidates[0]['value_cell'] if len(candidates) == 1 else '',
                           'difference': delta, 'result': ('符合' if abs(delta) <= args.tolerance else '差异') if matched else '待确认'})
    with (output / '对照结果.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=['category','image_value','source_value','sheet','source_cell','difference','result'])
        writer.writeheader(); writer.writerows(comparison)
    report = {'image': str(image_path.resolve()), 'source': str(source_path.resolve()), 'box': box,
              'enhancement': enhancement.get('status'), 'source_mapping': {'sheet': args.sheet, 'header': args.header,
              'category_col': args.category_col, 'value_col': args.value_col}, 'tolerance': args.tolerance,
              'identified': len(chart['points']), 'matched': sum(x['result'] == '符合' for x in comparison),
              'note': '仅比较识别到的单系列点及数值，单位须人工核对；未提供人工完整点清单时不能计算完整准确率。'}
    (output / '说明.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('结果目录：', output.resolve())
    print('识别点数：', len(chart['points']), '误差范围内：', report['matched'])
    print(report['note'])


if __name__ == '__main__':
    main()
