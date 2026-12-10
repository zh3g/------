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
import re
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from . import ai_client
from ..bar_tolerance import extrapolate_ticks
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
    "axis_id",
    "tick_extrapolated",
]

CHART_READ_SYSTEM_PROMPT = """你是一个严谨的科研图表信息提取助手。
你的任务是从给定的单张图表（或已裁剪子图）中提取结构化 JSON 数据，后续由 Python 程序结合像素定位标定坐标轴并生成 CSV。

核心原则（必须严格遵守）：
1. 仅当柱旁数字与数值轴度量和单位相同，才填写 printed_value。基因数轴上的百分比、样本量、柱内另一指标和显著性标记均是辅助注释。遇到这些标注，按实际柱顶（横条末端）给坐标并填 axis_position。
2. 若图上没有印出数值标签，不要凭空编造数字！请给出 y_axis.ticks（列出纵轴上**所有可见的主刻度**及其在整张图中的纵向比例位置 y_ratio，精确到 4 位小数，0=图像最顶部，1=图像最底部）；若横轴也是连续数值刻度（如散点图或折线图），请同时给出 x_axis.ticks（scale="linear"，x_ratio 为 0=图像最左端，1=图像最右端）。每个数据点请给出其在**整张图中的像素位置比例** position_x_ratio（0..1）和 position_y_ratio（0..1）（注意：是图像比例坐标，不要填成坐标轴数值！），设置 value_source="axis_position" 和 printed_value=null，由 Python 计算数值。
3. 对于带误差棒的柱状图，position_y_ratio 指向柱体顶边。即使有直接标注，也请记录所有可见纵轴刻度。仅当各柱共用的底边清楚地与一个有标注的刻度对齐时，记录该刻度值为 y_axis.baseline_value，否则填 null。
4. 任何看不清、有遮挡、对数轴无法确定、复合图未拆分或图例与柱子颜色无法对应的数据点，必须标记 value_source="unknown"、review_status="review"、confidence="low"，绝不猜测数值。
5. 按层次读取横轴文字，包括倾斜标签两端的 +/+、-/- 等符号。同一行标签若同时印有基因型和处理条件，请完整抄为 category；不得只抄重复后缀。若每个大组横跨数根柱，且相同子标签在每个大组里重复，把大组作为 category、重复子标签作为 series，一柱一条。纵轴名称写入 y_label，单位写入 y_unit。真正的单系列且无图例时 series 留空。分组可来自下层横轴文字，legend 只列图上实际可见的图例。
6. 若同一个裁剪图包含多组并排的独立纵轴，请返回 y_axes 对象，用图上对应的标识作为键。每轴分别记录 x_ratio（纵轴脊线相对整张图的横坐标）、scale、baseline_value 和全部 ticks。每条数据点附 axis_id。单一纵轴只填 y_axis。
7. 对每个类别逐系列枚举全部可见柱子，包括空心白柱和接近基线的短柱。横向条形图填 bar_orientation="horizontal"，按纵轴类别读文字，坐标指向条形末端中心，横轴数值刻度和单位填 x_axis、x_unit。若有并排独立横轴，按印刷标题分别填 x_axes，刻度位置都相对整张图，点的 axis_id 和 series 标明所属指标。柱内出现其他统计量时，只有明确表示柱长的数字才作为 printed_value。只返回单个 JSON 对象。"""

