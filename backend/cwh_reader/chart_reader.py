"""Step 5: VLM chart reading -> structured JSON -> deterministic chart CSV.

Priority rules:
1. If a numerical value is directly printed on the chart, read it directly.
2. Otherwise, ask the VLM for y-axis ticks (value + y_ratio) and each point's
   y_ratio, then calibrate and estimate the numeric value in Python.
3. Uncertain or unreadable points must be marked unknown + review (never guessed).
"""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from . import ai_client
from .config import AIConfig, load_ai_config
from .units import parse_number, parse_ratio, unit_text
from .enhance import _imread_unicode, _imwrite_unicode

CHART_CSV_COLUMNS = [
    "panel_id",
    "category",
    "series",
    "value",
    "x_value",
    "unit",
    "value_source",
    "position_y_ratio",
    "position_x_ratio",
    "confidence",
    "review_status",
    "note",
]

CHART_READ_SYSTEM_PROMPT = """你是一个严谨的科研图表信息提取助手。
你的任务是从给定的单张图表（或已裁剪子图）中提取结构化 JSON 数据，后续由 Python 程序结合像素定位标定坐标轴并生成 CSV。

核心原则（必须严格遵守）：
1. 若图上直接印出了数据标签数字，优先使用 value_source="printed_label" 并给出准确的 printed_value。
2. 若图上没有印出数值标签，不要凭空编造数字！请给出 y_axis.ticks（列出纵轴上**所有可见的主刻度**及其在整张图中的纵向比例位置 y_ratio，精确到 4 位小数，0=图像最顶部，1=图像最底部）；若横轴也是连续数值刻度（如散点图或折线图），请同时给出 x_axis.ticks（scale="linear"，x_ratio 为 0=图像最左端，1=图像最右端）。每个数据点请给出其在**整张图中的像素位置比例** position_x_ratio（0..1）和 position_y_ratio（0..1）（注意：是图像比例坐标，不要填成坐标轴数值！），设置 value_source="axis_position" 和 printed_value=null，由 Python 计算数值。
3. 对于带误差棒的柱状图，position_y_ratio 请尽量指向柱体顶边本身（而非误差棒顶端）。
4. 任何看不清、有遮挡、对数轴无法确定、复合图未拆分或图例与柱子颜色无法对应的数据点，必须标记 value_source="unknown"、review_status="review"、confidence="low"，绝不猜测数值。
5. 按层次读取横轴文字。若每个大组横跨数根柱，且相同子标签在每个大组里重复，把大组作为 category、重复子标签作为 series，一柱一条。纵轴名称写入 y_label，单位写入 y_unit。真正的单系列且无图例时 series 留空。分组可来自下层横轴文字，legend 只列图上实际可见的图例。
6. 只返回严格合法的单个 JSON 对象，不要包含额外解释文字。"""

CHART_READ_USER_TEMPLATE = """请读取这张图表（子图编号建议：{panel_id}），按如下 JSON 结构输出：
{{
  "panel_id": "{panel_id}",
  "chart_type": "bar | grouped_bar | stacked_bar | line | scatter | other",
  "title": "图标题或空字符串",
  "x_label": "横轴标签或空字符串",
  "y_label": "纵轴标签或空字符串",
  "y_unit": "单位（如 %、mg/L、fold 等，无则空字符串）",
  "x_axis": {{
    "scale": "linear | categorical | unknown",
    "ticks": [
      {{"value": 0.0, "x_ratio": 0.2000}},
      {{"value": 0.4, "x_ratio": 0.7000}}
    ]
  }},
  "y_axis": {{
    "scale": "linear | log | unknown",
    "ticks": [
      {{"value": 100.0, "y_ratio": 0.1250}},
      {{"value": 50.0, "y_ratio": 0.4875}},
      {{"value": 0.0, "y_ratio": 0.8500}}
    ]
  }},
  "categories": ["类别1", "类别2"],
  "series": ["系列1"],
  "legend": [
    {{"series": "系列1", "color_or_marker": "蓝色柱/圆形"}}
  ],
  "points": [
    {{
      "category": "类别1",
      "series": "系列1",
      "value_source": "printed_label | axis_position | unknown",
      "printed_value": null,
      "position_x_ratio": 0.2500,
      "position_y_ratio": 0.3500,
      "confidence": "high | medium | low",
      "review_status": "ok | review",
      "note": "极简依据或空字符串"
    }}
  ]
}}"""


def calibrate_linear_y_axis(y_axis: dict[str, Any] | None) -> dict[str, Any]:
    """Fit ``value = slope * y_ratio + intercept`` via least squares over y-axis ticks."""
    if not isinstance(y_axis, dict):
        return {"valid": False, "reason": "缺少 y_axis 信息", "slope": None, "intercept": None}

    scale = str(y_axis.get("scale") or "unknown").strip().lower()
    if scale != "linear":
        return {"valid": False, "reason": f"纵轴类型为 {scale}，非线性刻度暂不自动换算", "slope": None, "intercept": None}

    raw_ticks = y_axis.get("ticks") or []
    valid_ticks: list[tuple[float, float]] = []
    for t in raw_ticks:
        if not isinstance(t, dict):
            continue
        val = parse_number(t.get("value"))
        ratio = parse_ratio(t.get("y_ratio"))
        if val is None or ratio is None or not (0.0 <= ratio <= 1.0):
            continue
        valid_ticks.append((ratio, val))

    if len(valid_ticks) < 2:
        return {"valid": False, "reason": "有效纵轴刻度少于 2 个，无法标定", "slope": None, "intercept": None}

    ratios = np.array([p[0] for p in valid_ticks], dtype=float)
    values = np.array([p[1] for p in valid_ticks], dtype=float)
    if np.ptp(ratios) < 1e-4 or np.ptp(values) <= 0.0:
        return {"valid": False, "reason": "纵轴刻度位置或数值无跨度，无法标定", "slope": None, "intercept": None}

    slope, intercept = np.polyfit(ratios, values, 1)
    slope = float(slope)
    intercept = float(intercept)

    # In image coordinates (y_ratio=0 top, y_ratio=1 bottom), larger values are higher (smaller y_ratio),
    # so slope must be negative.
    if slope >= 0:
        return {
            "valid": False,
            "reason": "纵轴刻度方向异常（顶部数值应大于底部）",
            "slope": slope,
            "intercept": intercept,
        }

    preds = slope * ratios + intercept
    max_abs_res = float(np.max(np.abs(preds - values)))
    val_span = float(np.ptp(values))
    max_rel_res = max_abs_res / val_span

    if max_rel_res > 0.05:
        return {
            "valid": False,
            "reason": f"纵轴线性拟合残差过大（相对残差 {max_rel_res:.3f} > 0.05）",
            "slope": slope,
            "intercept": intercept,
            "max_rel_residual": round(max_rel_res, 6),
        }

    return {
        "valid": True,
        "reason": None,
        "slope": slope,
        "intercept": intercept,
        "tick_count": len(valid_ticks),
        "max_rel_residual": round(max_rel_res, 6),
    }


