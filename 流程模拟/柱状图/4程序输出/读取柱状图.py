"""根据纯看图生成的 B 子图读取规则，执行裁剪、轻量增强、OpenCV 精修与线性标定，输出图表读数 CSV 与检测预览。"""
import copy
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
SIMULATION = HERE.parent
PROJECT = SIMULATION.parent.parent
sys.path.insert(0, str(PROJECT))

from backend.chart_upload import chart_data_csv
from backend.cwh_integration import read_observation
from backend.cwh_reader.enhance import enhance_image


def _load_font(size: int):
    for candidate in (
        'C:/Windows/Fonts/msyh.ttc',
        'C:/Windows/Fonts/simhei.ttf',
        'C:/Windows/Fonts/arial.ttf',
    ):
        path = Path(candidate)
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _render_preview(enhanced_bytes: bytes, observation: dict, rows: list[dict], out_path: Path) -> None:
    """在增强子图上叠加绘制纵轴主干、刻度线、基线、VLM 初值与 CV 精修柱顶标定结果。"""
    with tempfile.TemporaryDirectory(prefix='bar-preview-') as temp:
        tmp_img = Path(temp) / 'enhanced.png'
        tmp_img.write_bytes(enhanced_bytes)
        base = Image.open(tmp_img).convert('RGB')

    w, h = base.size
    banner_h = 84
    canvas = Image.new('RGB', (w, h + banner_h), (248, 250, 252))
    canvas.paste(base, (0, banner_h))
    draw = ImageDraw.Draw(canvas)

    font_title = _load_font(20)
    font_sub = _load_font(14)
    font_tag = _load_font(15)

    draw.rectangle([0, 0, w, banner_h - 1], fill=(241, 245, 249), outline=(203, 213, 225))
    draw.text((14, 10), 'Panel B 柱状图检测与 OpenCV 精修预览', fill=(15, 23, 42), font=font_title)
    draw.text((14, 38), '青线: 纵轴主干/刻度   绿虚线: 0 基线   橙点: VLM初值   红标: CV精修柱顶   紫标: VLM定位', fill=(51, 65, 85), font=font_sub)
    cv_info = observation.get('cv_refinement') or {}
    summary = (
        f"图像: {w}×{h} (cwh-auto 2x) | 精修刻度: {cv_info.get('ticks_refined', 0)}/6 | "
        f"CV精修柱顶: {cv_info.get('points_refined', 0)}/{len(rows)}"
    )
    draw.text((14, 60), summary, fill=(30, 64, 175), font=font_sub)

    axis_cv = (cv_info.get('axes') or {}).get('') or {}
    x_spine = int(round(axis_cv.get('x_spine', w * 0.25)))
    y_top_spine = int(round(axis_cv.get('y_top_spine', h * 0.17))) + banner_h
    y_bot_spine = int(round(axis_cv.get('y_bot_spine', h * 0.69))) + banner_h
    x_right = int(round((axis_cv.get('x_plot_span') or [x_spine, int(w * 0.94)])[1]))

    # 纵轴主干
    draw.line([(x_spine, y_top_spine), (x_spine, y_bot_spine)], fill=(2, 132, 199), width=3)

    # 纵轴刻度线与数值标签
    for tick in (observation.get('y_axis') or {}).get('ticks') or []:
        y_px = int(round(float(tick['y_ratio']) * h)) + banner_h
        val = tick['value']
        is_base = (val == 0)
        color = (22, 163, 74) if is_base else (14, 165, 233)
        if is_base:
            for sx in range(x_spine, x_right, 12):
                draw.line([(sx, y_px), (min(sx + 7, x_right), y_px)], fill=color, width=2)
        else:
            for sx in range(x_spine, x_right, 16):
                draw.line([(sx, y_px), (min(sx + 5, x_right), y_px)], fill=(186, 230, 253), width=1)
        draw.line([(x_spine - 10, y_px), (x_spine + 8, y_px)], fill=color, width=3)

    # 每根柱子标注
    points = observation.get('points') or []
    for idx, (pt, row) in enumerate(zip(points, rows)):
        x_px = int(round(float(pt['position_x_ratio']) * w))
        y_final = int(round(float(pt['position_y_ratio']) * h)) + banner_h
        y_vlm = int(round(float(pt.get('vlm_position_y_ratio', pt['position_y_ratio'])) * h)) + banner_h
        refined = pt.get('cv_position_y_ratio') is not None

        # VLM 初始位置（橙色小圆点）
        draw.ellipse([x_px - 4, y_vlm - 4, x_px + 4, y_vlm + 4], fill=(249, 115, 22), outline=(154, 52, 18))

        # 最终柱顶横线与中心十字
        top_color = (220, 38, 38) if refined else (124, 58, 237)
        draw.line([(x_px - 22, y_final), (x_px + 22, y_final)], fill=top_color, width=3)
        draw.line([(x_px, y_final - 7), (x_px, y_final + 7)], fill=top_color, width=2)

        # 读数标签（错开高度避免重叠）
        val = row.get('chart_value')
        label = f"{val:.1f}%" if val is not None else 'review'
        tag = f"#{idx + 1} {label}" + (' [CV]' if refined else '')
        bbox = draw.textbbox((0, 0), tag, font=font_tag)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        dy = -34 if idx % 2 == 0 else -58
        dx = 0
        if idx == 4:
            dy, dx = -34, -18
        elif idx == 5:
            dy, dx = -68, 8
        tx = max(6, min(w - tw - 10, x_px - tw // 2 + dx))
        ty = max(banner_h + 6, y_final + dy)
        draw.line([(x_px, y_final - 3), (x_px, ty + th + 2)], fill=top_color, width=1)
        draw.rectangle([tx - 4, ty - 2, tx + tw + 4, ty + th + 2], fill=(255, 255, 255), outline=top_color, width=2)
        draw.text((tx, ty), tag, fill=top_color, font=font_tag)

    canvas.save(out_path, format='PNG')


def main():
    rule_path = HERE / 'AI给Python的读取规则.json'
    rules = json.loads(rule_path.read_text(encoding='utf-8'))
    image_path = SIMULATION / rules['图片']

    image_bgr = cv2.imdecode(np.fromfile(str(image_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image_bgr is None or [image_bgr.shape[1], image_bgr.shape[0]] != rules['图片尺寸']:
        raise ValueError('原图读取失败或尺寸与规则不一致')

    x1, y1, x2, y2 = rules['裁剪像素范围_xyxy']
    crop_bgr = image_bgr[y1:y2, x1:x2]
    crop_out = SIMULATION / '2程序输出' / f"裁剪子图_{rules['子图']}.png"
    ok, encoded_crop = cv2.imencode('.png', crop_bgr)
    if not ok:
        raise RuntimeError('裁剪子图 PNG 编码失败')
    encoded_crop.tofile(str(crop_out))

    output = HERE / datetime.now().strftime('图表CSV_%Y%m%d_%H%M%S_%f')
    output.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='bar-enhance-') as temp:
        enh_meta = enhance_image(crop_out, Path(temp), preset=rules.get('增强预设', 'auto'))
        enhanced_bytes = Path(enh_meta['enhanced_path']).read_bytes()

    enhanced_out = output / f"增强子图_{rules['子图']}.png"
    enhanced_out.write_bytes(enhanced_bytes)

    observation_input = copy.deepcopy(rules['观察结果'])
    chart_id = observation_input.get('panel_id') or 'p1-panel-2'
    rows, _readings, refined_observation = read_observation(enhanced_bytes, chart_id, observation_input)

    chart_csv_text = chart_data_csv(rows)
    (output / '图表读数.csv').write_text(chart_csv_text, encoding='utf-8-sig', newline='')

    preview_path = HERE / '检测预览.png'
    _render_preview(enhanced_bytes, refined_observation, rows, preview_path)

    ticks = (refined_observation.get('y_axis') or {}).get('ticks') or []
    img_h = (refined_observation.get('cv_refinement') or {}).get('image_size', {}).get('height') or 928
    top_tick = min(ticks, key=lambda t: t['y_ratio'])
    bot_tick = max(ticks, key=lambda t: t['y_ratio'])
    pixel_span = (bot_tick['y_ratio'] - top_tick['y_ratio']) * img_h
    value_per_px = abs(top_tick['value'] - bot_tick['value']) / pixel_span if pixel_span > 0 else None

    metadata = {
        'panel_label': rules['子图'],
        'chart_id': chart_id,
        'chart_type': refined_observation.get('chart_type'),
        'image': rules['图片'],
        'crop_file': f"2程序输出/{crop_out.name}",
        'enhanced_file': f"4程序输出/{output.name}/{enhanced_out.name}",
        'preview_file': '4程序输出/检测预览.png',
        'rule': '4程序输出/AI给Python的读取规则.json',
        'crop_pixel_box': rules['裁剪像素范围_xyxy'],
        'crop_size': [int(crop_bgr.shape[1]), int(crop_bgr.shape[0])],
        'enhanced_size': [
            (refined_observation.get('cv_refinement') or {}).get('image_size', {}).get('width'),
            img_h,
        ],
        'enhancement_steps': enh_meta.get('steps', []),
        'value_per_px': value_per_px,
        'cv_refinement': refined_observation.get('cv_refinement'),
        'refined_observation': refined_observation,
        'chart_rows': rows,
        '说明': '只依据原图、裁剪增强图与纯看图规则提取，经 OpenCV 刻度与柱顶精修后按线性纵轴换算；全过程不接触 Excel 源表数据。',
    }
    (output / '图表读取信息.json').write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    print(output)


if __name__ == '__main__':
    main()
