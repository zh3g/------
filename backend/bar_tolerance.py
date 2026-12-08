"""Calibration and absolute acceptance bounds, in the source value's units."""
import math
import os
from statistics import fmean


def linear_scale(ticks):
    """Validate (pixel, value) pairs and fit a straight axis without extrapolation."""
    points = sorted((float(x), float(y)) for x, y in ticks)
    if len(points) < 2 or not all(math.isfinite(n) for pair in points for n in pair):
        raise ValueError("需要至少两个有效的有限刻度")
    dx = [q[0] - p[0] for p, q in zip(points, points[1:])]
    dy = [q[1] - p[1] for p, q in zip(points, points[1:])]
    if min(dx) <= 0 or not (min(dy) > 0 or max(dy) < 0):
        raise ValueError("刻度必须严格单调且坐标不可重复")
    xs, ys = zip(*points)
    cx, cy = fmean(xs), fmean(ys)
    slope = sum((x-cx)*(y-cy) for x, y in points) / sum((x-cx)**2 for x in xs)
    intercept = cy - slope*cx
    span = max(ys) - min(ys)
    if max(abs(slope*x + intercept - y) for x, y in points) > max(abs(slope)*1.5, 0.005*span):
        raise ValueError("刻度偏离线性坐标轴")
    return slope, intercept, span, min(xs), max(xs)


def tolerance(source, method, calibration=None, *, relative=0.05, pixels=None, span_fraction=None):
    pixel_floor = None
    if method == "printed":
        rule = "printed"
    elif calibration is not None:
        if pixels is None:
            pixels = float(os.getenv("CHARTAUDIT_BAR_TOL_PX", "1.5"))
        if span_fraction is None:
            span_fraction = float(os.getenv("CHARTAUDIT_BAR_TOL_SPAN_FRACTION", "0.005"))
        if not all(math.isfinite(v) and v >= 0 for v in (pixels, span_fraction)):
            raise ValueError("柱状图像素和量程容差必须是有限非负数")
        slope, _, span, _, _ = calibration
        pixel_floor, rule = max(pixels*abs(slope), span_fraction*span), "estimated_pixels"
    else:
        rule = "legacy"
    return {"rule": rule, "relative_limit": relative, "absolute_limit": absolute_limit(source, rule, relative, pixel_floor),
            "axis_span": calibration[2] if calibration else None,
            "value_per_px": abs(calibration[0]) if calibration else None,
            "pixel_floor": pixel_floor}


def absolute_limit(source, rule, relative, pixel_floor):
    if rule == "estimated_pixels":
        floor = pixel_floor
    elif rule == "printed":
        floor = 1e-6
    else:
        floor = 0.05 if abs(source) < 1 else 0.0
    return max(relative * abs(source), floor)


def within_limit(error, limit):
    """Include the closed boundary despite subtraction round-off."""
    return error <= limit or math.isclose(error, limit, rel_tol=1e-12, abs_tol=1e-12)


def unit_key(unit):
    key = str(unit or "").strip().replace("µ", "μ").replace("％", "%")
    known = {"percent": "%", "percentage": "%", "百分比": "%", "百分数": "%", "ratio": "ratio"}
    return known.get(key.casefold(), key)


def label_key(label):
    # Preserve scientific notation, signs, separators and non-Latin labels.
    return "".join(str(label or "").casefold().split()).replace("−", "-")
