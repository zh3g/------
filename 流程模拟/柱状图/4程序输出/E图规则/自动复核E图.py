"""Re-read the published E panel from pixels before opening the source workbook."""
import csv
import hashlib
import json
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from openpyxl import load_workbook


HERE = Path(__file__).resolve().parent
LIMIT = 0.08


def load_rule(name):
    return json.loads((HERE / name).read_text(encoding='utf-8'))


def fit_marker(image, window, color):
    x = window['x_hint_px']
    start, stop = window['y_scan_px']
    edges = []
    for y in range(start, stop):
        scan = image[y, x-11:x+12].astype(float)
        mask = scan[:, 2]-scan[:, 1] > 165 if color == 'pink' else scan[:, 1] < 35
        columns = np.flatnonzero(mask) + x-11
        # Drop error-bar strokes, thick outlines and disconnected fragments.
        if 5 <= len(columns) <= 17 and np.all(np.diff(columns) == 1):
            edges.extend([(columns[0]-.5, y), (columns[-1]+.5, y)])
    if len(edges) < 12:
        raise ValueError(f'散点边界不足：{window}')
    points = np.asarray(edges) - [x, start]
    system = np.column_stack((2*points, np.ones(len(points))))
    fit, _, rank, _ = np.linalg.lstsq(system, np.sum(points**2, axis=1), rcond=None)
    dx, dy, constant = fit
    radius_squared = constant + dx**2 + dy**2
    if rank != 3 or not 36 <= radius_squared <= 100 or abs(dx) > 3:
        raise ValueError(f'散点几何校验失败：{window}')
    return [float(x+dx), float(start+dy)]


def read_pixels(rule):
    blob = (HERE / rule['image']).read_bytes()
    if hashlib.sha256(blob).hexdigest() != rule['image_sha256']:
        raise ValueError('图像与这份 E 图规则不匹配')
    image = cv2.imdecode(np.frombuffer(blob, np.uint8), cv2.IMREAD_COLOR)
    if image is None or list(image.shape[:2][::-1]) != rule['image_size']:
        raise ValueError('无法解码指定的高清图')
    axis = rule['axis']
    x0, x1 = axis['tick_strip_x']
    radius = axis['search_radius_px']
    ticks = {}
    for tick in axis['ticks']:
        y = tick['y_hint_px']
        ys = np.arange(y-radius, y+radius+1)
        weights = 255-np.median(image[ys, x0:x1, 1], axis=1)
        if weights.max() < 150:
            raise ValueError(f'无法定位刻度 {tick["value"]}')
        ticks[tick['value']] = float(np.average(ys, weights=weights))
    scale = (ticks[-.5]-ticks[1.5])/2
    if scale <= 0 or any(abs(y-(ticks[0]-scale*value)) > 1.5 for value, y in ticks.items()):
        raise ValueError('纵轴刻度不一致')
    readings = {}
    for group in rule['groups']:
        key = group['category'], group['series']
        centers = [fit_marker(image, window, group['color']) for window in group['replicate_windows']]
        if key in readings or len(centers) != 3:
            raise ValueError(f'重复分组或散点数不正确：{key}')
        values = [(ticks[0]-point[1])/scale for point in centers]
        readings[key] = {'centers_xy_px': centers, 'replicate_values': values, 'image_mean': float(np.mean(values))}
    return ticks, readings


def main():
    ticks, readings = read_pixels(load_rule('E图_自动散点读取规则.json'))
    rule = load_rule('E图_源表读取规则.json')
    workbook = load_workbook(HERE.parents[1] / rule['file'], read_only=True, data_only=True)
    rows = []
    try:
        sheet = workbook[rule['sheet']]
        source_keys = {(group['category'], group['series']) for group in rule['groups']}
        if source_keys != readings.keys() or len(source_keys) != len(rule['groups']):
            raise ValueError('图片与源表分组不匹配')
        for group in rule['groups']:
            key = group['category'], group['series']
            label = str(sheet[group['label_cell']].value)
            if sheet[group['figure_cell']].value != '1E' or not all(part in label for part in key):
                raise ValueError(f'源表图号或标签不匹配：{group["cell"]}')
            source = float(sheet[group['cell']].value)
            reading = readings[key]
            error = abs(reading['image_mean']-source)/abs(source)
            rows.append(dict(category=key[0], series=key[1], **reading, source_mean=source,
                             source_cell=group['cell'], relative_error=error, passed=error <= LIMIT))
    finally:
        workbook.close()
    out = HERE / datetime.now().strftime('自动复核_%Y%m%d_%H%M%S_%f')
    out.mkdir()
    fields = ['category', 'series', 'image_mean', 'source_mean', 'source_cell', 'relative_error', 'passed']
    with (out / 'E图逐项比较.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    passed = sum(r['passed'] for r in rows)
    summary = {'relative_limit': LIMIT, 'passed': passed, 'total': len(rows), 'ticks_y_px': ticks, 'rows': rows}
    (out / 'E图自动复核.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    for row in rows:
        print(f'{row["category"]} {row["series"]} {row["image_mean"]:.5f} / {row["source_mean"]:.5f} 误差 {row["relative_error"]:.2%}')
    print(f'{passed}/{len(rows)} 通过\n{out}')
    return 0 if passed == len(rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())
