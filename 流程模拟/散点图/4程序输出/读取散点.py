"""根据预先核对的 C 图规则，从原图独立生成三份区域 CSV。"""
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
SIMULATION = HERE.parent
PROJECT = SIMULATION.parent.parent
sys.path.insert(0, str(PROJECT))
from backend.scatter_coverage import extract_regions


def main():
    rules = json.loads((HERE / 'AI给Python的读取规则.json').read_text(encoding='utf-8'))
    image_path = SIMULATION / '1用户输入' / '565613v4_fig2.png'
    image = cv2.imdecode(np.fromfile(str(image_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or [image.shape[1], image.shape[0]] != rules['图片尺寸']:
        raise ValueError('图片读取失败或尺寸与规则不一致')
    axes = [[{'pixel': tick['像素'], 'value': tick['数值']} for tick in rules[key]]
            for key in ('横轴刻度', '纵轴刻度')]
    box = rules['绘图区像素范围_xyxy']
    short_side = min(box[2] - box[0], box[3] - box[1])
    sizes = [max(1, round(short_side * factor / 304)) for factor in (6, 4, 2)]
    if len(set(sizes)) != len(sizes):
        raise ValueError('绘图区过小，无法区分三种方框尺寸')
    output = HERE / datetime.now().strftime('图表CSV_%Y%m%d_%H%M%S_%f')
    output.mkdir()
    fields = ['id', 'color', 'pixel_box', 'xmin', 'xmax', 'ymin', 'ymax', 'component']
    for size in sizes:
        regions, slopes = extract_regions(image, box, axes, size)
        with (output / f'图表区域_{size}像素.csv').open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for region in regions:
                writer.writerow({**region, 'pixel_box': json.dumps(region['pixel_box'])})
    metadata = {'sizes': sizes, 'slopes': slopes, 'image': str(image_path),
                'rule': str(HERE / 'AI给Python的读取规则.json'),
                '说明': '只依据原图和图像规则提取，密集分块不代表独立点。'}
    (output / '图表读取信息.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    print(output)


if __name__ == '__main__':
    main()