def calibrate_linear_x_axis(x_axis: dict[str, Any] | None) -> dict[str, Any]:
    """Fit ``x_value = slope * x_ratio + intercept`` via least squares over x-axis ticks."""
    if not isinstance(x_axis, dict):
        return {"valid": False, "reason": "缺少 x_axis 信息", "slope": None, "intercept": None}

    scale = str(x_axis.get("scale") or "unknown").strip().lower()
    if scale != "linear":
        return {"valid": False, "reason": f"横轴类型为 {scale}", "slope": None, "intercept": None}

    raw_ticks = x_axis.get("ticks") or []
    valid_ticks: list[tuple[float, float]] = []
    for t in raw_ticks:
        if not isinstance(t, dict):
            continue
        val = parse_number(t.get("value"))
        ratio = parse_ratio(t.get("x_ratio"))
        if val is None or ratio is None or not (0.0 <= ratio <= 1.0):
            continue
        valid_ticks.append((ratio, val))

    if len(valid_ticks) < 2:
        return {"valid": False, "reason": "有效横轴刻度少于 2 个", "slope": None, "intercept": None}

    ratios = np.array([p[0] for p in valid_ticks], dtype=float)
    values = np.array([p[1] for p in valid_ticks], dtype=float)
    if np.ptp(ratios) < 1e-4 or np.ptp(values) <= 0.0:
        return {"valid": False, "reason": "横轴刻度位置或数值无跨度", "slope": None, "intercept": None}

    slope, intercept = np.polyfit(ratios, values, 1)
    slope = float(slope)
    intercept = float(intercept)

    # In image coordinates (x_ratio=0 left, x_ratio=1 right), larger values are further right -> slope > 0.
    if slope <= 0:
        return {
            "valid": False,
            "reason": "横轴刻度方向异常（右侧数值应大于左侧）",
            "slope": slope,
            "intercept": intercept,
        }

    preds = slope * ratios + intercept
    max_abs_res = float(np.max(np.abs(preds - values)))
    val_span = float(np.ptp(values))
    max_rel_res = max_abs_res / val_span

    if max_rel_res > 0.05:
        return {
            "valid": False,
            "reason": f"横轴线性拟合残差过大（相对残差 {max_rel_res:.3f} > 0.05）",
            "slope": slope,
            "intercept": intercept,
            "max_rel_residual": round(max_rel_res, 6),
        }

    return {
        "valid": True,
        "reason": None,
        "slope": slope,
        "intercept": intercept,
        "tick_count": len(valid_ticks),
        "max_rel_residual": round(max_rel_res, 6),
    }


def _longest_true_run(mask_1d: np.ndarray) -> tuple[int, int, int]:
    """Return (length, start_idx, end_idx_inclusive) of the longest True run."""
    best_len = 0
    best_s = -1
    best_e = -1
    cur_len = 0
    cur_s = 0
    for idx, val in enumerate(mask_1d):
        if val:
            if cur_len == 0:
                cur_s = idx
            cur_len += 1
            if cur_len > best_len:
                best_len = cur_len
                best_s = cur_s
                best_e = idx
        else:
            cur_len = 0
    return best_len, best_s, best_e


def _detect_axes_and_ticks(gray: np.ndarray) -> dict[str, Any]:
    """Detect x-axis baseline, y-axis spine, and protruding y/x tick centers."""
    h, w = gray.shape[:2]
    dark = gray < 145
    tick_dark = gray < 185

    # 1. Horizontal x-axis baseline in bottom 35% of image
    y_start = int(round(0.65 * h))
    best_row = -1
    best_row_len = 0
    best_row_span = (0, 0)
    for y in range(y_start, h):
        rlen, rs, re = _longest_true_run(dark[y])
        if rlen > best_row_len:
            best_row_len = rlen
            best_row = y
            best_row_span = (rs, re)

    if best_row < 0 or best_row_len < int(0.30 * w):
        return {"ok": False, "reason": "未检测到清晰水平坐标基线"}

    # If the baseline is 2-3 px thick, average adjacent equally-long dark rows
    base_rows = [best_row]
    for dy in (-1, 1):
        ny = best_row + dy
        if y_start <= ny < h:
            rlen, _, _ = _longest_true_run(dark[ny])
            if rlen >= int(0.85 * best_row_len):
                base_rows.append(ny)
    y_baseline = int(round(sum(base_rows) / len(base_rows)))

    # 2. Vertical y-axis spine in left 35% of image
    x_limit = int(round(0.35 * w))
    best_col = -1
    best_col_len = 0
    best_col_span = (0, 0)
    for x in range(0, x_limit):
        clen, cs, ce = _longest_true_run(dark[: min(h, y_baseline + 3), x])
        if clen > best_col_len:
            best_col_len = clen
            best_col = x
            best_col_span = (cs, ce)

    if best_col < 0 or best_col_len < int(0.30 * h):
        return {"ok": False, "reason": "未检测到清晰纵轴脊线", "y_baseline": y_baseline}

    y_top_spine, y_bot_spine = best_col_span

    # 3. Detect tick marks protruding immediately left or right of x_spine
    def _scan_tick_side(side: str) -> list[float]:
        if side == "left":
            x0, x1 = max(0, best_col - 8), max(0, best_col - 1)
            touch_cols = [c for c in (best_col - 2, best_col - 3) if 0 <= c < w]
        else:
            x0, x1 = min(w, best_col + 2), min(w, best_col + 9)
            touch_cols = [c for c in (best_col + 2, best_col + 3) if 0 <= c < w]
        if x1 <= x0 or not touch_cols:
            return []
        tick_rows: list[int] = []
        for y in range(max(0, y_top_spine), min(h, y_baseline + 2)):
            # Exclude long horizontal lines (such as the baseline itself or gridlines)
            full_run, _, _ = _longest_true_run(tick_dark[y, max(0, best_col - 10) : min(w, best_col + 22)])
            if full_run > 16 and tick_dark[y, min(w - 1, best_col + 15)]:
                continue
            # Tick must touch the axis spine (ignores nearby tick label digits like "0.4")
            if not any(bool(tick_dark[y, c]) for c in touch_cols):
                continue
            seg = tick_dark[y, x0:x1]
            rlen, _, _ = _longest_true_run(seg)
            if rlen >= 2 and bool(seg[:4].any() if side == "left" else seg[-4:].any()):
                tick_rows.append(y)
        if not tick_rows:
            return []
        groups: list[list[int]] = [[tick_rows[0]]]
        for r in tick_rows[1:]:
            if r - groups[-1][-1] <= 4:
                groups[-1].append(r)
            else:
                groups.append([r])
        return [sum(g) / len(g) for g in groups if len(g) <= max(6, min(14, int(0.015 * h)))]

    left_ticks = _scan_tick_side("left")
    right_ticks = _scan_tick_side("right")
    chosen = left_ticks if len(left_ticks) >= len(right_ticks) else right_ticks
    chosen.sort()

    # Only append y_baseline when fewer than 2 ticks exist or when y_baseline extends the tick step
    # (skip ggplot2-style axis padding below the lowest tick).
    if len(chosen) < 2:
        if not any(abs(t - y_baseline) <= 4.0 for t in chosen):
            chosen.append(float(y_baseline))
    elif not any(abs(t - y_baseline) <= 4.0 for t in chosen):
        steps = [chosen[i + 1] - chosen[i] for i in range(len(chosen) - 1)]
        med_step = float(np.median(steps))
        if (float(y_baseline) - chosen[-1]) >= 0.75 * med_step:
            chosen.append(float(y_baseline))
    chosen.sort()

    # 4. Detect bottom x-axis ticks protruding immediately below y_baseline
    x_plot_end = max(best_row_span[1], best_col + 10)
    xtick_cols: list[int] = []
    yb0 = min(h - 1, y_baseline + 2)
    yb1 = min(h, y_baseline + 8)
    touch_rows = [r for r in (y_baseline + 2, y_baseline + 3) if 0 <= r < h]
    if yb1 > yb0 and touch_rows:
        for x in range(max(0, best_col), min(w, x_plot_end + 5)):
            # Exclude vertical lines extending above baseline
            v_run, _, _ = _longest_true_run(tick_dark[max(0, y_baseline - 12) : min(h, y_baseline + 12), x])
            if v_run > 14:
                continue
            if not any(bool(tick_dark[r, x]) for r in touch_rows):
                continue
            if int(np.sum(tick_dark[yb0:yb1, x])) >= 2:
                xtick_cols.append(x)
    x_groups: list[list[int]] = []
    for x in xtick_cols:
        if not x_groups or x - x_groups[-1][-1] > 4:
            x_groups.append([x])
        else:
            x_groups[-1].append(x)
    x_tick_xs = [sum(g) / len(g) for g in x_groups if len(g) <= 6]

    return {
        "ok": True,
        "y_baseline": y_baseline,
        "x_spine": best_col,
        "y_top_spine": y_top_spine,
        "y_bot_spine": y_bot_spine,
        "x_plot_span": best_row_span,
        "tick_ys": chosen,
        "x_tick_xs": x_tick_xs,
    }