CHART_READ_USER_TEMPLATE = """请读取这张图表（子图编号建议：{panel_id}），按如下 JSON 结构输出：
柱端若超出最高或最低已标注刻度但仍在图片内可见，照实给其位置和可见刻度，由 Python 作线性外推。不能自行补写刻度或柱高。
若同一柱由多段填充组成，标 stacked_bar。根据图例、轴标题判定要读的量；
若轴表示某项比例且其余颜色只是补足总高，只读有依据的目标色段。每个段在数值轴上从靠零的一端
到远零的一端分别记录 segment_start_ratio 和 position_y_ratio（横图为 position_x_ratio）。
两端均相对整张裁剪图；不能区分颜色含义时标 review。不能以整柱顶代替分界线。
{{
  "panel_id": "{panel_id}",
  "panel_label": "图上实际印刷的面板字母（如 C）；没有则留空，不能用文件名推测",
  "chart_type": "bar | grouped_bar | stacked_bar | line | scatter | other",
  "bar_orientation": "vertical | horizontal（仅柱状图）",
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
    "baseline_value": null,
    "ticks": [
      {{"value": 100.0, "y_ratio": 0.1250}},
      {{"value": 50.0, "y_ratio": 0.4875}},
      {{"value": 0.0, "y_ratio": 0.8500}}
    ]
  }},
  "categories": ["类别1", "类别2"],
  "y_axes": {{}},
  "x_axes": {{}},
  "x_unit": "横向柱的数值单位，无则留空",
  "series": ["系列1"],
  "legend": [
    {{"series": "系列1", "color_or_marker": "蓝色柱/圆形"}}
  ],
  "points": [
    {{
      "category": "类别1",
      "series": "系列1",
      "axis_id": "",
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
    order = np.argsort(ratios)
    if np.any(np.diff(ratios[order]) <= 0) or np.any(np.diff(values[order]) >= 0):
        return {"valid": False, "reason": "纵轴刻度须严格单调且位置不能重复", "slope": None, "intercept": None}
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
        "min_ratio": float(ratios.min()),
        "max_ratio": float(ratios.max()),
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


def _baseline_top(gray, baseline, span):
    """First row of the horizontal stroke (including a possible antialiased edge)."""
    h, w = gray.shape
    base = min(h - 1, max(0, round(baseline)))
    left, right = span
    band = gray[:, max(0, left):min(w, right + 1)]
    limit = max(0, base - max(6, h // 80))
    top = base
    while top > limit and np.mean(band[top - 1] < 145) >= .90:
        top -= 1
    if top > limit and np.mean(band[top - 1] < 245) >= .90:
        top -= 1
    return top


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
        "y_baseline_top": _baseline_top(gray, y_baseline, best_row_span),
        "x_spine": best_col,
        "y_top_spine": y_top_spine,
        "y_bot_spine": y_bot_spine,
        "x_plot_span": best_row_span,
        "tick_ys": chosen,
        "x_tick_xs": x_tick_xs,
    }


def _linear_tick_mapping(candidates, height):
    """Validate tick pairs ordered by decreasing value, before mutating model ticks."""
    if len(candidates) < 2:
        return False
    values = np.array([tick[1] for tick in candidates], dtype=float)
    pixels = np.array([tick[3] for tick in candidates], dtype=float)
    if np.any(np.diff(pixels) <= 2) or np.ptp(values) <= 0 or np.ptp(pixels) < 1e-4 * height:
        return False
    if len(values) == 2:
        return True
    slope, intercept = np.polyfit(pixels, values, 1)
    return np.max(np.abs(slope * pixels + intercept - values)) <= .03 * np.ptp(values)


def _refine_ticks_with_cv(
    y_axis: dict[str, Any],
    axes_info: dict[str, Any],
    height: int,
    *,
    allow_spine_affine: bool = True,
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

    # Plot-relative coordinates use the same affine frame for ticks and tips.
    # Anchor both ends only when the model describes the full plot and each
    # intermediate numeric tick agrees with an actual mark.
    if not candidates and len(sorted_parsed) <= len(sorted_tick_ys):
        ratios = np.array([t[2] for t in sorted_parsed])
        values = np.array([t[1] for t in sorted_parsed])
        if (ratios[0] <= .12 and ratios[-1] >= .94 and np.all(np.diff(ratios) > 0)
                and values[0] > values[-1]):
            top, bottom = sorted_tick_ys[0], sorted_tick_ys[-1]
            expected = top + (bottom-top)*(values[0]-values)/(values[0]-values[-1])
            found = [min(sorted_tick_ys, key=lambda y: abs(y-target)) for target in expected]
            fitted = np.polyval(np.polyfit(ratios, found, 1), ratios)
            if (max(abs(expected-found)) <= max(3, .015*height)
                    and max(abs(fitted-found)) <= .04*height):
                candidates = [(*item, y) for item, y in zip(sorted_parsed, found)]

    if not candidates:
        # Match each VLM tick to its nearest mark within 5% of image height.
        tol_px = .05 * height
        for tick, val, ratio in sorted_parsed:
            target = ratio * height
            if abs(val) < 1e-9 and abs(y_baseline - target) <= tol_px:
                best_y = y_baseline
            else:
                best_y = min(sorted_tick_ys, key=lambda y: abs(y - target))
            if abs(best_y - target) > tol_px:
                candidates.clear()
                break
            candidates.append((tick, val, ratio, best_y))

    # A padded bar crop can shift the model's entire coordinate frame. Require
    # both physical endpoints and one positive affine transform for all hints.
    if not _linear_tick_mapping(candidates, height):
        candidates = []
    if (not candidates and allow_spine_affine and axes_info.get("y_top_spine") is not None
            and len(sorted_tick_ys) == len(sorted_parsed) == len(ticks) and len(ticks) >= 3):
        anchor_limit = max(5.0, .015 * height)
        old = np.array([ratio for _, _, ratio in sorted_parsed])
        physical = np.array(sorted_tick_ys)
        if (abs(physical[0] - axes_info["y_top_spine"]) <= anchor_limit
                and abs(physical[-1] - y_baseline) <= anchor_limit
                and np.all(np.diff(physical) > 0) and np.all(np.diff(old) > 0)
                and all(a[1] > b[1] for a, b in zip(sorted_parsed, sorted_parsed[1:]))):
            slope, intercept = np.polyfit(old, physical, 1)
            if (.35 <= slope / height <= 2.5
                    and np.max(np.abs(slope * old + intercept - physical)) <= .04 * height
                    and _linear_tick_mapping(paired, height)):
                candidates = paired

    for t_dict, _val, old_ratio, best_y in candidates:
        t_dict["vlm_y_ratio"] = round(old_ratio, 4)
        t_dict["y_ratio"] = round(float(best_y) / float(height), 7)
    return len(candidates)


def _bar_axes(gray):
    """Find left spines whose foot has a right-going baseline and visible ticks."""
    h, w = gray.shape
    dark = (gray < 185).astype(np.uint8)
    vertical = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((max(12, h // 5), 1), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(vertical, connectivity=8)
    axes = []
    for left, top, width, height, _ in stats[1:]:
        if (width > max(12, w // 50) or left < 4
                or (width > max(6, w // 100) and height < 12 * width)):
            continue
        x = int(left + (width - 1) // 2)
        foot = min(h - 1, int(top + height - 1))
        # A real left axis has empty space to its left and extends across the plot to its right.
        lines = []
        for y in range(max(0, foot - max(8, width + 4)), min(h, foot + max(3, width + 2))):
            if not dark[y, x]:
                continue
            gaps = np.flatnonzero(~dark[y, x:].astype(bool))
            run = int(gaps[0]) if gaps.size else w - x
            # Keep the observation window wider than the tick projecting to the
            # left, including after crop enhancement has enlarged the image.
            window = max(32, w // 24)
            # At 2x scale a negative tick label can fill the window. A white
            # gap beyond the short protruding tick still proves the left edge.
            outside = dark[y, max(0, left-window):left]
            gaps_left = np.flatnonzero(~outside[::-1].astype(bool))
            short_tick = gaps_left.size and gaps_left[0] < min(window * .8, run * .08)
            if run >= max(18, w // 10) and (outside.mean() < .65 or short_tick):
                lines.append((run, y))
        if not lines:
            continue
        run, ybase = max(lines)
        baseline_rows = {y for length, y in lines if length >= .85 * run}
        first = last = ybase
        while first - 1 in baseline_rows:
            first -= 1
        while last + 1 in baseline_rows:
            last += 1
        baseline = (first + last) / 2
        span = (x, x + run - 1)
        # Ticks must actually reach the spine; isolated tick-label glyphs do not.
        a = max(0, int(top) - 2)
        tick_end = int(baseline) + max(2, (last - first + 1)//2 + 2)
        mask = np.all(dark[a:tick_end, max(0, left-4):left] != 0, axis=1)
        indices = np.flatnonzero(mask) + a
        groups = np.split(indices, np.flatnonzero(np.diff(indices) > 1) + 1)
        ticks = [float(g.mean()) for g in groups if 0 < len(g) <= max(5, h // 80, last-first+3)]
        if len(ticks) < 2:
            continue
        if abs(baseline - ticks[-1]) <= 3:
            ticks[-1] = float(baseline)
        axes.append(dict(ok=True, x_spine=x, y_baseline=float(baseline),
                         y_baseline_top=_baseline_top(gray, baseline, span),
                         y_top_spine=int(top), tick_ys=ticks, x_plot_span=span))
    accepted = []
    for axis in sorted(axes, key=lambda a: a["x_spine"]):
        if not accepted or axis["x_spine"] > accepted[-1]["x_plot_span"][1]:
            accepted.append(axis)
    if not accepted:
        legacy = _detect_axes_and_ticks(gray)
        if legacy.get("ok"):
            accepted.append(legacy)
    return accepted


def _bar_centers(points, width):
    """Use repeated, regularly spaced groups to disambiguate adjacent narrow bars."""
    centers = {}
    groups = {}
    for i, pt in enumerate(points):
        x = parse_ratio(pt.get("position_x_ratio"))
        if x is None or not 0 <= x <= 1:
            continue
        centers[i] = x * (width - 1)
        groups.setdefault(pt.get("category"), []).append((pt.get("series"), i))
    if len(groups) < 4:
        return centers
    ordered = sorted(groups.values(), key=lambda g: np.median([centers[i] for _, i in g]))
    series = [s for s, _ in ordered[0]]
    if len(series) < 2 or len(set(series)) != len(series) or any(
        len(g) != len(series) or set(s for s, _ in g) != set(series) for g in ordered
    ):
        return centers
    matrix = np.array([[centers[dict(g)[s]] for s in series] for g in ordered])
    group_x = matrix.mean(axis=1)
    index = np.arange(len(group_x))
    pitch, _ = np.polyfit(index, group_x, 1)
    if pitch <= 0:
        return centers
    offsets = np.mean(matrix - index[:, None] * pitch, axis=0)
    ranks = np.argsort(np.argsort(offsets))
    spacing, intercept = np.polyfit(ranks, offsets, 1)
    predicted = index[:, None]*pitch + ranks*spacing + intercept
    if spacing < 3 or np.max(abs(predicted-matrix)) > pitch*.25:
        return centers
    for row, group in enumerate(ordered):
        for col, s in enumerate(series):
            centers[dict(group)[s]] = predicted[row, col]
    return centers


def _align_bar_columns(img, detected, centers, points):
    """Order plot-relative hints within each physical plot, measuring bar walls near its foot."""
    if not centers or not detected:
        return
    ordered = sorted(centers, key=centers.get)
    left = detected[0]["x_spine"]
    right = detected[-1]["x_plot_span"][1]
    if centers[ordered[0]] >= left and centers[ordered[-1]] <= right + 1:
        return
    # Separate adjacent plots at the largest breaks in the hinted positions.
    gaps = np.diff([centers[i] for i in ordered])
    splits = sorted(np.argsort(gaps)[-(len(detected)-1):]+1) if len(detected)>1 else []
    if len(detected)>1 and (len(gaps)==0 or min(gaps[i-1] for i in splits) < 1.4*np.median(gaps)):
        keys = [points[i].get("axis_id") for i in ordered]
        splits = [j for j in range(1,len(keys)) if keys[j] != keys[j-1]]
        if len(splits) != len(detected)-1:
            return
    for axis, indices in zip(detected, np.split(ordered, splits)):
        if not len(indices):
            continue
        l, r = axis["x_plot_span"]
        base = axis["y_baseline_top"]
        strip = img[max(0,base-6):base-2,l:r].astype(float)
        if not strip.size:
            continue
        signal = np.median(strip,axis=0)
        strength = np.abs(np.diff(signal,axis=0)).max(axis=1)
        edges = np.flatnonzero(strength >= 15)
        groups = np.split(edges,np.flatnonzero(np.diff(edges)>2)+1)
        walls = [l+np.average(g+.5,weights=strength[g]) for g in groups if g.size]
        walls = [x for x in walls if x > l+3]
        n = len(indices)
        pitch = (r-l)/n
        # Adjacent outlined bars share walls. Separate groups by their pitch.
        categories = [points[i].get("category") for i in indices]
        counts = [categories.count(c) for c in dict.fromkeys(categories)]
        size = counts[0] if counts and len(set(counts)) == 1 else 1
        if size == n:
            size = 1
        widths = np.diff(walls)
        typical = widths[(widths > .36*pitch) & (widths < pitch)]
        spacing = np.median(typical) if len(typical) else pitch
        foreground = np.max(np.abs(signal-255),axis=1)>18
        segments = np.split(np.flatnonzero(foreground),np.flatnonzero(np.diff(np.flatnonzero(foreground))>1)+1)
        solid = [l+(g[0]+g[-1])/2 for g in segments if len(g)>=max(4,.28*pitch) and g[0]>2]
        for j, index in enumerate(indices):
            target = l+(j//size+.5)*size*pitch+(j%size-(size-1)/2)*spacing
            if len(solid)==n:
                centers[index]=solid[j]
            else:
                pairs = [(a+b)/2 for a,b in zip(walls,walls[1:]) if .34*pitch <= b-a <= 1.15*pitch]
                nearest = min(pairs,key=lambda x:abs(x-target),default=target)
                centers[index] = nearest if abs(nearest-target)<.42*pitch else target


def _detect_bar_top_y(img, x_px, y_baseline, vlm_y_px):
    detected = _detect_bar_top_and_center(img, x_px, y_baseline, vlm_y_px)
    return detected[0] if detected is not None else None


def _detect_bar_top_and_center(img, x_px, y_baseline, vlm_y_px, axis_top=None, neighbors=None, min_width=4):
    """Locate the anti-aliased horizontal top, anchored to two persistent bar walls."""
    h, w = img.shape[:2]
    base = min(h-1, int(round(y_baseline)))
    if not 0 <= x_px < w or base < 3 or vlm_y_px > base + max(6, .015*h):
        return None
    search = min(w//3, max(16, w//6))
    x0, x1 = max(0, x_px-search), min(w, x_px+search+1)
    if axis_top is None:
        local = cv2.cvtColor(img[:, x0:x1], cv2.COLOR_BGR2GRAY)
        length, left, right = _longest_true_run(local[base] < 185)
        span = (left, right) if length >= search and left <= x_px-x0 <= right else (0, x1-x0-1)
        axis_top = _baseline_top(local, base, span)
    expected = max(2, axis_top - vlm_y_px)
    radius = max(10, round(.10*h))
    start = max(1, vlm_y_px-radius)
    stop = min(axis_top-1, vlm_y_px+radius)
    if stop <= start:
        return None
    # Measure shoulders low down, including two rows on very short bars.
    depth = min(max(2, expected//3), max(3, axis_top//4), axis_top)
    strip = img[axis_top-depth:axis_top, x0:x1].astype(np.float32)
    dx = np.abs(np.diff(strip, axis=1)).max(axis=2)
    strength = np.median(dx, axis=0)
    edges = np.flatnonzero(strength >= 15)
    groups = np.split(edges, np.flatnonzero(np.diff(edges) > 2) + 1)
    walls = [float(np.average(g+.5, weights=strength[g]))+x0 for g in groups if g.size]
    best = None
    # Two thick outline strokes plus two overlaid markers can give six
    # interior transitions between the exterior walls.
    pairs = ((left, right, offset) for i, left in enumerate(walls)
             for offset, right in enumerate(walls[i+1:i+8], start=1))
    for left, right, offset in pairs:
        width = right-left
        if width < min_width or width > w/3 or abs(x_px-(left+right)/2) > width*.64:
            continue
        # Touching bars may have no white gutter. A multi-edge candidate
        # cannot enclose the known center of another bar in the same plot.
        if offset > 1 and neighbors and (left <= neighbors[0] or right >= neighbors[1]):
            continue
        # Both shoulders must change. The center can contain dots and error bars.
        l = int(np.ceil(left+max(.7,width*.055)))
        r = int(np.floor(right-max(.7,width*.055)))
        if r-l < 2:
            continue
        shoulder = max(1, int(round((r-l+1)*.24)))
        cols = np.r_[l:l+shoulder, r-shoulder+1:r+1]
        pixels = img[start-1:axis_top, cols].astype(float)
        bg = np.median(pixels[:max(1,min(6, len(pixels)//4))], axis=0)
        # Row evidence is the weaker shoulder, in the colour channel with greatest contrast.
        contrast = np.abs(pixels-bg).max(axis=2)
        profile = np.minimum(np.median(contrast[:,:shoulder],axis=1),
                             np.median(contrast[:,shoulder:],axis=1))
        # A filled bar must occupy the space between its shoulders down to
        # the foot. Combining walls across two bars leaves a strip of paper.
        body = img[start-1:axis_top, l:r+1]
        paper = np.median(body[:max(1, min(6, len(body)//4))], axis=0)
        contrast_grid = np.abs(body - paper).max(axis=2)
        if offset > 1:
            # On a heavily outlined bar both shoulder samples can fall on its
            # dark rim. Measure the body between the shoulders as well.
            profile = np.minimum(profile, np.median(contrast_grid, axis=1))
        interior = float(np.median(profile[-depth:]))
        if interior >= 18:
            unfilled = np.median(contrast_grid[-depth:], axis=0) < 15
            if np.mean(unfilled) > .15 or _longest_true_run(unfilled)[0] > max(1, int(width*.035)):
                continue
        # Filled top: subpixel half-contrast boundary. Outlined top: line center.
        threshold = max(18, interior*.50)
        visible = profile >= threshold
        for j in np.flatnonzero(visible & ~np.r_[False,visible[:-1]]):
            y = start-1+int(j)
            if j == 0 or y > stop:
                continue
            lw, rw = int(round(left))-x0, int(round(right))-x0
            wall_strip = img[y:axis_top, x0:x1].astype(np.int16)
            # Measure both sides on the same position throughout the bar, tolerating AA.
            wall_support = []
            wall_onsets = []
            for col in (lw, rw):
                patch = wall_strip[:,max(0,col-2):col+3]
                gradients = np.abs(np.diff(patch,axis=1)).max(axis=(1,2))
                present = gradients >= 12
                # A long wall below a floating marker can hide the gap in an
                # overall average. Check each wall immediately below the tip.
                head = present[:max(8, round(width * .35))]
                if np.mean(head) < .75 or _longest_true_run(~head)[0] >= 3:
                    break
                wall_support.append(np.mean(present))
                above = img[max(0,y-6):max(0,y-1), x0+max(0,col-2):x0+col+3].astype(np.int16)
                if above.size:
                    prior_edges = np.abs(np.diff(above, axis=1)).max(axis=(1,2))
                    wall_onsets.append(1 - np.mean(prior_edges >= 12))
            if len(wall_support) != 2 or min(wall_support) < .78:
                continue
            if interior < 18:
                # A white bar needs an unbroken dark outline, not a whisker cap.
                if j+1 >= len(profile):
                    continue
                end = j
                while end+1 < len(profile) and profile[end+1] >= threshold:
                    end += 1
                if end-j > max(4, h//150):
                    continue
                if not np.all(contrast_grid[j:end+1].max(axis=0) >= threshold):
                    continue
                top = start-1 + np.average(np.arange(j,end+1),weights=profile[j:end+1])
            else:
                if np.mean(visible[j:]) < .86:
                    continue
                # Dark outline can be much stronger than its fill; use outline center.
                if profile[j:min(j+3,len(profile))].max() > max(38,interior*1.6):
                    idx = np.arange(j,min(j+3,len(profile)))
                    weights = np.maximum(0, profile[idx]-interior)
                    top = start-1+np.average(idx,weights=weights)
                else:
                    top = y-1 + (threshold-profile[j-1]) / (profile[j]-profile[j-1])
                if width >= 16:
                    # Two overlaid round markers sometimes cover both shoulders.
                    # Their upper arcs do not span the central half of the bar.
                    margin = max(1, (r-l)//4)
                    signal = np.median(contrast_grid[:, margin:-margin], axis=1)
                    local = signal[j:min(len(signal),j+max(4,int(width*.3)))]
                    if len(local) and local[0] < threshold and np.any(local >= threshold):
                        k = j + int(np.flatnonzero(local >= threshold)[0])
                        top = start-2+k + (threshold-signal[k-1])/(signal[k]-signal[k-1])
                near = int(round(top)) - (start-1)
                top_band = contrast_grid[max(0, near-1):near+3]
                if not top_band.size or np.mean(top_band.max(axis=0) >= threshold) < .75:
                    continue
            if axis_top-top < 1.5:
                continue
            # Penalize shoulders starting below the first body edge (e.g. a lower cap).
            score = (min(wall_support) + .65 * max(wall_onsets, default=0)
                     - .18*abs(top-vlm_y_px)/radius - .25*abs(x_px-(left+right)/2)/width)
            if best is None or score > best[0]:
                best = (score, float(top), (left + right) / 2.0)
    return best[1:] if best is not None else None


def _horizontal_bar(payload):
    return (payload.get("chart_type") in ("bar", "grouped_bar", "stacked_bar")
            and payload.get("bar_orientation") == "horizontal")


def _horizontal_calibration(axis):
    calibration = calibrate_linear_x_axis(axis)
    if calibration["valid"]:
        ticks = sorted((x, v) for t in axis.get("ticks", []) if isinstance(t, dict)
                       and (x := parse_ratio(t.get("x_ratio"))) is not None and 0 <= x <= 1
                       and (v := parse_number(t.get("value"))) is not None)
        if any(x1 >= x2 or v1 >= v2 for (x1,v1), (x2,v2) in zip(ticks, ticks[1:])):
            return {"valid": False, "reason": "横向柱的刻度位置或数值不唯一递增"}
        calibration.update(min_ratio=ticks[0][0], max_ratio=ticks[-1][0])
    return calibration


def _refine_horizontal_bars(path, payload):
    """Locate solid horizontal ends within each labeled scale and category band."""
    named = _named_axes(payload, "x")
    main = payload.get("x_axis") or {}
    image = _imread_unicode(Path(path))
    h, w = image.shape[:2]
    info = {"applied": False, "points_refined": 0, "image_size": {"width": w, "height": h}}
    payload["cv_refinement"] = info
    for key, axis in (named or {str(main.get("axis_id") or ""): main}).items():
        if not _horizontal_calibration(axis)["valid"]:
            continue
        zero = next((parse_ratio(t.get("x_ratio")) for t in axis["ticks"]
                     if isinstance(t, dict) and parse_number(t.get("value")) == 0), None)
        if zero is None or not 0 <= zero < 1:
            continue
        points = [p for p in payload["points"] if (p.get("axis_id") or "") == key
                  or (not named and not p.get("axis_id"))]
        centers = sorted({y*h for p in points if (y := parse_ratio(p.get("position_y_ratio"))) is not None
                          and 0 <= y <= 1})
        for p in points:
            x, y = (parse_ratio(p.get("position_" + d + "_ratio")) for d in ("x", "y"))
            if (x is None or y is None or not 0 <= y <= 1 or not zero < x <= 1
                    or p.get("value_source") != "axis_position" or parse_number(p.get("printed_value")) is not None):
                continue
            origin, hint = round(zero*w), round(x*w)
            gap = min((abs(c-y*h) for c in centers if abs(c-y*h)>1), default=h*.12)
            band = min(25, max(2, int(.4*gap)))
            # Sample the fill inside the body. It must continue from the
            # labeled origin and terminate near the independently observed tip.
            seed = origin + max(3, round(.35*(hint-origin)))
            if not 0 <= origin < seed < min(hint, w-1):
                continue
            ends = []
            for row in range(max(0,round(y*h)-band), min(h,round(y*h)+band+1)):
                line = image[row].astype(np.int16)
                color = line[seed]
                if color.min() > 219:
                    continue
                mask = np.max(np.abs(line-color), axis=1) <= 26
                changes = np.flatnonzero(~mask)
                left = changes[changes < seed]
                right = changes[changes > seed]
                if not len(right):
                    continue
                start, end = (left[-1]+1 if len(left) else 0), right[0]
                if (abs(start-origin) <= max(3,w*.025) and end-start >= 5 and abs(end-hint) <= max(4,w*.05)
                        and end+2 < w and line[end+2].mean() >= color.mean()+15):
                    ends.append((row, end))
            if len(ends) < 3 or ends[-1][0]-ends[0][0]+1 != len(ends):
                continue
            if np.ptp([end for _,end in ends]) > 2:
                continue
            p["vlm_position_x_ratio"] = x
            p["cv_position_x_ratio"] = p["position_x_ratio"] = round(float(np.median([e for _,e in ends]))/w, 7)
            # Only center when both shoulders are inside the search band.
            if ends[0][0] > round(y*h)-band and ends[-1][0] < round(y*h)+band:
                p["vlm_position_y_ratio"] = y
                p["position_y_ratio"] = round((ends[0][0]+ends[-1][0])/(2*h), 7)
            info["points_refined"] += 1
        if (len(centers) == len(points) >= 4 and all(p.get("cv_position_x_ratio") is not None for p in points)
                and max(p["cv_position_x_ratio"] for p in points) > _horizontal_calibration(axis)["max_ratio"]):
            from .bar_rectangles import framed_horizontal_ticks
            frame = framed_horizontal_ticks(image, axis, points)
            if frame:
                ticks, right = frame
                for tick, px in ticks:
                    tick["vlm_x_ratio"] = tick["x_ratio"]
                    tick["x_ratio"] = round(px/w, 7)
                for p in points:
                    p["rectangle_axis_verified"] = ticks[-1][1] < p["cv_position_x_ratio"]*w <= right
    info["applied"] = bool(info["points_refined"])
    return info


def _named_axes(payload, dimension="y"):
    axes = payload.get(dimension + "_axes") or {}
    if isinstance(axes, list):
        return {str(a["axis_id"]): a for a in axes}
    return axes


def _interior_bar_origin(gray, frame, axis, xs):
    """Find a calibrated zero rule at which multiple bar bodies actually end."""
    ticks = [(parse_number(t.get("value")), t.get("y_ratio")) for t in axis.get("ticks", [])
             if "vlm_y_ratio" in t]
    ticks = [(v, y) for v, y in ticks if v is not None and y is not None]
    zeros = [y for v, y in ticks if v == 0]
    if len(zeros) != 1 or not min(v for v, _ in ticks) < 0 < max(v for v, _ in ticks):
        return None
    h = gray.shape[0]
    y = round(zeros[0] * h)
    left, right = frame["x_plot_span"]
    margin = max(3, round(h * .009))
    if y < 2 * margin or y + 2 * margin >= h or right <= left:
        return None
    if (gray[y, left:right] < 170).mean() < .86:
        return None
    centers = sorted(set(round(x) for x in xs if left < x < right))
    if len(centers) < 2:
        return None
    half = max(2, int(np.median(np.diff(centers)) * .22))
    ends = 0
    for x in centers:
        cols = slice(max(left, x-half), min(right, x+half+1))
        above = (gray[y-2*margin:y-margin, cols] < 210).mean()
        below = (gray[y+margin:y+2*margin, cols] < 210).mean()
        if min(above, below) > .45:
            return None  # A gridline crosses a bar body.
        ends += min(above, below) < .23 and max(above, below) > .6
    if ends >= 2:
        return y
    return None


def _solid_bar_tips(gray, frame, points):
    """Read a complete row of equally spaced, solid rectangles from pixel evidence."""
    if (len(points) < 4 or len({p.get("category") for p in points}) != len(points)
            or any(p.get("series") not in ("", None, "单系列") or
                   p.get("value_source") != "axis_position" for p in points)):
        return {}
    xs = [parse_ratio(p.get("position_x_ratio")) for p in points]
    if any(x is None for x in xs) or len(set(xs)) != len(xs):
        return {}
    hint_steps = np.diff(sorted(xs))
    if hint_steps.max() > 1.6 * hint_steps.min():
        return {}
    left, right = frame["x_plot_span"]
    foot = frame["y_baseline_top"]
    top = frame["y_top_spine"]
    if foot-top < 25:
        return {}
    band = gray[foot-4:foot-1, left+2:right]
    columns = np.flatnonzero(np.median(band, axis=0) < 210) + left+2
    runs = [g for g in np.split(columns, np.flatnonzero(np.diff(columns)>1)+1) if len(g)>=4]
    runs = [g for g in runs if not ((g[0] <= left+2 or g[-1] >= right-2)
                                    and len(g) <= max(4, .012*(right-left)))]
    if len(runs) != len(points):
        return {}
    widths = np.array([len(g) for g in runs])
    centers = np.array([g.mean() for g in runs])
    pitches = np.diff(centers)
    if (widths.max() > 1.25*widths.min() or pitches.max() > 1.2*pitches.min()
            or widths.min() < .3*np.median(pitches)):
        return {}
    tips = {}
    for idx, run, x in zip(np.argsort(xs), runs, centers):
        inner = run[len(run)//4:len(run)-len(run)//4]
        pixels = gray[top:foot, inner].astype(float)
        fill = float(np.median(pixels[-4:]))
        solid = (np.abs(pixels-fill) <= 20).mean(axis=1) >= .85
        breaks = np.flatnonzero(~solid)
        start = int(breaks[-1]+1) if breaks.size else 0
        # Repeated stripes, a second mark, or hollow bars do not prove a rectangle.
        if len(solid)-start < 4 or np.count_nonzero(solid[:max(0,start-2)]) > 2:
            return {}
        tips[int(idx)] = (top+start-.5, float(x))
    return tips


def _category_tick_centers(gray, frame, points, centers):
    """Verify one projecting x tick per single-series category below a signed plot."""
    if (len(points) < 3 or len(centers) != len(points) or len(set(centers.values())) != len(points)
            or len({p.get("category") for p in points}) != len(points)
            or any(p.get("series") not in (None, "", "单系列") for p in points)):
        return {}
    left, right = frame["x_plot_span"]
    base = round(frame["y_baseline"])
    stroke = max(1, base - frame["y_baseline_top"])
    band = gray[base+stroke+1:base+2*stroke+4, left+1:right]
    if len(band) < 3:
        return {}
    cols = np.flatnonzero((band < 155).mean(axis=0) >= .85) + left+1
    ticks = [g for g in np.split(cols, np.flatnonzero(np.diff(cols) > 1)+1) if len(g)]
    if len(ticks) != len(points) or any(len(g) > max(5, 3*stroke) for g in ticks):
        return {}
    xs = [float(g.mean()) for g in ticks]
    gaps = np.diff(xs)
    if (gaps.min() < 5 or gaps.max() > 1.18*gaps.min()
            or max(xs[0]-left, right-xs[-1]) > gaps.max()):
        return {}
    return dict(zip(sorted(centers, key=centers.get), xs))


def _annotation_bar_tips(path, payload):
    """Verify a full row of filled bars against the image zero rule and physical ticks."""
    axis = payload.get("y_axis") or {}
    points = payload["points"]
    if _named_axes(payload) or len(points) < 2:
        return None
    ticks = axis.get("ticks") or []
    if not all(isinstance(t, dict) for t in ticks):
        return None
    zero = next((parse_ratio(t.get("y_ratio")) for t in ticks if isinstance(t,dict)
                 and parse_number(t.get("value")) == 0), None)
    xs = [parse_ratio(p.get("position_x_ratio")) for p in points]
    if zero is None or any(x is None for x in xs) or len(set(xs)) != len(xs):
        return None
    img = _imread_unicode(Path(path))
    h,w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    mask = (cv2.cvtColor(img,cv2.COLOR_BGR2HSV)[:,:,1] > 55).astype("uint8")
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    bars = sorted((int(x), int(y), int(bw), int(bh), i)
                  for i,(x,y,bw,bh,area) in enumerate(stats[1:], 1)
                  if bw >= 4 and bh >= 5 and area >= .55*bw*bh
                  and abs(y+bh - zero*h) <= max(6,.035*h))
    if len(bars) != len(points):
        return None
    centers = [x+(bw-1)/2 for x,y,bw,bh,i in bars]
    pitch = np.median(np.diff(centers))
    if (any(abs(x*w-c) > .45*pitch for x,c in zip(sorted(xs),centers))
            or any(a[0]+a[2] >= b[0] for a,b in zip(bars,bars[1:]))):
        return None
    frames = [a for a in _bar_axes(gray) if 0 < bars[0][0]-a["x_spine"] < pitch]
    if len(frames) != 1 or len(frames[0]["tick_ys"]) < len(ticks):
        return None
    physical = frames[0]["tick_ys"]
    observed = [parse_ratio(t.get("y_ratio")) for t in ticks]
    if any(y is None for y in observed):
        return None
    snapped = [min(physical,key=lambda yy:abs(yy-y*h)) for y in observed]
    if (len(set(snapped)) != len(ticks) or any(abs(t-y*h) > max(5,.03*h) for t,y in zip(snapped,observed))
            or not calibrate_linear_y_axis({**axis,"ticks":[dict(t,y_ratio=v/h) for t,v in zip(ticks,snapped)]})["valid"]):
        return None
    caps = []
    for x,y,bw,bh,i in bars:
        core = slice(x+bw//5,x+bw-bw//5)
        rows = np.flatnonzero((labels[y:y+bh,core] == i).mean(axis=1) >= .8)
        if not len(rows) or rows[0] > max(3,.05*bh):
            return None
        tip = y+int(rows[0])
        for above in range(tip-1,max(-1,tip-5),-1):
            if (gray[above,core] < 110).mean() < .8:
                break
            tip = above
        caps.append(tip)
    for tick, old, new in zip(ticks,observed,snapped):
        tick.update(vlm_y_ratio=old, y_ratio=round(new/h,7))
    for i,c,y in zip(np.argsort(xs),centers,caps):
        p = points[i]
        p.update(vlm_position_x_ratio=p["position_x_ratio"],vlm_position_y_ratio=p["position_y_ratio"],
                 position_x_ratio=round(c/w,7),position_y_ratio=round(y/h,7),cv_position_y_ratio=round(y/h,7))
    return {"applied":True, "image_size":{"width":w,"height":h}, "ticks_refined":len(ticks),
            "points_refined":len(points), "points_skipped":0}


def refine_bar_y_ratios_with_cv(image_path, chart_data):
    points = chart_data.get("points") or []
    chart_data.pop("bar_statistic_evidence", None)
    for point in points:
        point.pop("whisker_measurement", None)
        point.pop("cv_position_y_ratio", None)
    if chart_data.get("chart_type") == "stacked_bar":
        from .bar_rectangles import refine_stack_boundaries
        count = 0
        if (len(points) >= 2 and Path(image_path).is_file() and not _horizontal_bar(chart_data)
                and any("segment_start_ratio" in p for p in points)):
            image = _imread_unicode(Path(image_path))
            if image is not None:
                count = refine_stack_boundaries(image, points)
        result = {"applied": bool(count), "points_refined": count, "points_skipped": len(points) - count}
        chart_data["cv_refinement"] = result
        return result
    for point in points:
        point.pop("rectangle_axis_verified", None)
        point.pop("cv_position_x_ratio", None)
        point.pop("category_anchor", None)
    eligible = {id(p) for p in points if p.get("review_status") == "ok"}
    from . import bar_rectangles
    horizontal = _horizontal_bar(chart_data)
    image = None
    if (not horizontal and chart_data.get("chart_type") in ("bar","grouped_bar") and
            len(points)>=6 and len(eligible)==len(points) and
            all(parse_ratio(p.get("position_y_ratio")) is not None for p in points)):
        image = _imread_unicode(Path(image_path))
        if bar_rectangles.vertical_facets(image, chart_data):
            result = {"applied":True,"points_refined":len(points),"points_skipped":0,
                      "image_size":{"width":image.shape[1],"height":image.shape[0]},
                      "rectangle_endpoints":len(points),"ticks_refined":sum(len(a["ticks"]) for a in chart_data["y_axes"].values())}
            chart_data["cv_refinement"] = result
            return result
    if horizontal and chart_data.get("chart_type") in ("bar","grouped_bar") and len(points)>=8:
        image = _imread_unicode(Path(image_path))
        if not _named_axes(chart_data,"x"):
            count=bar_rectangles.aligned_horizontal_strips(image, chart_data.get("x_axis") or {}, points)
            if count:
                result=dict(applied=True,points_refined=count,points_skipped=len(points)-count,
                            image_size=dict(width=image.shape[1],height=image.shape[0]))
                chart_data["cv_refinement"]=result
                return result
        if ((len(eligible)==len(points) and bar_rectangles.repeated_horizontal_axes(image, chart_data)) or
                bar_rectangles.horizontal_facets(image, chart_data)):
            measured = sum(p.get("cv_position_x_ratio") is not None for p in points)
            result = {"applied":True, "image_size":{"width":image.shape[1],"height":image.shape[0]},
                      "points_refined":measured,"points_skipped":len(points)-measured,"rectangle_endpoints":measured}
            chart_data["cv_refinement"] = result
            return result
    result = _refine_bar_geometry(image_path, chart_data)
    if chart_data.get("bar_statistic_evidence") == "scatter_mean_and_symmetric_caps":
        return result
    frames = list((result.get("axes") or {}).values())
    single_series = len({p.get("series") for p in points}) == 1
    outline_frame = (frames[0] if not horizontal and len(frames)==1 and result.get("ticks_refined",0)>=3
                     and len(eligible)==len(points) and "y_baseline_top" in frames[0]
                     and ((single_series and len(points)>=4 and "bar_origin_px" not in frames[0])
                          or (not single_series and len(points)>=6)) else None)
    if points and all(p.get("solid_bar_verified") for p in points):
        if outline_frame:
            bar_rectangles.refine_outline_centers(image if image is not None else _imread_unicode(Path(image_path)),
                                                  points, outline_frame)
        return result
    other = chart_data.get("chart_type")=="other" and chart_data.get("bar_orientation")=="vertical"
    if (chart_data.get("chart_type") not in ("bar","grouped_bar") and not other) or len(points)<2:
        return result
    dimension = "x" if horizontal else "y"
    named = _named_axes(chart_data, dimension)
    groups = [(axis, [p for p in points if p.get("axis_id")==key]) for key,axis in named.items()]
    if not groups:
        groups = [(chart_data.get(dimension+"_axis") or {}, points)]
    groups = [(a, ps) for a,ps in groups if all(id(p) in eligible for p in ps)]
    tick_sets = list((result.get("axes") or {}).values())
    physical = tick_sets[0] if len(tick_sets)==1 else None
    if image is None:
        image = _imread_unicode(Path(image_path))
    measured = bar_rectangles.refine(image, groups, horizontal, physical_axis=physical)
    if measured:
        if (not horizontal and physical and physical.get("y_baseline") is not None and
                measured == len(points) and len(points) >= 6 and
                len({p.get("series") for p in points}) == 1):
            corrected = bar_rectangles.correct_diagonal_category_labels(image, points, physical["y_baseline"])
            if corrected and isinstance(chart_data.get("categories"), list):
                chart_data["categories"] = [corrected.get(name, name) for name in chart_data["categories"]]
        if other and measured==len(points):
            chart_data["chart_type"]="grouped_bar" if len(set(p.get("series") for p in points))>1 else "bar"
        result.update(applied=True, rectangle_endpoints=measured,
                      points_refined=sum(p.get("cv_position_"+dimension+"_ratio") is not None for p in points))
        result["points_skipped"] = len(points)-result["points_refined"]
    if outline_frame:
        bar_rectangles.refine_outline_centers(image, points, outline_frame)
    return result


def _refine_bar_geometry(image_path, chart_data):
    """Refine image-only positions with the local spine and linear ticks for each bar."""
    if _horizontal_bar(chart_data):
        return _refine_horizontal_bars(image_path, chart_data)
    suspects = []
    if chart_data.get("chart_type") in ("bar","grouped_bar"):
        named = _named_axes(chart_data)
        for point in chart_data.get("points", []):
            if point.get("value_source") != "printed_label" or point.get("review_status") != "ok":
                continue
            axis = named.get(point.get("axis_id")) if named else chart_data.get("y_axis")
            fit = calibrate_linear_y_axis(axis)
            y = parse_ratio(point.get("position_y_ratio"))
            printed = parse_number(point.get("printed_value"))
            if not fit["valid"] or printed is None or y is None or not fit["min_ratio"] <= y <= fit["max_ratio"]:
                continue
            ticks = [parse_number(t.get("value")) for t in axis["ticks"] if isinstance(t,dict)]
            if 0 not in ticks or any(v is None or v < 0 for v in ticks):
                continue
            height = fit["slope"]*y + fit["intercept"]
            # A small auxiliary number printed high inside a positive bar
            # cannot explain its visible height. Independently locate the cap.
            if height - printed <= .20 * max(ticks) or height <= 1.6 * printed:
                continue
            suspects.append((point, printed))
            point["annotation_value"] = point.pop("printed_value")
            point["value_source"] = "axis_position"
            point.pop("cv_position_y_ratio", None)
    info = _annotation_bar_tips(image_path, chart_data) if suspects else None
    independent_caps = info is not None
    if independent_caps:
        chart_data["cv_refinement"] = info
    else:
        info = _refine_vertical_bar_geometry(image_path, chart_data)
    for point, printed in suspects:
        # Suspects had their old cv_position_y_ratio removed before this pass.
        # A two-wall cap measured against this axis is also independent evidence.
        measured_cap = (point.get("cv_position_y_ratio") is not None
                        and point.get("review_status") == "ok" and info.get("ticks_refined", 0) >= 2)
        if not independent_caps and not measured_cap:
            point.update(value_source="unknown", review_status="review", position_y_ratio=None)
            note = f"图中文字 {printed:g} 与所在高度不符，尚未定位到柱顶"
        else:
            note = f"图中文字 {printed:g} 与所在高度不符，改按实际柱顶和轴刻度估读"
        point["note"] = "；".join(filter(None, [point.get("note"), note]))
    return info


def _refine_vertical_bar_geometry(image_path, chart_data):
    chart_type = chart_data.get("chart_type")
    main = chart_data.get("y_axis") or {}
    named = _named_axes(chart_data)
    for axis in [main, *named.values()]:
        axis.pop("verified_plot_top_ratio", None)
    for point in chart_data.get("points") or []:
        point.pop("solid_bar_verified", None)
        point.pop("framed_bar_verified", None)
    info = {"applied": False}
    chart_data["cv_refinement"] = info
    if chart_type not in ("bar", "grouped_bar") or not any(
        a.get("scale") == "linear" for a in list(named.values())+[main]
    ):
        info["reason"] = "非线性纵轴或非柱状图"
        return info
    img = _imread_unicode(Path(image_path))
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    detected = _bar_axes(gray)
    info["image_size"] = {"width": w, "height": h}
    if not detected:
        info["reason"] = "未检测到坐标轴"
        return info
    points = chart_data.get("points") or []
    centers = _bar_centers(points, w)
    _align_bar_columns(img, detected, centers, points)
    tick_centers = {}
    if len(detected) == 1 and not named:
        signed_values = [parse_number(t.get("value")) for t in main.get("ticks", []) if isinstance(t, dict)]
        at_baseline = [p for p in points if (y := parse_ratio(p.get("position_y_ratio"))) is not None
                       and any(parse_number(t.get("value")) == 0 and (z := parse_ratio(t.get("y_ratio"))) is not None
                               and abs(y-z) < .005 for t in main.get("ticks",[]) if isinstance(t,dict))]
        if (any(v is not None and v < 0 for v in signed_values) and any(v is not None and v > 0 for v in signed_values)
                or at_baseline):
            tick_centers = _category_tick_centers(gray, detected[0], points, centers)
            centers.update(tick_centers)
    ordered_x = [-math.inf, *sorted(set(centers.values())), math.inf]
    neighbors = {x: (left, right) for left, x, right in zip(ordered_x, ordered_x[1:], ordered_x[2:])}
    # An implicit shared scale can be split only when its ticks can actually be
    # paired on each sub-axis. Never invent additional tick values.
    implicit = len(detected) > 1 and not named
    if implicit:
        from copy import deepcopy
        named = {f"axis_{i+1}": deepcopy(main) for i in range(len(detected))}
        chart_data["y_axes"] = named
    keys = list(named) or [""]
    def position(key):
        anchor = parse_ratio(named[key].get("x_ratio"))
        if anchor is not None:
            return anchor*(w-1)
        group = [centers[i] for i,p in enumerate(points) if i in centers and p.get("axis_id")==key]
        return min(group) if group else float("inf")
    if named:
        keys.sort(key=position)
    bindings = {}
    transforms = {}
    solid_tips = {}
    ticks_refined = 0
    if len(keys) == len(detected):
        for key, a in zip(keys, detected):
            axis = named[key] if named else main
            bindings[key] = a
            if axis.get("scale") == "linear":
                if len(detected) == 1:
                    solid_tips = _solid_bar_tips(gray, a, points)
                # A boxed plot can continue above its highest *labeled* tick.
                # Anchor verified solid bars to a complete regular grid ending at zero.
                if solid_tips:
                    labels = sorted((t for t in axis.get("ticks", []) if isinstance(t, dict)
                                     and parse_number(t.get("value")) is not None
                                     and parse_ratio(t.get("y_ratio")) is not None),
                                    key=lambda t: -parse_number(t["value"]))
                    ys = a["tick_ys"]
                    if (len(labels) == len(ys) == len(axis["ticks"]) and len(ys) >= 3
                            and parse_number(labels[-1]["value"]) == 0
                            and abs(ys[-1]-a["y_baseline"]) <= 2
                            and np.all(np.diff([parse_ratio(t["y_ratio"]) for t in labels]) > 0)
                            and 0 <= ys[0]-a["y_top_spine"] <= np.median(np.diff(ys))
                            and _linear_tick_mapping([(t,parse_number(t["value"]),0,y) for t,y in zip(labels,ys)],h)):
                        for tick,y in zip(labels,ys):
                            tick["vlm_y_ratio"] = parse_ratio(tick["y_ratio"])
                            tick["y_ratio"] = round(y/h,7)
                        axis["verified_plot_top_ratio"] = a["y_top_spine"]/h
                    else:
                        solid_tips = {}
                n_ticks = len(axis["ticks"]) if solid_tips else _refine_ticks_with_cv(axis, a, h)
                if n_ticks == 0 and len(axis.get("ticks", [])) >= 3:
                    # Illustrator/ggplot frames sometimes have no outward tick strokes.
                    # Use printed numbers beside a continuous top border as independent anchors.
                    top = int(a.get("y_top_spine", 0))
                    left, right = map(int,a["x_plot_span"])
                    cap = gray[max(0,top-2):top+3,max(0,left):min(w,right+1)]
                    if cap.size and np.max(np.mean(cap < 150,axis=1))>.85:
                        from .bar_rectangles import _ocr_words
                        words = _ocr_words(img[:int(a["y_baseline"])+5,max(0,left-round(.13*w)):left])
                        anchors=[]
                        for t in axis["ticks"]:
                            v = parse_number(t.get("value"))
                            guess = parse_ratio(t.get("y_ratio"))
                            hits = [y for text,_,y in words if v is not None and guess is not None
                                    and re.fullmatch(r"[-−+]?\d+(?:\.\d+)?",text.strip())
                                    and parse_number(text)==v and abs(y-guess*h)<=max(5,.012*h)]
                            if len(hits)!=1:
                                break
                            anchors.append((t,v,guess,hits[0]))
                        anchors.sort(key=lambda item:item[3])
                        if (len(anchors)==len(axis["ticks"]) and _linear_tick_mapping(anchors,h)
                                and 0<anchors[0][3]-top<=1.05*np.median(np.diff([i[3] for i in anchors]))):
                            for t,_,old,y in anchors:
                                t.update(vlm_y_ratio=old,y_ratio=round(y/h,7))
                            axis["verified_plot_top_ratio"]=top/h
                            n_ticks=len(anchors)
                ticks_refined += n_ticks
                snapped = [t for t in axis.get("ticks", []) if "vlm_y_ratio" in t]
                if len(snapped) == len(axis.get("ticks", [])) == len(a["tick_ys"]) and len(snapped) >= 3:
                    locations = sorted((t["y_ratio"]*h, parse_number(t.get("value"))) for t in snapped)
                    ys = [y for y,_ in locations]
                    top = int(a.get("y_top_spine", 0))
                    left, right = map(int,a["x_plot_span"])
                    cap = gray[max(0,top-2):top+3,max(0,left):min(w,right+1)]
                    if (cap.size and np.max(np.mean(cap < 150, axis=1)) > .85 and
                            0 < ys[0]-top <= 1.05*np.median(np.diff(ys)) and
                            np.max(np.abs(np.array(ys)-sorted(a["tick_ys"]))) < 1.5 and
                            all(v is not None for _,v in locations) and
                            _linear_tick_mapping([(None,v,0,y) for y,v in locations],h)):
                        axis["verified_plot_top_ratio"] = top/h
                if len(snapped) >= 2:
                    old = [t["vlm_y_ratio"] for t in snapped]
                    new = [t["y_ratio"] for t in snapped]
                    if np.ptp(old) > .02:
                        transforms[key] = np.polyfit(old, new, 1)
                if implicit and n_ticks < 2:
                    axis["scale"] = "unknown"
                origin = _interior_bar_origin(gray, a, axis, centers.values())
                if origin is not None:
                    a["bar_origin_px"] = origin
                    a["bar_origin_top"] = _baseline_top(gray, origin, a["x_plot_span"])
                    axis["baseline_value"] = 0
                elif n_ticks and axis.get("baseline_value") is None:
                    for tick in axis["ticks"]:
                        if "vlm_y_ratio" in tick and abs(tick["y_ratio"] * h - a["y_baseline"]) <= 1:
                            axis["baseline_value"] = parse_number(tick["value"])
                            break
    points_refined = skipped = 0
    for i, pt in enumerate(points):
        x = round(centers[i]) if i in centers else None
        options = [key for key,a in bindings.items()
                   if x is not None and a["x_spine"] < x <= a["x_plot_span"][1]+1]
        key = options[-1] if options else pt.get("axis_id","")
        if not named and key == (main.get("axis_id") or "main"):
            key = ""
        if named and key in named:
            pt["axis_id"] = key
        if i in tick_centers:
            pt.setdefault("vlm_position_x_ratio", pt.get("position_x_ratio"))
            pt["position_x_ratio"] = round(tick_centers[i] / w, 7)
        if pt.get("value_source") != "axis_position" or parse_number(pt.get("printed_value")) is not None:
            continue
        yr = parse_ratio(pt.get("position_y_ratio"))
        axis = named.get(key, main)
        if yr is None or not 0 <= yr <= 1 or key not in bindings or axis.get("scale") != "linear":
            skipped += 1
            continue
        pt["vlm_position_y_ratio"] = yr
        if key in transforms:
            # A model point exactly on its labeled zero follows that measured
            # tick. Fitting all ticks can shift it a fraction of a pixel.
            zero_tick = next((t for t in axis.get("ticks", []) if isinstance(t, dict)
                              and parse_number(t.get("value")) == 0
                              and (old_zero := parse_ratio(t.get("vlm_y_ratio"))) is not None
                              and abs(yr - old_zero) <= 1e-7), None)
            yr = zero_tick["y_ratio"] if zero_tick else float(np.polyval(transforms[key], yr))
            if not 0 <= yr <= 1 and i not in solid_tips:
                pt["review_status"] = "review"
                skipped += 1
                continue
            pt["position_y_ratio"] = round(yr, 7)
        if x is None:
            skipped += 1
            continue
        frame = bindings[key]
        base = frame.get("bar_origin_px", frame["y_baseline"])
        axis_top = frame.get("bar_origin_top", frame["y_baseline_top"])
        hint = round(yr*h)
        near_zero = "bar_origin_px" in frame and abs(hint-base) <= max(8, h*.035)
        inverted = "bar_origin_px" in frame and hint > base and not near_zero
        if i in solid_tips:
            detected_bar = solid_tips[i]
        elif near_zero:
            # A whisker or a single dot can cross zero while the bar cannot be
            # resolved. Require a body of plausible width on exactly one side.
            gaps = [abs(centers[i]-v) for v in neighbors[centers[i]] if math.isfinite(v)]
            min_width = max(4, .32*min(gaps)) if gaps else 4
            up = _detect_bar_top_and_center(img, x, base, min(base,hint), axis_top,
                                            neighbors[centers[i]], min_width)
            flipped = h-1-base
            down = _detect_bar_top_and_center(img[::-1], x, flipped, min(flipped,h-1-hint),
                                              _baseline_top(gray[::-1], flipped, frame["x_plot_span"]),
                                              neighbors[centers[i]], min_width)
            if i in tick_centers:
                tolerance = max(2, .08 * min(gaps))
                if up and abs(up[1] - x) > tolerance:
                    up = None
                if down and abs(down[1] - x) > tolerance:
                    down = None
            if bool(up) == bool(down):
                pt["review_status"] = "review"
                pt["position_y_ratio"] = None
                pt["category_anchor"] = {"x":pt["position_x_ratio"], "y":round(float(base)/h,7)}
                pt["note"] = "; ".join(filter(None, [pt.get("note"), "零线附近无法唯一分辨柱体顶边和误差棒"]))
                skipped += 1
                continue
            detected_bar, inverted = up or down, down is not None
        elif inverted:
            flipped = h - 1 - base
            edge = _baseline_top(gray[::-1], flipped, frame["x_plot_span"])
            detected_bar = _detect_bar_top_and_center(img[::-1], x, flipped, h-1-round(yr*h),
                                                      edge, neighbors[centers[i]])
        else:
            detected_bar = _detect_bar_top_and_center(img, x, base, hint, axis_top, neighbors[centers[i]])
        if detected_bar is None:
            skipped += 1
            continue
        y, center_x = detected_bar
        if inverted:
            y = h-1-y
        ratio = round(y/h, 7)
        if abs(ratio-yr) > .08 and i not in solid_tips:
            pt["review_status"] = "review"
            skipped += 1
            continue
        pt["cv_position_y_ratio"] = ratio
        if i in solid_tips:
            pt["solid_bar_verified"] = True
        elif "verified_plot_top_ratio" in (named.get(key,main)) and abs(ratio-yr) <= .02:
            pt["framed_bar_verified"] = True
        pt["position_y_ratio"] = ratio
        original_x = parse_ratio(pt["position_x_ratio"])
        left, right = bindings[key]["x_plot_span"]
        if left <= center_x <= right and (i in solid_tips or abs(center_x / w - original_x) <= .08):
            pt.setdefault("vlm_position_x_ratio", original_x)
            pt["position_x_ratio"] = round(center_x / w, 7)
        pt["note"] = "; ".join(filter(None, [pt.get("note"), f"CV 精修柱顶比例 {yr:.4f}->{ratio:.4f}"]))
        points_refined += 1
    first = detected[0]
    if len(bindings) == 1 and not named and ticks_refined >= 3 and "bar_origin_px" in first:
        from .bar_whiskers import refine_zero_crossing_means
        if refine_zero_crossing_means(img, points, first):
            chart_data["bar_statistic_evidence"] = "scatter_mean_and_symmetric_caps"
            points_refined, skipped = len(points), 0
    info.update(applied=True, axes=bindings, y_baseline_px=first["y_baseline"],
                x_spine_px=first["x_spine"], detected_ticks_count=len(first["tick_ys"]),
                ticks_refined=ticks_refined, points_refined=points_refined, points_skipped=skipped)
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

    y_ticks_refined = _refine_ticks_with_cv(y_axis, axes, h, allow_spine_affine=False)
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


def _within_verified_plot(point, axis, y, first_tick):
    top = axis.get("verified_plot_top_ratio")
    return ((point.get("solid_bar_verified") is True or point.get("framed_bar_verified") is True)
            and top is not None and y is not None
            and point.get("cv_position_y_ratio") == point.get("position_y_ratio")
            and 0 <= top <= y < first_tick)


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
    for dimension in ("y", "x") if _horizontal_bar(payload) else ("y",):
        axes = payload.get(dimension + "_axes")
        if axes is None:
            continue
        if not isinstance(axes, (dict, list)):
            raise ValueError("y_axes 应为坐标轴映射或数组")
        items = axes.items() if isinstance(axes, dict) else (
            (a.get("axis_id") if isinstance(a, dict) else None, a) for a in axes
        )
        seen = set()
        for name, axis in items:
            if not isinstance(name, str) or not name.strip() or name in seen:
                raise ValueError("每根纵轴必须具有唯一非空 axis_id")
            if not isinstance(axis, dict) or not isinstance(axis.get("ticks"), list):
                raise ValueError("y_axes 中每个纵轴必须提供 ticks 数组")
            seen.add(name)
    for point in payload["points"]:
        for field in ("category", "series", "panel_id", "axis_id", "value_source", "confidence", "review_status"):
            if isinstance(point.get(field), (list, dict)):
                raise ValueError(f"数据点的 {field} 格式错误")


def _bar_endpoint_value(coordinate, axis, dimension, calibration):
    """Return the calibrated value and whether it used the tick line outside its labels."""
    if not calibration.get("valid") or coordinate is None or not 0 <= coordinate <= 1:
        return None, False
    if calibration["min_ratio"] <= coordinate <= calibration["max_ratio"]:
        return calibration["slope"] * coordinate + calibration["intercept"], False
    ticks = [(ratio, value) for tick in axis.get("ticks", []) if isinstance(tick, dict)
             and (ratio := parse_ratio(tick.get(dimension + "_ratio"))) is not None
             and (value := parse_number(tick.get("value"))) is not None]
    value = extrapolate_ticks(ticks, coordinate)
    return value, value is not None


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
    horizontal = _horizontal_bar(payload)
    dimension = "x" if horizontal else "y"
    unit = unit_text(payload.get(dimension + "_unit"))
    if not unit and re.fullmatch(r"\s*(?:(?:number|no\.?)\s+of\s+|#\s*)genes\s*",
                                 str(payload.get(dimension+"_label") or ""), re.I):
        unit = "genes"
    main = payload.get(dimension + "_axis") or {}
    named = _named_axes(payload, dimension)
    calibrate = _horizontal_calibration if horizontal else calibrate_linear_y_axis
    default_calibration = calibrate(main)
    calibrations = {key: calibrate(axis) for key, axis in named.items()}
    x_calibration = calibrate_linear_x_axis(payload.get("x_axis"))
    points = payload.get("points") or []

    rows: list[dict[str, str]] = []
    ok_count = 0
    review_count = 0

    normalized_points = []
    for pt in points:
        axis_id = str(pt.get("axis_id") or "")
        unresolved = {"valid": False, "reason": "未能确认数值轴"}
        if calibrations:
            calibration = calibrations.get(axis_id, unresolved)
        else:
            main_id = str(main.get("axis_id") or "main")
            calibration = default_calibration if axis_id in ("", main_id) else unresolved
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
        coordinate = pos_x_ratio if horizontal else pos_ratio
        raw_axis = named.get(axis_id, main)
        printed_val = parse_number(pt.get("printed_value"))

        final_val: float | None = None
        final_x_val: float | None = None
        review_status = "ok"
        tick_extrapolated = False
        is_bar = payload.get("chart_type") in {"bar","grouped_bar","stacked_bar"}
        if orig_status != "ok" or confidence not in ("medium", "high"):
            review_status = "review"
            value_source = "unknown"
            if not note_parts:
                note_parts.append("模型标为不确定或缺少有效的置信度/复核状态")
        elif value_source == "axis_position" and printed_val is not None:
            value_source = "printed_label"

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
        elif value_source == "axis_position" and payload.get("chart_type") == "stacked_bar":
            start = parse_ratio(pt.get("segment_start_ratio"))
            start_value, start_outside = _bar_endpoint_value(start, raw_axis, dimension, calibration)
            end_value, end_outside = _bar_endpoint_value(coordinate, raw_axis, dimension, calibration)
            if start_value is not None and end_value is not None:
                final_val = end_value - start_value
                tick_extrapolated = start_outside or end_outside
                note_parts.append("按同一数值轴上的柱段两端换算")
            else:
                note_parts.append("堆叠柱段需要图中可见且能在同一线性刻度轴上换算的两个端点")
        elif value_source == "axis_position":
            if coordinate is None or not (0.0 <= coordinate <= 1.0):
                review_status = "review"
                note_parts.append(f"缺少有效 position_{dimension}_ratio")
            elif not calibration.get("valid"):
                review_status = "review"
                note_parts.append(str(calibration.get("reason") or "纵轴未能标定"))
            elif not calibration["min_ratio"] <= coordinate <= calibration["max_ratio"]:
                if is_bar:
                    final_val, tick_extrapolated = _bar_endpoint_value(coordinate, raw_axis, dimension, calibration)
                if final_val is None:
                    review_status="review"
                    note_parts.append("点位超出已标注范围，刻度不足以支持线性外推")
            else:
                final_val = float(calibration["slope"] * coordinate + calibration["intercept"])
                # A bar ending on its labeled zero tick must not acquire a
                # tiny artificial value from the least-squares intercept.
                if any(parse_number(t.get("value")) == 0 and (z := parse_ratio(t.get(dimension + "_ratio"))) is not None
                       and abs(coordinate-z) <= 1e-7 for t in raw_axis.get("ticks", []) if isinstance(t, dict)):
                    final_val = 0.0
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
        elif horizontal:
            final_x_val = final_val
        elif x_calibration.get("valid") and pos_x_ratio is not None and 0.0 <= pos_x_ratio <= 1.0:
            final_x_val = x_calibration["slope"] * pos_x_ratio + x_calibration["intercept"]

        if tick_extrapolated:
            note_parts.append("刻度外推：柱端在标注刻度之外，按同一线性轴的已标注刻度估算")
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
                "tick_extrapolated": tick_extrapolated,
                "review_status": review_status,
                "note": "; ".join(note_parts),
            })
        rows.append(
            {
                "panel_id": panel_id,
                "category": category,
                "series": series,
                "value": "" if final_val is None else f"{final_val:.15g}",
                "axis_id": axis_id,
                "tick_extrapolated": "true" if tick_extrapolated else "",
                "x_value": "" if final_x_val is None else f"{final_x_val:.15g}",
                "unit": point_unit,
                "value_source": value_source,
                "position_x_ratio": "" if pos_x_ratio is None else f"{pos_x_ratio:.6g}",
                "position_y_ratio": "" if pos_ratio is None else f"{pos_ratio:.8g}",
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
        "calibration": default_calibration,
        "axis_calibrations": calibrations,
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
