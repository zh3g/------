"""Rule-based risk audit for non-zero vertical axes in bar charts.

This module consumes already-recognized structure; it neither reads images nor
changes chart/source values. Its result is an explainable review prompt, not a
finding of misconduct.

Input contract (mapping):
    axis = {
        "ticks": [{"value": number, "coord": pixel_y}, ...],
        "direction": "increasing_up",
        "scale_type": "linear",
        "unit": "kg" | ""  # empty string explicitly means unitless
        "baseline_value": number,
    }
Ticks must be supplied in physical bottom-to-top order. At least three
value/position pairs are required to check that the recognized scale is linear.
Each bar is {"value": number, "unit": optional matching unit, "label": optional}.
"baseline_value" may instead be passed as the keyword argument.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

CONFIRMED_TRUNCATED = "confirmed_truncated"
NOT_TRUNCATED = "not_truncated"
REVIEW = "review"
LINEARITY_TOLERANCE = 0.03


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _review(*reasons: str) -> dict[str, Any]:
    return {
        "status": REVIEW,
        "axis_truncated": None,
        "axis_start": None,
        "baseline_value": None,
        "visual_amplification": [],
        "evidence": [],
        "review_reasons": list(reasons),
        "limitations": _LIMITATIONS,
    }


_LIMITATIONS = (
    "仅依据输入的识别结构计算，不验证图像识别本身；结果是表达风险提示，不证明欺诈或作者意图。",
    "仅适用于刻度方向、单位、线性轴和柱基线均明确的柱状图；不适用于对数/非线性轴、堆叠柱、误差线等未建模情形。",
    "视觉差距倍数是相对零基线的成对高度差百分比与数据差百分比之比；不代表主观感知或因果结论。",
)


def audit_axis_truncation(
    axis: Mapping[str, Any],
    bars: Sequence[Mapping[str, Any]],
    *,
    baseline_value: float | None = None,
    linearity_tolerance: float = LINEARITY_TOLERANCE,
) -> dict[str, Any]:
    """Audit a recognized vertical axis and bar values using CPU-only rules.

    Status is one of ``confirmed_truncated``, ``not_truncated``, or ``review``.
    Confirmation requires a validated linear increasing-up axis whose visible
    bottom tick and bar baseline agree. Pairwise amplification evidence is
    emitted only for same-sign, non-zero values with positive visible heights.
    """
    if not isinstance(axis, Mapping):
        return _review("纵轴结构缺失或格式不正确。")
    if axis.get("scale_type") != "linear":
        return _review("纵轴类型未明确为线性；非线性或未知刻度不作截断判断。")
    if axis.get("direction") != "increasing_up":
        return _review("纵轴数值方向未知或不受支持；需确认数值是否向上递增。")
    if "unit" not in axis or axis.get("unit") is None:
        return _review("纵轴单位未识别（需明确单位或明确标记为无量纲）。")

    raw_ticks = axis.get("ticks")
    if not isinstance(raw_ticks, Sequence) or isinstance(raw_ticks, (str, bytes)) or len(raw_ticks) < 3:
        return _review("可验证线性的纵轴刻度不足 3 个。")
    ticks: list[tuple[float, float]] = []
    for tick in raw_ticks:
        if not isinstance(tick, Mapping) or not _number(tick.get("value")) or not _number(tick.get("coord")):
            return _review("刻度值或图像位置缺失/无效，无法验证刻度方向和线性。")
        ticks.append((float(tick["value"]), float(tick["coord"])))
    if any(b[0] <= a[0] or b[1] >= a[1] for a, b in zip(ticks, ticks[1:])):
        return _review("刻度未按物理底部到顶部严格递增，或刻度位置顺序矛盾。")

    value_span = ticks[-1][0] - ticks[0][0]
    if value_span <= 0:
        return _review("纵轴刻度跨度无效。")
    # Fit value = slope * image_y + intercept and reject visibly non-linear spacing.
    xs = [coord for _, coord in ticks]
    ys = [value for value, _ in ticks]
    n = len(ticks)
    denom = n * sum(x * x for x in xs) - sum(xs) ** 2
    if abs(denom) < 1e-12:
        return _review("刻度图像位置重合，无法检验线性刻度。")
    slope = (n * sum(x * y for x, y in zip(xs, ys)) - sum(xs) * sum(ys)) / denom
    intercept = (sum(ys) - slope * sum(xs)) / n
    max_residual = max(abs((slope * x + intercept) - y) for x, y in zip(xs, ys))
    if slope >= 0 or max_residual > value_span * linearity_tolerance:
        return _review("刻度间距不符合容差内的线性递增轴，可能为非线性轴或识别异常。")

    baseline = baseline_value if baseline_value is not None else axis.get("baseline_value")
    if not _number(baseline):
        return _review("柱状图基线数值未知，无法确认纵轴起点是否就是柱子基线。")
    baseline = float(baseline)
    axis_start = ticks[0][0]
    tolerance = max(1e-9, value_span * 1e-6)
    if abs(baseline - axis_start) > tolerance:
        return _review("柱基线与纵轴可见底端刻度不一致，轴起点/柱基线关系待复核。")

    if not isinstance(bars, Sequence) or isinstance(bars, (str, bytes)) or len(bars) < 2:
        return _review("可比较的柱值少于 2 个，无法计算成对差距。")
    unit = axis.get("unit")
    values: list[tuple[str, float]] = []
    for index, bar in enumerate(bars):
        if not isinstance(bar, Mapping) or not _number(bar.get("value")):
            return _review(f"第 {index + 1} 根柱的数值缺失或无效。")
        if "unit" in bar and bar["unit"] != unit:
            return _review(f"第 {index + 1} 根柱的单位与纵轴单位不一致。")
        values.append((str(bar.get("label") or f"bar_{index + 1}"), float(bar["value"])))

    is_truncated = abs(axis_start) > tolerance
    status = CONFIRMED_TRUNCATED if is_truncated else NOT_TRUNCATED
    evidence: list[str] = [
        f"纵轴刻度经方向与线性检查；可见底端刻度={axis_start:g}，柱基线={baseline:g}（单位：{unit or '无量纲'}）。"
    ]
    pairs: list[dict[str, Any]] = []
    for i, (label_a, value_a) in enumerate(values):
        for label_b, value_b in values[i + 1 :]:
            height_a, height_b = abs(value_a - baseline), abs(value_b - baseline)
            real_denominator = min(abs(value_a), abs(value_b))
            visible_denominator = min(height_a, height_b)
            pair: dict[str, Any] = {
                "bars": [label_a, label_b],
                "values": [value_a, value_b],
                "visible_heights": [height_a, height_b],
                "data_gap_percent": None,
                "visible_gap_percent": None,
                "amplification_factor": None,
                "computable": False,
                "reason": None,
            }
            if value_a * value_b <= 0 or real_denominator <= tolerance:
                pair["reason"] = "两数跨零或含零，真实相对差距分母无效。"
            elif visible_denominator <= tolerance:
                pair["reason"] = "至少一根柱的可见高度为零或过小，无法计算有限的视觉差距倍数。"
            else:
                data_gap = abs(value_a - value_b) / real_denominator * 100
                visible_gap = abs(height_a - height_b) / visible_denominator * 100
                pair.update({
                    "data_gap_percent": data_gap,
                    "visible_gap_percent": visible_gap,
                    "amplification_factor": visible_gap / data_gap if data_gap > 0 else None,
                    "computable": data_gap > 0,
                    "reason": None if data_gap > 0 else "两柱数值相同，百分比差距比无定义。",
                })
            pairs.append(pair)
            if pair["computable"] and pair["amplification_factor"] > 1 + 1e-9:
                evidence.append(
                    f"{label_a} 与 {label_b}：实际相对差距 {pair['data_gap_percent']:.4g}%，"
                    f"相对零基线的柱高差距 {pair['visible_gap_percent']:.4g}%，"
                    f"差距比例约放大 {pair['amplification_factor']:.4g} 倍。"
                )

    return {
        "status": status,
        "axis_truncated": is_truncated,
        "axis_start": axis_start,
        "baseline_value": baseline,
        "unit": unit,
        "visual_amplification": pairs,
        "evidence": evidence,
        "review_reasons": [],
        "limitations": _LIMITATIONS,
    }


__all__ = ["audit_axis_truncation", "CONFIRMED_TRUNCATED", "NOT_TRUNCATED", "REVIEW"]