def _refine_ticks_with_cv(
    y_axis: dict[str, Any],
    axes_info: dict[str, Any],
    height: int,
) -> int:
    """Snap VLM y_axis ticks to CV-detected tick marks when consistent. Returns refined count."""
    ticks = y_axis.get("ticks") or []
    tick_ys = axes_info.get("tick_ys") or []
    y_baseline = float(axes_info["y_baseline"])
    if not ticks or not tick_ys or height <= 0:
        return 0

    parsed: list[tuple[dict[str, Any], float, float]] = []
    for t in ticks:
        if not isinstance(t, dict):
            continue
        val = parse_number(t.get("value"))
        ratio = parse_ratio(t.get("y_ratio"))
        if val is None or ratio is None or not (-0.05 <= ratio <= 1.15):
            continue
        parsed.append((t, val, ratio))
    if len(parsed) < 2:
        return 0

    sorted_parsed = sorted(parsed, key=lambda item: item[1], reverse=True)
    sorted_tick_ys = sorted(float(y) for y in tick_ys)

    candidates: list[tuple[dict[str, Any], float, float, float]] = []
    # Fast path: exact count match and uniform grid (handles slight VLM scale drift cleanly)
    if len(sorted_parsed) == len(sorted_tick_ys):
        paired = [
            (t_dict, val, old_ratio, cv_y)
            for (t_dict, val, old_ratio), cv_y in zip(sorted_parsed, sorted_tick_ys)
        ]
        if all(abs(cv_y - old_ratio * height) <= 0.12 * height for _, _, old_ratio, cv_y in paired):
            candidates = paired

    # Unlabeled half-ticks may occur between labeled major ticks. Accept an
    # endpoint alignment only when every value maps to a visible linear grid.
    if not candidates and len(sorted_tick_ys) > len(sorted_parsed) >= 3:
        top, bottom = sorted_tick_ys[0], sorted_tick_ys[-1]
        high, low = sorted_parsed[0][1], sorted_parsed[-1][1]
        # When all major intervals contain the same number of minor ticks,
        # the two physical ends of the spine also constrain the calibration.
        steps = np.diff(sorted_tick_ys)
        regular_grid = (
            (len(sorted_tick_ys) - 1) % (len(sorted_parsed) - 1) == 0
            and max(steps) - min(steps) <= max(3, np.median(steps) * 0.12)
            and abs(top - axes_info.get("y_top_spine", top)) < 5
            and abs(bottom - y_baseline) < 5
        )
        tolerance = 0.12 if regular_grid else 0.05
        if high > low and abs(sorted_parsed[0][2] * height - top) < tolerance * height:
            aligned = []
            for tick, val, ratio in sorted_parsed:
                expected = top + (bottom - top) * (high - val) / (high - low)
                found = min(sorted_tick_ys, key=lambda y: abs(y - expected))
                if abs(found - expected) > max(3, (bottom - top) * 0.012) or abs(found - ratio * height) > 0.15 * height:
                    break
                aligned.append((tick, val, ratio, found))
            if len(aligned) == len(sorted_parsed):
                candidates = aligned

    if not candidates:
        # Match each VLM tick to nearest CV tick within 5% of image height
        tol_px = 0.05 * height
        for t_dict, val, old_ratio in sorted_parsed:
            target_y = old_ratio * height
            if abs(val) < 1e-9 and abs(y_baseline - target_y) <= tol_px:
                best_y = y_baseline
            else:
                best_y = min(sorted_tick_ys, key=lambda ty: abs(ty - target_y))
            if abs(best_y - target_y) > tol_px:
                return 0
            candidates.append((t_dict, val, old_ratio, best_y))

    # Ensure strictly monotonic mapping: higher value -> smaller y_px
    sorted_by_val = sorted(candidates, key=lambda item: item[1], reverse=True)
    for i in range(len(sorted_by_val) - 1):
        if sorted_by_val[i][3] >= sorted_by_val[i + 1][3] - 2.0:
            return 0

    # Check linearity residual of CV ticks before committing
    vals = np.array([c[1] for c in sorted_by_val], dtype=float)
    ys = np.array([c[3] / float(height) for c in sorted_by_val], dtype=float)
    if np.ptp(vals) <= 0 or np.ptp(ys) < 1e-4:
        return 0
    if len(sorted_by_val) >= 3:
        slope, intercept = np.polyfit(ys, vals, 1)
        max_rel = float(np.max(np.abs(slope * ys + intercept - vals)) / np.ptp(vals))
        if max_rel > 0.03:
            return 0

    refined = 0
    for t_dict, _val, old_ratio, best_y in sorted_by_val:
        t_dict["vlm_y_ratio"] = round(old_ratio, 4)
        t_dict["y_ratio"] = round(float(best_y) / float(height), 4)
        refined += 1
    return refined


