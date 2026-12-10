"""一张裁剪图里可能并排或上下叠着多张饼图。

本模块先用确定性的彩色圆盘检测找出各张饼图的圆盘，再按圆盘中心的中点把整张
裁剪图切成互不重叠的条带（每条带保留自己饼图周围的标签文字），最后逐条调用
``read_pie_chart`` 并把结果合并成一张 chart：每个扇区的 ``series`` 记为该饼图的
标题，便于前端区分是第几张饼。圆盘少于两个时退回单张饼图的原有逻辑。
"""

from __future__ import annotations

from typing import Any

MIN_DISK_SIDE = 36          # 圆盘最短边像素下限
MIN_AREA_RATIO = 0.004      # 圆盘面积占整图的下限
MIN_FILL_RATIO = 0.32       # 连通域填充率下限（圆约 0.785，环形饼图更低）
SIZE_TOLERANCE = 0.45       # 面积彼此相差不超过 45% 视为同类饼图
OVERLAP_TOLERANCE = 0.35    # 框重叠比例超过该值认为是同一个圆盘


def _decode(png_bytes: bytes):
    import cv2
    import numpy as np

    buffer = np.frombuffer(png_bytes, dtype=np.uint8)
    return cv2.imdecode(buffer, cv2.IMREAD_COLOR)


