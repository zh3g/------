"""Read a zero-crossing bar plot when dots and capped whiskers identify the mean."""
from itertools import combinations

import cv2
import numpy as np

from .units import parse_number, parse_ratio


def _measure_group(ink, x, pitch, top, bottom, tip, zero):
    """Measure caps at both wings, away from the dot and the vertical stem."""
    radius = round(.42 * pitch)
    band = ink[top:bottom, x-radius:x+radius+1]
    if band.shape[1] != 2*radius+1:
        return None
    columns = np.arange(band.shape[1]) - radius
    offset = np.abs(columns) / pitch
    wings = (.11 <= offset) & (offset <= .15)
    shoulders = (.20 <= offset) & (offset <= .25)
    if min(np.sum(wings), np.sum(shoulders)) < 4:
        return None
    contrast = []
    for side in (columns < 0, columns > 0):
        outside = np.median(band[:, shoulders & side], axis=1)
        inside = np.median(band[:, wings & side], axis=1)
        contrast.append(outside - inside)
    strength = np.minimum(*contrast)
    hits = np.flatnonzero(strength >= 24)
    runs = np.split(hits, np.flatnonzero(np.diff(hits) != 1) + 1)
    caps = [float(np.average(g, weights=strength[g]) + top) for g in runs
            if 1 <= len(g) <= max(3, .10*pitch)]

    # Cores thicker than the pen stroke distinguish individual point symbols
    # from the stem and caps. Exclude the corners of the rectangular bar.
    distance = cv2.distanceTransform((band < 92).astype('uint8'), cv2.DIST_L2, 5)
    _, labels, stats, _ = cv2.connectedComponentsWithStats((distance > .051*pitch).astype('uint8'))
    dots = []
    for label, (left, y, width, height, _) in enumerate(stats[1:], 1):
        if min(width, height) < 2 or max(width, height) >= .22*pitch:
            continue
        region = np.s_[y:y+height, left:left+width]
        core = labels[region] == label
        distances = distance[region]
        peak = np.max(distances[core])
        yy, xx = np.where(core & (distances > peak-.35))
        # A sampled disk radius can lose a fraction of a pixel at native resolution.
        if peak + .35 >= .065*pitch and abs(xx.mean()+left-radius) < .265*pitch:
            dots.append(float(top+y+yy.mean()))
    if len(dots) < 3:
        return None
    mean, median, sd = np.mean(dots), np.median(dots), np.std(dots, ddof=1)
    center = np.min(band[:, offset <= .025], axis=1)
    # A jittered dot can cover one side of the stem inside the bar.
    background = np.maximum(*(np.median(band[:, shoulders & side], axis=1)
                              for side in (columns < 0, columns > 0)))
    stem = background - center >= 24
    candidates = []
    for upper, lower in combinations(caps, 2):
        midpoint, half = (upper+lower)/2, (lower-upper)/2
        if half < .12*pitch or abs(midpoint-mean) > max(2, .033*pitch):
            continue
        if abs(half-sd) > max(2, .085*half):
            continue
        if abs(midpoint-(tip if tip is not None else zero)) > .085*pitch:
            continue
        if stem[round(upper)-top:round(lower)-top+1].mean() < .66:
            continue
        candidates.append(dict(cap_y_px=[round(upper, 2), round(lower, 2)],
                               center_y_px=midpoint, dot_count=len(dots),
                               dot_mean_y_px=round(float(mean), 2),
                               distinguishes_median=bool(abs(midpoint-median) > .07*pitch)))
    return candidates[0] if len(candidates) == 1 else None


def refine_zero_crossing_means(image, points, frame):
    """Require independent agreement across the panel before filling a hidden tip."""
    h, w = image.shape[:2]
    zero = frame.get("bar_origin_px")
    if zero is None or len(points) < 3:
        return False
    xs = [parse_ratio(p.get("position_x_ratio")) for p in points]
    if any(x is None or not 0 < x < 1 for x in xs):
        return False
    xs = [round(x*w) for x in xs]
    gaps = np.diff(sorted(xs))
    pitch = float(np.median(gaps))
    left, right = frame["x_plot_span"]
    if pitch < 40 or min(gaps) < .85*pitch or max(gaps) > 1.15*pitch or not left < min(xs) < max(xs) < right:
        return False
    top, bottom = max(0, int(frame["y_top_spine"])), min(h, int(frame["y_baseline"]))
    if bottom <= top or not top < zero < bottom:
        return False
    ink = image.min(axis=2).astype(np.float32)
    measurements = []
    visible_confirmations = 0
    for x, point in zip(xs, points):
        if parse_number(point.get("printed_value")) is not None:
            return False
        tip = parse_ratio(point.get("cv_position_y_ratio"))
        hint = parse_ratio(point.get("position_y_ratio"))
        if tip is None and hint is not None and abs(hint*h-zero) > .085*pitch:
            return False
        measurement = _measure_group(ink, x, pitch, top, bottom, tip*h if tip is not None else None, zero)
        if measurement is None:
            return False
        visible_confirmations += int(tip is not None and measurement["distinguishes_median"])
        measurements.append(measurement)
    if visible_confirmations < 2:
        return False
    for point, measurement in zip(points, measurements):
        ratio = round(measurement["center_y_px"] / h, 7)
        point.pop("category_anchor", None)
        point.update(position_y_ratio=ratio, cv_position_y_ratio=ratio, review_status="ok",
                     value_source="axis_position", whisker_measurement=measurement,
                     note=f"上下误差棒端帽中点与图上 {measurement['dot_count']} 个散点的均值相符，按端帽中点估读。")
        if point.get("confidence") in ("low", None):
            point["confidence"] = "medium"
    return True