def _detect_bar_top_y(
    img: np.ndarray,
    x_px: int,
    y_baseline: int,
    vlm_y_px: int,
) -> float | None:
    """Locate a horizontal bar edge spanning both shoulders of the bar.

    Detect the sides low in the bar where dots and whiskers rarely cover
    them. Use the same geometric test for outlined and solid rectangles.
    """
    h, w = img.shape[:2]
    expected_height = y_baseline - vlm_y_px
    if expected_height < 8 or not 0 <= x_px < w:
        return None
    strip = img[max(0, y_baseline - max(8, expected_height // 3)):y_baseline - 3]
    if not strip.size:
        return None
    # A side has a sustained colour gradient across many rows. This also
    # rejects faint vertical texture introduced by local contrast enhancement.
    dx = np.max(np.abs(np.diff(strip.astype(np.int16), axis=1)), axis=2)
    edge_pixels = np.flatnonzero(np.mean(dx >= 12, axis=0) >= 0.8)
    groups = np.split(edge_pixels, np.flatnonzero(np.diff(edge_pixels) > 3) + 1)
    edges = [int(round(g.mean() + 0.5)) for g in groups if g.size]
    radius = max(8, round(h * 0.10))
    y0, y1 = max(2, vlm_y_px - radius), min(y_baseline - 4, vlm_y_px + radius)
    best = None
    for left, right in zip(edges, edges[1:]):
        width = right - left
        if width < 6 or width > w / 3:
            continue
        mid = (left + right) / 2
        if abs(mid - x_px) > width * 0.75:
            continue
        inset = max(1, width // 12)
        interior = img[y0 - 2:y1 + 3, left + inset:right - inset].astype(np.int16)
        if interior.shape[0] < 5 or interior.shape[1] < 4:
            continue
        delta = np.max(np.abs(interior[4:] - interior[:-4]), axis=2)
        third = max(1, delta.shape[1] // 3)
        left_vote = (delta[:, :third] >= 15).mean(axis=1)
        right_vote = (delta[:, -third:] >= 15).mean(axis=1)
        coverage = np.minimum(left_vote, right_vote)
        for idx in np.flatnonzero(coverage >= 0.60):
            y = int(idx) + y0
            strength = np.median(delta[idx]) / 255.0
            score = (coverage[idx] + 0.25 * strength - 0.22 * abs(mid - x_px) / width
                     - 0.16 * abs(y - vlm_y_px) / radius)
            if best is None or score > best[0]:
                best = (score, float(y))
    return best[1] if best else None


def refine_bar_y_ratios_with_cv(
    image_path: str | Path,
    chart_data: dict[str, Any],
) -> dict[str, Any]:
    """Refine linear y-axis ticks and bar-top ``position_y_ratio`` using OpenCV pixels."""
    chart_type = str(chart_data.get("chart_type") or "").strip().lower()
    y_axis = chart_data.get("y_axis") or {}
    scale = str(y_axis.get("scale") or "unknown").strip().lower()
    if chart_type not in ("bar", "grouped_bar") or scale != "linear":
        info = {"applied": False, "reason": f"跳过 CV 精修（chart_type={chart_type}, scale={scale}）"}
        chart_data["cv_refinement"] = info
        return info

    img = _imread_unicode(Path(image_path))
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    axes = _detect_axes_and_ticks(gray)
    if not axes.get("ok"):
        info = {"applied": False, "reason": str(axes.get("reason") or "未检测到坐标轴")}
        chart_data["cv_refinement"] = info
        return info

    ticks_refined = _refine_ticks_with_cv(y_axis, axes, h)
    y_baseline = int(axes["y_baseline"])

    points_refined = 0
    points_skipped = 0
    for pt in chart_data.get("points") or []:
        if not isinstance(pt, dict):
            continue
        if str(pt.get("value_source") or "").strip().lower() != "axis_position":
            continue
        if parse_number(pt.get("printed_value")) is not None:
            continue
        xr = parse_ratio(pt.get("position_x_ratio"))
        yr = parse_ratio(pt.get("position_y_ratio"))
        if xr is None or yr is None or not (0.0 <= xr <= 1.0) or not (0.0 <= yr <= 1.0):
            points_skipped += 1
            continue

        pt["vlm_position_y_ratio"] = round(yr, 4)
        x_px = int(round(xr * (w - 1)))
        vlm_y_px = int(round(yr * h))
        y_top = _detect_bar_top_y(img, x_px, y_baseline, vlm_y_px)
        if y_top is None:
            points_skipped += 1
            continue

        cv_ratio = round(float(y_top) / float(h), 4)
        pt["cv_position_y_ratio"] = cv_ratio
        if abs(cv_ratio - yr) <= 0.08:
            pt["position_y_ratio"] = cv_ratio
            old_note = str(pt.get("note") or "").strip()
            suffix = f"CV 精修柱顶比例 {yr:.4f}->{cv_ratio:.4f}"
            pt["note"] = f"{old_note}; {suffix}" if old_note else suffix
            points_refined += 1
        else:
            old_note = str(pt.get("note") or "").strip()
            suffix = f"柱体边缘 {cv_ratio:.4f} 与模型位置 {yr:.4f} 偏差过大，需复核"
            pt["review_status"] = "review"
            pt["note"] = f"{old_note}; {suffix}" if old_note else suffix
            points_skipped += 1

    info = {
        "applied": True,
        "image_size": {"width": w, "height": h},
        "y_baseline_px": y_baseline,
        "x_spine_px": axes["x_spine"],
        "detected_ticks_count": len(axes.get("tick_ys") or []),
        "ticks_refined": ticks_refined,
        "points_refined": points_refined,
        "points_skipped": points_skipped,
    }
    chart_data["cv_refinement"] = info
    return info


def _refine_x_ticks_with_cv(
    x_axis: dict[str, Any],
    axes_info: dict[str, Any],
    width: int,
) -> int:
    """Snap VLM x_axis ticks to CV-detected x tick marks when consistent."""
    ticks = x_axis.get("ticks") or []
    tick_xs = axes_info.get("x_tick_xs") or []
    if not ticks or not tick_xs or width <= 0:
        return 0

    parsed: list[tuple[dict[str, Any], float, float]] = []
    for t in ticks:
        if not isinstance(t, dict):
            continue
        val = parse_number(t.get("value"))
        ratio = parse_ratio(t.get("x_ratio"))
        if val is None or ratio is None or not (-0.05 <= ratio <= 1.15):
            continue
        parsed.append((t, val, ratio))
    if len(parsed) < 2:
        return 0

    sorted_parsed = sorted(parsed, key=lambda item: item[1])
    sorted_tick_xs = sorted(float(x) for x in tick_xs)

    candidates: list[tuple[dict[str, Any], float, float, float]] = []
    if len(sorted_parsed) == len(sorted_tick_xs):
        paired = [
            (t_dict, val, old_ratio, cv_x)
            for (t_dict, val, old_ratio), cv_x in zip(sorted_parsed, sorted_tick_xs)
        ]
        if all(abs(cv_x - old_ratio * width) <= 0.12 * width for _, _, old_ratio, cv_x in paired):
            candidates = paired

    if not candidates:
        tol_px = 0.05 * width
        for t_dict, val, old_ratio in sorted_parsed:
            target_x = old_ratio * width
            best_x = min(sorted_tick_xs, key=lambda tx: abs(tx - target_x))
            if abs(best_x - target_x) > tol_px:
                return 0
            candidates.append((t_dict, val, old_ratio, best_x))

    sorted_by_val = sorted(candidates, key=lambda item: item[1])
    for i in range(len(sorted_by_val) - 1):
        if sorted_by_val[i][3] >= sorted_by_val[i + 1][3] - 2.0:
            return 0

    vals = np.array([c[1] for c in sorted_by_val], dtype=float)
    xs = np.array([c[3] / float(width) for c in sorted_by_val], dtype=float)
    if np.ptp(vals) <= 0 or np.ptp(xs) < 1e-4:
        return 0
    if len(sorted_by_val) >= 3:
        slope, intercept = np.polyfit(xs, vals, 1)
        max_rel = float(np.max(np.abs(slope * xs + intercept - vals)) / np.ptp(vals))
        if max_rel > 0.03:
            return 0

    refined = 0
    for t_dict, _val, old_ratio, best_x in sorted_by_val:
        t_dict["vlm_x_ratio"] = round(old_ratio, 4)
        t_dict["x_ratio"] = round(float(best_x) / float(width), 4)
        refined += 1
    return refined


def _bgr_to_color_name(bgr: tuple[int, int, int]) -> str:
    pixel = np.uint8([[list(bgr)]])
    h_val, s_val, v_val = cv2.cvtColor(pixel, cv2.COLOR_BGR2HSV)[0, 0]
    if s_val < 40:
        return "gray" if v_val > 70 else "black"
    if h_val < 10 or h_val >= 165:
        return "pink/magenta" if bgr[0] > 140 else "red"
    if h_val < 24:
        return "orange"
    if h_val < 36:
        return "yellow/olive"
    if h_val < 78:
        return "green"
    if h_val < 102:
        return "cyan"
    if h_val < 130:
        return "blue"
    return "purple/magenta"


def _detect_scatter_dots(img: np.ndarray, axes_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect colored scatter marker centroids inside the plot region."""
    h, w = img.shape[:2]
    x_spine = int(axes_info["x_spine"])
    y_baseline = int(axes_info["y_baseline"])
    x_plot_end = min(w, int(axes_info.get("x_plot_span", (x_spine, w - 1))[1]) + 15)

    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sat_mask = ((hsv[:, :, 1] > 60) & (hsv[:, :, 2] > 45)).astype(np.uint8) * 255
    sat_mask[:, : min(w, x_spine + 5)] = 0
    sat_mask[max(0, y_baseline - 5) :, :] = 0
    if x_plot_end < w:
        sat_mask[:, x_plot_end:] = 0

    k = max(5, int(round(min(h, w) * 0.007)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    dots_mask = cv2.morphologyEx(sat_mask, cv2.MORPH_OPEN, kernel)

    num, labels, stats, centroids = cv2.connectedComponentsWithStats(dots_mask)
    raw_dots: list[dict[str, Any]] = []
    for comp_id in range(1, num):
        area = int(stats[comp_id, cv2.CC_STAT_AREA])
        bw = int(stats[comp_id, cv2.CC_STAT_WIDTH])
        bh = int(stats[comp_id, cv2.CC_STAT_HEIGHT])
        if not (25 <= area <= 2500) or bw <= 0 or bh <= 0:
            continue
        aspect = bw / float(bh)
        fill_ratio = area / float(bw * bh)
        if not (0.55 <= aspect <= 1.8) or fill_ratio < 0.45:
            continue
        cx, cy = float(centroids[comp_id][0]), float(centroids[comp_id][1])
        comp_pixels = img[labels == comp_id]
        med_bgr = tuple(int(v) for v in np.median(comp_pixels, axis=0))
        raw_dots.append(
            {
                "cx": cx,
                "cy": cy,
                "x_ratio": round(cx / float(w), 4),
                "y_ratio": round(cy / float(h), 4),
                "area": area,
                "radius_px": max(5, int(round(math.sqrt(area / math.pi)))),
                "bgr": med_bgr,
                "color": _bgr_to_color_name(med_bgr),
            }
        )

    raw_dots.sort(key=lambda d: (round(d["cy"] / 15.0), d["cx"]))
    for idx, d in enumerate(raw_dots, start=1):
        d["dot_id"] = idx
    return raw_dots


def _render_scatter_som_overlay(
    img: np.ndarray,
    dots: list[dict[str, Any]],
    out_path: Path,
) -> Path:
    """Draw numbered Set-of-Mark badges around detected scatter dots."""
    canvas = img.copy()
    h, w = canvas.shape[:2]
    dot_pts = [(d["cx"], d["cy"]) for d in dots]
    placed_boxes: list[tuple[int, int, int, int]] = []
    offsets = [(14, -12), (-18, -12), (14, 14), (-18, 14), (0, -16), (0, 18), (18, 0), (-20, 0)]

    for d in dots:
        cx, cy = int(round(d["cx"])), int(round(d["cy"]))
        rad = max(6, int(d.get("radius_px", 7)) + 2)
        cv2.circle(canvas, (cx, cy), rad, (0, 0, 0), 2, cv2.LINE_AA)
        cv2.circle(canvas, (cx, cy), rad + 1, (255, 255, 255), 1, cv2.LINE_AA)

        label = str(d["dot_id"])
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.38, 1)
        bw, bh = tw + 6, th + 5

        best_box = None
        best_score = -1e9
        for dx, dy in offsets:
            bx0 = max(2, min(w - bw - 2, cx + dx - bw // 2))
            by0 = max(2, min(h - bh - 2, cy + dy - bh // 2))
            bx1, by1 = bx0 + bw, by0 + bh
            bcx, bcy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0
            min_dot_dist = min(
                math.hypot(bcx - ox, bcy - oy)
                for ox, oy in dot_pts
            )
            overlap_penalty = 0.0
            for px0, py0, px1, py1 in placed_boxes:
                if not (bx1 < px0 - 2 or bx0 > px1 + 2 or by1 < py0 - 2 or by0 > py1 + 2):
                    overlap_penalty += 200.0
            score = min_dot_dist - overlap_penalty
            if score > best_score:
                best_score = score
                best_box = (bx0, by0, bx1, by1)

        bx0, by0, bx1, by1 = best_box
        placed_boxes.append(best_box)
        bcx, bcy = int((bx0 + bx1) / 2), int((by0 + by1) / 2)
        cv2.line(canvas, (cx, cy), (bcx, bcy), (0, 0, 220), 1, cv2.LINE_AA)
        cv2.rectangle(canvas, (bx0, by0), (bx1, by1), (20, 20, 20), -1)
        cv2.rectangle(canvas, (bx0, by0), (bx1, by1), (255, 255, 255), 1)
        cv2.putText(
            canvas,
            label,
            (bx0 + 3, by1 - 3),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.38,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )

    _imwrite_unicode(out_path, canvas)
    return out_path


_SOM_SYSTEM_PROMPT = """你是一个严谨的科研散点图编号匹配助手。
图中每个被程序检测到的散点都已用黑色圆圈标出，并通过红色细短线连接到一个白字黑底的数字编号框（1..N）。
你的任务是只看图表原本的文字标签和灰色细引导线（leader line），把每个点标签准确对应到唯一的编号圆点 dot_id（注意区分红色标注连线与图表原本的灰色引导线）。

严格规则：
1. 必须一对一匹配：禁止把两个不同的标签指到同一个 dot_id。
2. 仔细顺着灰色/细引导线看清它指向哪一个具体编号圆点（尤其是靠近左下角聚集区或互相交叉的引导线）。
3. 实在无法分辨指向哪个编号时，请把 review_status 设为 "review" 并说明原因，不要随便凑数。
4. 只返回严格合法的单个 JSON 对象。"""


def refine_scatter_with_cv_and_som(
    image_path: str | Path,
    chart_data: dict[str, Any],
    out_dir: str | Path | None = None,
    *,
    ai_config: AIConfig | None = None,
) -> dict[str, Any]:
    """Refine scatter plot ticks and dot centroids via OpenCV and Set-of-Mark VLM matching."""
    chart_type = str(chart_data.get("chart_type") or "").strip().lower()
    y_axis = chart_data.get("y_axis") or {}
    y_scale = str(y_axis.get("scale") or "unknown").strip().lower()
    if chart_type != "scatter" or y_scale != "linear":
        info = {"applied": False, "reason": f"跳过散点 CV 精修（chart_type={chart_type}, scale={y_scale}）"}
        chart_data["cv_refinement"] = info
        return info

    img = _imread_unicode(Path(image_path))
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    axes = _detect_axes_and_ticks(gray)
    if not axes.get("ok"):
        info = {"applied": False, "reason": str(axes.get("reason") or "未检测到坐标轴")}
        chart_data["cv_refinement"] = info
        return info

    y_ticks_refined = _refine_ticks_with_cv(y_axis, axes, h)
    x_axis = chart_data.get("x_axis")
    x_ticks_refined = 0
    if isinstance(x_axis, dict) and str(x_axis.get("scale") or "").strip().lower() == "linear":
        x_ticks_refined = _refine_x_ticks_with_cv(x_axis, axes, w)

    dots = _detect_scatter_dots(img, axes)
    dots_by_id = {d["dot_id"]: d for d in dots}
    som_path: Path | None = None
    som_matched = 0
    points_snapped = 0

    categories = [str(c).strip() for c in (chart_data.get("categories") or []) if str(c).strip()]
    if not categories:
        for pt in chart_data.get("points") or []:
            if isinstance(pt, dict) and str(pt.get("category") or "").strip():
                cat = str(pt["category"]).strip()
                if cat not in categories:
                    categories.append(cat)

    default_series = ""
    if chart_data.get("series"):
        default_series = str(chart_data["series"][0] or "").strip()
    elif chart_data.get("points"):
        default_series = str((chart_data["points"][0] or {}).get("series") or "").strip()

    if out_dir is not None and 2 <= len(dots) <= 60:
        som_path = Path(out_dir).resolve() / "scatter_som.png"
        _render_scatter_som_overlay(img, dots, som_path)

    points = chart_data.get("points") or []
    refine_all = (points and len({p.get("series") for p in points}) == 1
                  and len({p.get("category") for p in points}) == len(points)
                  and all(p.get("value_source") == "axis_position"
                          and parse_number(p.get("printed_value")) is None
                          and p.get("confidence") in ("high", "medium")
                          and p.get("review_status") == "ok" for p in points))
    if som_path is not None and ai_config is not None and ai_config.api_key and categories and refine_all:
        dot_desc = "\n".join(
            f"- dot_id={d['dot_id']}: 颜色≈{d['color']}, x_ratio={d['x_ratio']:.4f}, y_ratio={d['y_ratio']:.4f}"
            for d in dots
        )
        user_prompt = (
            f"请看图中的编号圆点 #1..#{len(dots)}，将以下标签一对一匹配到对应的 dot_id：\n"
            f"候选标签列表：{json.dumps(categories, ensure_ascii=False)}\n\n"
            f"检测到的圆点列表：\n{dot_desc}\n\n"
            "请按如下 JSON 格式输出：\n"
            "{\n"
            '  "matches": [\n'
            '    {"category": "标签名", "dot_id": 1, "confidence": "high | medium | low", "review_status": "ok | review", "note": "依据"}\n'
            "  ]\n"
            "}"
        )
        img_part = ai_client.encode_image_data_url(som_path)
        resp = ai_client.chat_json(
            ai_config,
            [
                {"role": "system", "content": _SOM_SYSTEM_PROMPT},
                {"role": "user", "content": [{"type": "text", "text": user_prompt}, img_part]},
            ],
            max_tokens=4000,
            timeout=120,
            required_keys=("matches",),
        )
        if resp.get("ok") and isinstance(resp.get("parsed"), dict):
            matches = resp["parsed"].get("matches") or []
            used_dot_ids: set[int] = set()
            seen_cats: set[str] = set()
            new_points: list[dict[str, Any]] = []
            for m in matches:
                if not isinstance(m, dict):
                    continue
                cat = str(m.get("category") or "").strip()
                did = m.get("dot_id")
                try:
                    did_int = int(did) if did is not None else None
                except (TypeError, ValueError):
                    did_int = None
                if cat not in categories or cat in seen_cats:
                    continue
                seen_cats.add(cat)

                if did_int is not None and did_int in dots_by_id and did_int not in used_dot_ids:
                    used_dot_ids.add(did_int)
                    d = dots_by_id[did_int]
                    status = str(m.get("review_status") or "ok").strip().lower()
                    if status not in ("ok", "review"):
                        status = "review"
                    note_txt = str(m.get("note") or "").strip()
                    som_note = f"CV+SoM 圆点#{did_int}({d['color']})"
                    new_points.append(
                        {
                            "category": cat,
                            "series": default_series,
                            "value_source": "axis_position",
                            "printed_value": None,
                            "position_x_ratio": d["x_ratio"],
                            "position_y_ratio": d["y_ratio"],
                            "dot_id": did_int,
                            "confidence": str(m.get("confidence") or "low").strip().lower(),
                            "review_status": status,
                            "note": f"{som_note}; {note_txt}" if note_txt else som_note,
                        }
                    )
                    som_matched += 1
                else:
                    reason = (
                        f"dot_id={did_int} 已被占用或无效"
                        if did_int in used_dot_ids
                        else "SoM 未能确定唯一圆点"
                    )
                    new_points.append(
                        {
                            "category": cat,
                            "series": default_series,
                            "value_source": "unknown",
                            "printed_value": None,
                            "position_x_ratio": None,
                            "position_y_ratio": None,
                            "confidence": "low",
                            "review_status": "review",
                            "note": reason,
                        }
                    )

            for cat in categories:
                if cat not in seen_cats:
                    new_points.append(
                        {
                            "category": cat,
                            "series": default_series,
                            "value_source": "unknown",
                            "printed_value": None,
                            "position_x_ratio": None,
                            "position_y_ratio": None,
                            "confidence": "low",
                            "review_status": "review",
                            "note": "SoM 匹配缺失",
                        }
                    )

            if new_points:
                chart_data["vlm_initial_points"] = chart_data.get("points")
                chart_data["points"] = new_points
                points_snapped = som_matched

    if som_matched == 0 and dots:
        # Offline / fallback nearest unique CV dot snap within 10% ratio radius
        used: set[int] = set()
        for pt in chart_data.get("points") or []:
            if not isinstance(pt, dict):
                continue
            if str(pt.get("value_source") or "").strip().lower() != "axis_position":
                continue
            xr = parse_ratio(pt.get("position_x_ratio"))
            yr = parse_ratio(pt.get("position_y_ratio"))
            if xr is None or yr is None:
                continue
            avail = [d for d in dots if d["dot_id"] not in used]
            if not avail:
                break
            best = min(avail, key=lambda d: math.hypot(d["x_ratio"] - xr, d["y_ratio"] - yr))
            if math.hypot(best["x_ratio"] - xr, best["y_ratio"] - yr) <= 0.10:
                used.add(best["dot_id"])
                pt["vlm_position_x_ratio"] = round(xr, 4)
                pt["vlm_position_y_ratio"] = round(yr, 4)
                pt["position_x_ratio"] = best["x_ratio"]
                pt["position_y_ratio"] = best["y_ratio"]
                pt["dot_id"] = best["dot_id"]
                old_note = str(pt.get("note") or "").strip()
                suffix = f"CV 吸附圆点#{best['dot_id']}"
                pt["note"] = f"{old_note}; {suffix}" if old_note else suffix
                points_snapped += 1

    info = {
        "applied": True,
        "mode": "scatter_cv_som",
        "image_size": {"width": w, "height": h},
        "y_baseline_px": int(axes["y_baseline"]),
        "x_spine_px": int(axes["x_spine"]),
        "detected_y_ticks_count": len(axes.get("tick_ys") or []),
        "detected_x_ticks_count": len(axes.get("x_tick_xs") or []),
        "y_ticks_refined": y_ticks_refined,
        "x_ticks_refined": x_ticks_refined,
        "detected_dots_count": len(dots),
        "som_image": str(som_path) if som_path else None,
        "som_matched": som_matched,
        "points_snapped": points_snapped,
    }
    chart_data["cv_refinement"] = info
    return info


def _validate_chart(payload: Any) -> None:
    if not isinstance(payload, dict) or not isinstance(payload.get("points"), list):
        raise ValueError("读图 JSON 必须包含 points 数组")
    if not payload["points"]:
        raise ValueError("模型没有识别到可导出的数据点")
    if not all(isinstance(p, dict) for p in payload["points"]):
        raise ValueError("points 的每个元素必须是数据点对象")
    for key in ("categories", "series", "legend"):
        if payload.get(key) is not None and not isinstance(payload[key], list):
            raise ValueError(f"{key} 必须为数组")
    for name in ("x_axis", "y_axis"):
        axis = payload.get(name)
        if axis is not None and (not isinstance(axis, dict) or not isinstance(axis.get("ticks", []), list)):
            raise ValueError(f"{name} 应为包含 ticks 数组的坐标轴对象")
    for point in payload["points"]:
        for field in ("category", "series", "panel_id", "value_source", "confidence", "review_status"):
            if isinstance(point.get(field), (list, dict)):
                raise ValueError(f"数据点的 {field} 格式错误")


def chart_json_to_csv(
    chart_json_or_path: dict[str, Any] | str | Path,
    out_csv_path: str | Path,
    *,
    normalized_json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Convert structured chart reading JSON into standardized ``chart_data.csv``."""
    if isinstance(chart_json_or_path, (str, Path)):
        payload = json.loads(Path(chart_json_or_path).read_text(encoding="utf-8"))
    else:
        payload = dict(chart_json_or_path)

    _validate_chart(payload)
    default_panel = str(payload.get("panel_id") or "panel_1").strip() or "panel_1"
    unit = unit_text(payload.get("y_unit"))
    calibration = calibrate_linear_y_axis(payload.get("y_axis"))
    x_calibration = calibrate_linear_x_axis(payload.get("x_axis"))
    points = payload.get("points") or []

    rows: list[dict[str, str]] = []
    ok_count = 0
    review_count = 0

    normalized_points = []
    for pt in points:
        panel_id = str(pt.get("panel_id") or default_panel).strip() or default_panel
        category = str(pt["category"]).strip() if pt.get("category") is not None else ""
        series = str(pt["series"]).strip() if pt.get("series") is not None else ""
        value_source = str(pt.get("value_source") or "unknown").strip().lower()
        confidence = str(pt.get("confidence") or "low").strip().lower()
        confidence = confidence if confidence in ("high", "medium") else "low"
        orig_status = str(pt.get("review_status") or "review").strip().lower()
        note_parts = [str(pt.get("note") or "").strip()] if pt.get("note") else []

        pos_ratio = parse_ratio(pt.get("position_y_ratio"))
        pos_x_ratio = parse_ratio(pt.get("position_x_ratio"))
        printed_val = parse_number(pt.get("printed_value"))

        final_val: float | None = None
        final_x_val: float | None = None
        review_status = "ok"
        if orig_status != "ok" or confidence not in ("medium", "high"):
            review_status = "review"
            value_source = "unknown"
            if not note_parts:
                note_parts.append("模型标为不确定或缺少有效的置信度/复核状态")
        elif value_source == "axis_position" and printed_val is not None:
            value_source = "printed_label"
        elif value_source == "axis_position" and str(payload.get("chart_type")).strip().lower() == "stacked_bar":
            value_source = "unknown"
            note_parts.append("堆叠柱段需要两端位置，单个端点不足以估值")

        if category.casefold() in ("", "unknown", "未知", "?") or series.casefold() in ("unknown", "未知", "?"):
            review_status = "review"
            value_source = "unknown"
            if not any("缺少横轴类别" in note for note in note_parts):
                note_parts.append("缺少横轴类别或系列无法确认")

        if value_source == "printed_label":
            if printed_val is not None:
                final_val = printed_val
            else:
                review_status = "review"
                note_parts.append("标记为直接读数但缺少有效 printed_value")
        elif value_source == "axis_position":
            if pos_ratio is None or not (0.0 <= pos_ratio <= 1.0):
                review_status = "review"
                note_parts.append("缺少有效 position_y_ratio")
            elif not calibration.get("valid"):
                review_status = "review"
                note_parts.append(str(calibration.get("reason") or "纵轴未能标定"))
            else:
                estimated = calibration["slope"] * pos_ratio + calibration["intercept"]
                final_val = float(estimated)
        else:
            review_status = "review"
            if value_source != "unknown":
                note_parts.append(f"未知的 value_source: {value_source}")
                value_source = "unknown"
            elif not note_parts:
                note_parts.append("模型标记为未知，待人工复核")

        if final_val is None:
            review_status = "review"
            value_source = "unknown"
        elif x_calibration.get("valid") and pos_x_ratio is not None and 0.0 <= pos_x_ratio <= 1.0:
            final_x_val = x_calibration["slope"] * pos_x_ratio + x_calibration["intercept"]

        if review_status == "ok":
            ok_count += 1
        else:
            review_count += 1

        point_unit = unit_text(pt.get("unit")) or unit
        if not point_unit and value_source == "printed_label" and str(pt["printed_value"]).strip().endswith(("%", "％")):
            point_unit = "%"
        if normalized_json_path is not None:
            normalized_points.append({
                **pt,
                "panel_id": panel_id,
                "category": category,
                "series": series,
                "value_source": value_source,
                "printed_value": printed_val if value_source == "printed_label" else None,
                "unit": point_unit,
                "position_x_ratio": pos_x_ratio,
                "position_y_ratio": pos_ratio,
                "confidence": confidence if confidence in ("high", "medium") else "low",
                "review_status": review_status,
                "note": "; ".join(note_parts),
            })
        rows.append(
            {
                "panel_id": panel_id,
                "category": category,
                "series": series,
                "value": "" if final_val is None else f"{final_val:.15g}",
                "x_value": "" if final_x_val is None else f"{final_x_val:.15g}",
                "unit": point_unit,
                "value_source": value_source,
                "position_x_ratio": "" if pos_x_ratio is None else f"{pos_x_ratio:.6g}",
                "position_y_ratio": "" if pos_ratio is None else f"{pos_ratio:.4f}",
                "confidence": confidence,
                "review_status": review_status,
                "note": "; ".join(p for p in note_parts if p),
            }
        )

    csv_path = Path(out_csv_path).resolve()
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CHART_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    if normalized_json_path is not None:
        normalized = {**payload, "points": normalized_points}
        Path(normalized_json_path).write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "csv_path": str(csv_path),
        "total_points": len(rows),
        "ok_count": ok_count,
        "review_count": review_count,
        "calibration": calibration,
        "x_calibration": x_calibration,
    }


def read_chart_with_vlm(
    image_path: str | Path,
    out_dir: str | Path,
    *,
    panel_id: str | None = None,
    ai_config: AIConfig | None = None,
    from_json: str | Path | None = None,
    use_cv_refine: bool = True,
) -> dict[str, Any]:
    """Read a chart image via VLM (or replay an existing JSON) and generate ``chart_data.csv``."""
    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    json_path = dest_dir / "chart_reading.json"
    csv_path = dest_dir / "chart_data.csv"
    resolved_panel = panel_id or Path(image_path).stem or "panel_1"

    if from_json is not None:
        src_json = Path(from_json).resolve()
        try:
            chart_data = json.loads(src_json.read_text(encoding="utf-8-sig"))
            _validate_chart(chart_data)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        if panel_id or not chart_data.get("panel_id"):
            chart_data["panel_id"] = resolved_panel
            for point in chart_data["points"]:
                point["panel_id"] = resolved_panel
        if use_cv_refine and "cv_refinement" not in chart_data and Path(image_path).is_file():
            ctype = str(chart_data.get("chart_type") or "").strip().lower()
            if ctype == "scatter":
                refine_scatter_with_cv_and_som(image_path, chart_data, dest_dir, ai_config=None)
            else:
                refine_bar_y_ratios_with_cv(image_path, chart_data)
        csv_summary = chart_json_to_csv(chart_data, csv_path, normalized_json_path=json_path)
        return {
            "ok": True,
            "mode": "from_json",
            "panel_id": chart_data["panel_id"],
            "json_path": str(json_path),
            **csv_summary,
        }

    cfg = ai_config or load_ai_config("vlm")
    img_part = ai_client.encode_image_data_url(image_path)
    user_text = CHART_READ_USER_TEMPLATE.format(panel_id=resolved_panel)
    messages = [
        {"role": "system", "content": CHART_READ_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                img_part,
            ],
        },
    ]

    resp = ai_client.chat_json(
        cfg,
        messages,
        max_tokens=8000,
        timeout=180,
        required_keys=("points", "chart_type"),
    )
    if not resp["ok"] or resp["parsed"] is None:
        error_path = dest_dir / "chart_read_error.json"
        error_path.write_text(
            json.dumps(
                {
                    "error": resp.get("error"),
                    "model": resp.get("model"),
                    "raw_content": resp.get("content", "")[:2000],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return {
            "ok": False,
            "error": resp.get("error"),
            "error_path": str(error_path),
        }

    chart_data = resp["parsed"]
    raw_path = dest_dir / "chart_observation.json"
    raw_path.write_text(json.dumps(chart_data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _validate_chart(chart_data)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "raw_json_path": str(raw_path)}
    if panel_id or not chart_data.get("panel_id"):
        chart_data["panel_id"] = resolved_panel
        for point in chart_data["points"]:
            point["panel_id"] = resolved_panel
    if use_cv_refine:
        ctype = str(chart_data.get("chart_type") or "").strip().lower()
        if ctype == "scatter":
            refine_scatter_with_cv_and_som(image_path, chart_data, dest_dir, ai_config=cfg)
        else:
            refine_bar_y_ratios_with_cv(image_path, chart_data)
    csv_summary = chart_json_to_csv(chart_data, csv_path, normalized_json_path=json_path)
    return {
        "ok": True,
        "mode": "vlm",
        "panel_id": chart_data["panel_id"],
        "raw_json_path": str(raw_path),
        "model": resp.get("model"),
        "json_path": str(json_path),
        "cv_refinement": chart_data.get("cv_refinement"),
        **csv_summary,
    }