def _disk_boxes(bgr) -> list[tuple[int, int, int, int]]:
    """返回疑似饼图圆盘的像素框，按左上到右下排序。"""
    import cv2
    import numpy as np

    height, width = bgr.shape[:2]
    if width < 80 or height < 80:
        return []
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    saturation = hsv[:, :, 1].astype(int)
    value = hsv[:, :, 2].astype(int)
    mask = ((saturation > 55) & (value > 45)).astype(np.uint8)
    kernel = int(max(3, min(15, round(min(height, width) * 0.012)))) | 1
    merged = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((kernel, kernel), np.uint8))
    merged = cv2.morphologyEx(merged, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(merged, connectivity=8)
    boxes: list[tuple[int, int, int, int]] = []
    for index in range(1, count):
        x, y, box_w, box_h, area = (int(v) for v in stats[index])
        if box_w < MIN_DISK_SIDE or box_h < MIN_DISK_SIDE:
            continue
        if area / float(width * height) < MIN_AREA_RATIO:
            continue
        if not 0.6 <= box_w / float(box_h) <= 1.7:
            continue
        if area / float(box_w * box_h) < MIN_FILL_RATIO:
            continue
        boxes.append((x, y, x + box_w, y + box_h))
    boxes.sort(key=lambda box: (box[1], box[0]))
    return boxes


def _overlap_ratio(first, second) -> float:
    inter_x = max(0, min(first[2], second[2]) - max(first[0], second[0]))
    inter_y = max(0, min(first[3], second[3]) - max(first[1], second[1]))
    if not inter_x or not inter_y:
        return 0.0
    inter = inter_x * inter_y
    area_first = max(1, (first[2] - first[0]) * (first[3] - first[1]))
    area_second = max(1, (second[2] - second[0]) * (second[3] - second[1]))
    return inter / float(min(area_first, area_second))


def _similar_pies(boxes: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """只保留尺寸接近的圆盘；把重叠的重复检测合并成一个。"""
    kept: list[tuple[int, int, int, int]] = []
    for box in sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True):
        if any(_overlap_ratio(box, other) > OVERLAP_TOLERANCE for other in kept):
            continue
        kept.append(box)
    if len(kept) < 2:
        return []
    areas = [(b[2] - b[0]) * (b[3] - b[1]) for b in kept]
    mean = sum(areas) / float(len(areas))
    similar = [b for b, area in zip(kept, areas) if abs(area - mean) / mean <= SIZE_TOLERANCE]
    return sorted(similar, key=lambda b: (b[1], b[0]))


def split_pie_strips(png_bytes: bytes) -> list[tuple[int, int, int, int]]:
    """把裁剪图切成每张饼图一条条带；不足两张饼图时返回空列表。"""
    bgr = _decode(png_bytes)
    if bgr is None or bgr.size == 0:
        return []
    height, width = bgr.shape[:2]
    boxes = _similar_pies(_disk_boxes(bgr))
    if len(boxes) < 2:
        return []
    centers = [((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) for b in boxes]
    spread_x = max(c[0] for c in centers) - min(c[0] for c in centers)
    spread_y = max(c[1] for c in centers) - min(c[1] for c in centers)
    strips: list[tuple[int, int, int, int]] = []
    if spread_x >= spread_y:
        ordered = sorted(zip(centers, boxes), key=lambda item: item[0][0])
        cuts = [0]
        for left, right in zip(ordered, ordered[1:]):
            cuts.append(int(round((left[0][0] + right[0][0]) / 2.0)))
        cuts.append(width)
        for index in range(len(ordered)):
            strips.append((max(0, cuts[index]), 0, min(width, cuts[index + 1]), height))
    else:
        ordered = sorted(zip(centers, boxes), key=lambda item: item[0][1])
        cuts = [0]
        for top, bottom in zip(ordered, ordered[1:]):
            cuts.append(int(round((top[0][1] + bottom[0][1]) / 2.0)))
        cuts.append(height)
        for index in range(len(ordered)):
            strips.append((0, max(0, cuts[index]), width, min(height, cuts[index + 1])))
    return [strip for strip in strips if strip[2] - strip[0] >= 60 and strip[3] - strip[1] >= 60]


def read_multi_pie(image_bytes: bytes, *, chart_id="chart", provider_id=None) -> dict[str, Any]:
    """读一张或多张饼图，返回带 ``pies`` 元信息的合并 chart。

    单张饼图时行为与 ``read_pie_chart`` 完全一致，只是多一个 ``pies`` 字段。
    """
    import cv2
    from .general_chart_reader import read_pie_chart

    strips = split_pie_strips(image_bytes)
    if not strips:
        chart = read_pie_chart(image_bytes, chart_id=chart_id, provider_id=provider_id)
        chart["pies"] = [{
            "index": 1,
            "title": chart.get("chart_title") or "饼图1",
            "slice_count": len(chart.get("points") or []),
        }]
        return chart

    bgr = _decode(image_bytes)
    height, width = bgr.shape[:2]
    pies: list[dict[str, Any]] = []
    failures: list[str] = []
    for index, strip in enumerate(strips, start=1):
        x0, y0, x1, y1 = strip
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(width, x1), min(height, y1)
        if x1 - x0 < 60 or y1 - y0 < 60:
            continue
        crop = bgr[y0:y1, x0:x1]
        ok, buffer = cv2.imencode(".png", crop)
        if not ok:
            failures.append("第 %d 张饼图裁剪失败" % index)
            continue
        try:
            sub = read_pie_chart(buffer.tobytes(), chart_id="%s-pie%d" % (chart_id, index),
                                 provider_id=provider_id)
        except Exception as exc:  # 单张失败不影响其他饼图
            failures.append("第 %d 张饼图读取失败：%s" % (index, exc))
            continue
        title = (sub.get("chart_title") or "").strip() or "饼图%d" % index
        for point in sub.get("points") or []:
            point["series"] = title
        pies.append({"index": index, "title": title, "box": [x0, y0, x1, y1],
                     "geometry": sub.get("geometry"), "points": sub.get("points") or []})

    if not pies:
        raise ValueError("；".join(failures) or "多饼图读取失败")

    points: list[dict[str, Any]] = []
    for pie in pies:
        points.extend(pie["points"])
    merged = {
        "chart_id": str(chart_id),
        "chart_type": "pie",
        "chart_title": " / ".join(pie["title"] for pie in pies),
        "value_name": "占比",
        "value_unit": "%",
        "geometry": pies[0].get("geometry"),
        "pies": [{"index": pie["index"], "title": pie["title"],
                  "box": pie["box"], "slice_count": len(pie["points"])} for pie in pies],
        "points": points,
    }
    if failures:
        merged["warnings"] = failures
    return merged
