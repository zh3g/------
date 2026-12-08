"""Create the final C/D/F review table and point markers from the saved runs."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import cv2

WORK = Path(__file__).resolve().parent
ROOT = WORK.parent
INPUT = ROOT / '1用户输入'


def read(name):
    return json.loads((WORK / name).read_text(encoding='utf-8'))


def main():
    panels = {'C': [.5, .19, 1, .49], 'D': [0, .49, 1, .75], 'F': [.5, .75, 1, 1]}
    image = cv2.imread(str(INPUT / '673995v2_fig1.png'))
    height, width = image.shape[:2]
    summary = {}
    rows = []
    for panel in 'CDF':
        data = read(f'{panel}_run_summary.json')
        metric = data['metric']
        mark = cv2.imread(str(WORK / f'{panel}_crop.png'))
        source = read(f'{panel}_source_rule.json')
        summary[panel] = {
            **{key: metric[key] for key in ('state', 'numerator', 'denominator', 'display',
                                             'relative_tolerance', 'near_zero_absolute_tolerance',
                                             'tolerance_rule')},
            'ai_expected_image_points': data['chart_count'],
            'detected_image_points': len(data['markings']),
            'missing_image_points': data['chart_count'] - len(data['markings']),
            'source_rule_points': data['source_count'],
            'unmapped_image_points': metric.get('unmapped_chart_count'),
            'source_sheet': source['sheet'],
            'series_rows': {group['name']: {
                'row_start': group['row_start'], 'row_end': group['row_end'],
                'value_columns': group['value_columns'], 'aggregate': group['aggregate']}
                for group in source['series']},
        }
        if mark is not None:
            for index, point in enumerate(data['markings'], start=1):
                cv2.circle(mark, (int(round(point['x'])), int(round(point['y']))), 10, (30, 30, 230), 2)
                cv2.putText(mark, str(index), (int(round(point['x'])) + 10, int(round(point['y'])) - 8),
                            cv2.FONT_HERSHEY_SIMPLEX, .45, (30, 30, 230), 1, cv2.LINE_AA)
            cv2.imwrite(str(WORK / f'{panel}_marked.png'), mark)
        for row in data['comparison']:
            if row.get('comparison_status'):
                rows.append({
                    '子图': panel, '横轴': row.get('category'), '系列': row.get('series'),
                    '图像读数': row.get('chart_value'), '源表均值': row.get('value'),
                    '绝对误差': row.get('absolute_error'), '相对误差': row.get('relative_error'),
                    '图像像素': json.dumps(row.get('chart_position'), ensure_ascii=False),
                    '源表单元格': f"{row.get('source_sheet')}!{row.get('source_cell')}",
                    '容差': (row.get('tolerance') or {}).get('absolute_limit'),
                    '结果': row.get('comparison_status'), '说明': row.get('comparison_reason') or row.get('reason'),
                    '图像点状态': row.get('chart_read_status'), '源表行状态': row.get('status'),
                })
    fields = ['子图', '横轴', '系列', '图像读数', '源表均值', '绝对误差', '相对误差',
              '图像像素', '源表单元格', '容差', '结果', '说明', '图像点状态', '源表行状态']
    with (WORK / 'CDF_逐点核验.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    (WORK / 'CDF_核验汇总.json').write_text(
        json.dumps({'panels': summary, 'note': '图像规则由AI生成；像素找点、坐标换算、源表单元格读取和比较均由Python完成。'},
                   ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
