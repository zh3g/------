"""仅用原图红蓝色像素的连通分量提取有限框；每次运行写入新的输出目录。
依赖：pip install numpy opencv-python
运行：python 连通色块有限框提取_独立版.py
像素框采用闭区间；绘图区规则采用 Python 半开区间。密集子块不是散点个数。
"""
import csv
import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
RULE = HERE / '读取规则_高精度.json'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--box-size', type=int)
    args = parser.parse_args()
    rules = json.loads(RULE.read_text(encoding='utf-8'))
    image_path = Path(rules['图片'])
    image = cv2.imdecode(np.fromfile(str(image_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or [image.shape[1], image.shape[0]] != rules['图片尺寸']:
        raise ValueError('图片不可读或尺寸不符')
    x0, y0, x1, y1 = map(int, rules['绘图区像素范围_xyxy'])
    if not (0 <= x0 < x1 <= image.shape[1] and 0 <= y0 < y1 <= image.shape[0]):
        raise ValueError('绘图区越界')
    settings = rules['检测参数']
    minimum = int(settings['最小色块像素数'])
    max_area = int(settings['单点面积上限'])
    max_side = int(settings['单点边长上限'])
    box_size = args.box_size if args.box_size is not None else max_side
    if box_size < 1:
        raise ValueError('方框边长必须大于零')
    axes = [np.polyfit([t['像素'] for t in rules[key]], [t['数值'] for t in rules[key]], 1)
            for key in ('横轴刻度', '纵轴刻度')]
    crop = image[y0:y1, x0:x1]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    masks = [('蓝色', cv2.inRange(hsv, (90, 70, 45), (135, 255, 255))),
             ('红色', cv2.inRange(hsv, (0, 80, 60), (10, 255, 255)) |
              cv2.inRange(hsv, (170, 80, 60), (179, 255, 255)))]
    rows = []
    component_counts = Counter()
    ignored = Counter()
    dense_counts = Counter()
    for color, mask in masks:
        n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        for cid in range(1, n):
            sx, sy, w, h, area = map(int, stats[cid])
            if area < minimum:
                ignored[color] += 1
                continue
            component_counts[color] += 1
            dense = area > max_area or max(w, h) > max_side
            if dense:
                dense_counts[color] += 1
            # Oversized connected components are spatially partitioned into bounded
            # cells, then each cell's 8-connected fragments are retained, including
            # fragments smaller than minimum. This is not a separation of true dots.
            step = box_size
            for ty in range(sy, sy + h, step):
                for tx in range(sx, sx + w, step):
                    piece = (labels[ty:min(ty + step, sy + h), tx:min(tx + step, sx + w)] == cid).astype(np.uint8)
                    if not piece.any():
                        continue
                    count, sublabels, _, _ = cv2.connectedComponentsWithStats(piece, 8)
                    for k in range(1, count):
                        yy, xx = np.where(sublabels == k)
                        px = xx + tx + x0
                        py = yy + ty + y0
                        xmin, xmax = int(px.min()), int(px.max())
                        ymin, ymax = int(py.min()), int(py.max())
                        cx, cy = float(px.mean()), float(py.mean())
                        xvals = sorted(float(np.polyval(axes[0], p)) for p in (xmin, xmax))
                        yvals = sorted(float(np.polyval(axes[1], p)) for p in (ymin, ymax))
                        rows.append({'编号': len(rows) + 1, '颜色': color, '类型': '色块分块' if dense else '独立色块',
                                     '状态': '密集_有限框分割_非点数' if dense else ('独立色块分块_非点数' if max(w,h) > box_size else '独立色块_候选'),
                                     '原连通分量ID': f'{color}_{cid}', '原连通分量面积': area,
                                     '框左X': xmin, '框上Y': ymin, '框右X': xmax, '框下Y': ymax,
                                     '色块像素数': len(px), '中心X像素': round(cx, 4), '中心Y像素': round(cy, 4),
                                     '横轴下限': round(xvals[0], 6), '横轴上限': round(xvals[1], 6),
                                     '纵轴下限': round(yvals[0], 6), '纵轴上限': round(yvals[1], 6),
                                     '中心横轴值': round(float(np.polyval(axes[0], cx)), 6),
                                     '中心纵轴值': round(float(np.polyval(axes[1], cy)), 6)})
    # Atomic mkdir ensures that neither previous results nor unrelated files are overwritten.
    base = datetime.now().strftime('有限框提取_%Y%m%d_%H%M%S_%f')
    out = HERE / base
    out.mkdir(exist_ok=False)
    fields = ['编号', '颜色', '类型', '状态', '原连通分量ID', '原连通分量面积',
              '框左X', '框上Y', '框右X', '框下Y', '色块像素数', '中心X像素', '中心Y像素',
              '横轴下限', '横轴上限', '纵轴下限', '纵轴上限', '中心横轴值', '中心纵轴值']
    with (out / '色块有限框.csv').open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    left, top, right, bottom = map(int, rules['预览范围_xyxy'])
    if not (0 <= left <= x0 and 0 <= top <= y0 and x1 <= right <= image.shape[1] and y1 <= bottom <= image.shape[0]):
        raise ValueError('预览范围无效')
    zoom = 3
    preview = cv2.resize(image[top:bottom, left:right], None, fx=zoom, fy=zoom, interpolation=cv2.INTER_NEAREST)
    for r in rows:
        p1 = ((r['框左X'] - left) * zoom, (r['框上Y'] - top) * zoom)
        p2 = ((r['框右X'] - left + 1) * zoom - 1, (r['框下Y'] - top + 1) * zoom - 1)
        # Green = independent, orange = dense partition (regardless of source color).
        cv2.rectangle(preview, p1, p2, (0, 140, 255) if r['类型'] == '色块分块' else (0, 200, 0), 1)
    ok, buf = cv2.imencode('.png', preview)
    if not ok:
        raise RuntimeError('PNG 编码失败')
    with (out / '原图C有限框预览.png').open('xb') as f:
        f.write(buf.tobytes())
    summary = {'输入规则': str(RULE), '输入图片': str(image_path), '绘图区_xyxy_半开': [x0, y0, x1, y1],
               '预览范围_xyxy_半开': [left, top, right, bottom], '预览放大倍数': zoom,
               'HSV阈值_OpenCV': {'蓝': [[90, 70, 45], [135, 255, 255]], '红': [[[0, 80, 60], [10, 255, 255]], [[170, 80, 60], [179, 255, 255]]]},
               '最小原分量像素数': minimum, '单点面积上限': max_area, '有限框边长上限': box_size,
               '连通性': 8, '保留原分量数': dict(component_counts), '忽略过小原分量数': dict(ignored),
               '密集原分量数': dict(dense_counts), '输出框数': len(rows), '状态数': dict(Counter(r['状态'] for r in rows)),
               '像素框': '原图像素中心坐标，左右上下均闭区间；色块质心为被保留像素平均值',
               '预览图例': '绿色框=独立色块；橙色框=密集分块；框绘制在原图C的预览裁剪上',
               '限制': '仅依据色彩阈值和连通性；超大分量按网格及连通性分割，不能代表真实散点数；遮挡和异色覆盖无法恢复；横纵轴由规则刻度线性拟合。'}
    with (out / '运行说明.json').open('x', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(json.dumps({'输出目录': str(out), **summary}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()

