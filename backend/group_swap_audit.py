"""Evidence-only numeric audit for a possible two-series label swap.

The API deliberately compares chart readings with standard Excel points. It
never assumes that a treatment/experimental group should be larger. Ambiguous
mappings, incomplete readings, incompatible units, or near-indistinguishable
series lead to ``review`` rather than a swap allegation.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

STATUS_SUSPECT = "suspect"
STATUS_REVIEW = "review"
STATUS_NO_ISSUE = "no_issue"

# Statuses that assert a point is usable for numeric comparison. Unknown values
# intentionally fail closed: callers must not accidentally score pending data.
_USABLE_STATUSES = {"ok", "success", "read", "complete", "confirmed", "可用", "已确认"}


def _point_key(point: Mapping[str, Any]) -> tuple[str, str]:
    return str(point["category"]), str(point["series"])


def _valid_points(points: Any, label: str) -> tuple[list[dict[str, Any]], list[str]]:
    errors: list[str] = []
    if not isinstance(points, Sequence) or isinstance(points, (str, bytes)):
        return [], [f"{label}必须是数据点列表"]
    output: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(points):
        if not isinstance(raw, Mapping):
            errors.append(f"{label}[{index}]不是对象")
            continue
        missing = [field for field in ("category", "series", "value", "unit", "status")
                   if field not in raw]
        if missing:
            errors.append(f"{label}[{index}]缺少字段：{','.join(missing)}")
            continue
        category, series = str(raw["category"]).strip(), str(raw["series"]).strip()
        unit, status = str(raw["unit"]).strip(), str(raw["status"]).strip().casefold()
        if not category or not series or not unit:
            errors.append(f"{label}[{index}]类别、系列和单位不能为空")
            continue
        try:
            value = float(raw["value"])
        except (TypeError, ValueError):
            errors.append(f"{label}[{index}]数值缺失或无效")
            continue
        if not math.isfinite(value):
            errors.append(f"{label}[{index}]数值不是有限值")
            continue
        if status not in _USABLE_STATUSES:
            errors.append(f"{label}[{index}]状态“{raw['status']}”待复核或不可评分")
            continue
        key = (category, series)
        if key in seen:
            errors.append(f"{label}存在重复类别/系列点：{category}/{series}")
            continue
        seen.add(key)
        output.append({"category": category, "series": series, "value": value,
                       "unit": unit, "status": str(raw["status"])})
    return output, errors


def _score_mapping(
    chart_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    excel_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    expected_keys: Sequence[tuple[str, str]],
    chart_to_excel_series: Mapping[str, str],
    category_mapping: Mapping[str, str],
    relative_tolerance: float,
    near_zero_tolerance: float,
) -> dict[str, Any]:
    points: list[dict[str, Any]] = []
    hits = 0
    error_sum = 0.0
    error_count = 0
    categories_with_hit: set[str] = set()
    for excel_category, excel_series in expected_keys:
        chart_categories = [c for c, mapped in category_mapping.items() if mapped == excel_category]
        chart_series_names = [s for s, mapped in chart_to_excel_series.items() if mapped == excel_series]
        chart_key = (chart_categories[0], chart_series_names[0])
        chart_point = chart_by_key.get(chart_key)
        excel_point = excel_by_key[(excel_category, excel_series)]
        base = {"category": excel_category, "excel_series": excel_series,
                "chart_category": chart_key[0], "chart_series": chart_key[1],
                "expected": excel_point["value"], "unit": excel_point["unit"]}
        if chart_point is None:
            points.append({**base, "actual": None, "absolute_error": None,
                           "relative_error": None, "within_tolerance": False,
                           "finding": "图读点缺失"})
            continue
        if chart_point["unit"] != excel_point["unit"]:
            points.append({**base, "actual": chart_point["value"], "chart_unit": chart_point["unit"],
                           "absolute_error": None, "relative_error": None,
                           "within_tolerance": False, "finding": "单位不一致"})
            continue
        actual, expected = chart_point["value"], excel_point["value"]
        abs_error = abs(actual - expected)
        near_zero = abs(actual) <= near_zero_tolerance or abs(expected) <= near_zero_tolerance
        rel_error = None if expected == 0 else abs_error / abs(expected)
        within = (abs_error <= near_zero_tolerance if near_zero
                  else rel_error is not None and rel_error <= relative_tolerance)
        if within:
            hits += 1
            categories_with_hit.add(excel_category)
        error_sum += abs_error
        error_count += 1
        points.append({**base, "actual": actual, "absolute_error": abs_error,
                       "relative_error": rel_error, "near_zero_rule": near_zero,
                       "within_tolerance": within,
                       "finding": "命中" if within else "超出容差"})
    return {"hits": hits, "denominator": len(expected_keys),
            "mean_absolute_error": error_sum / error_count if error_count else None,
            "support_categories": sorted(categories_with_hit),
            "points": points}


def audit_group_swap(
    chart_points: Sequence[Mapping[str, Any]],
    excel_points: Sequence[Mapping[str, Any]],
    series_mapping: Mapping[str, str],
    *,
    swapped_series: Sequence[str],
    category_mapping: Mapping[str, str] | None = None,
    relative_tolerance: float = 0.05,
    near_zero_tolerance: float = 0.01,
) -> dict[str, Any]:
    """Compare original and reciprocal-swapped series mappings numerically.

    Each point has ``category``, ``series``, ``value``, ``unit`` and ``status``.
    ``series_mapping`` maps chart-series names to Excel-series names;
    ``swapped_series`` names exactly the two chart series whose targets are
    exchanged for the alternative score. ``category_mapping`` optionally maps
    chart categories to Excel categories (identity mapping by default).

    Scores use an inclusive relative error limit of 5% by default. If either
    compared value is within ``near_zero_tolerance`` (default 0.01 in the
    declared unit), the same threshold is used as an absolute-error tolerance.
    Units must match exactly; conversion is deliberately outside this module.

    The old text-only call shape is intentionally not supported: accepting it
    could still return a semantic ``suspect`` without the numeric evidence now
    required by the project goal.
    """
    empty_score = {"hits": 0, "denominator": 0, "mean_absolute_error": None,
                   "support_categories": [], "points": []}
    result: dict[str, Any] = {"status": STATUS_REVIEW,
                              "original": dict(empty_score), "swapped": dict(empty_score),
                              "evidence": [], "reason": "证据不足，需人工复核。"}
    if not math.isfinite(relative_tolerance) or relative_tolerance < 0:
        result["reason"] = "相对容差无效，需人工复核。"
        return result
    if not math.isfinite(near_zero_tolerance) or near_zero_tolerance < 0:
        result["reason"] = "近零绝对容差无效，需人工复核。"
        return result
    chart, chart_errors = _valid_points(chart_points, "图读点")
    excel, excel_errors = _valid_points(excel_points, "Excel标准点")
    errors = chart_errors + excel_errors
    if not isinstance(series_mapping, Mapping) or len(series_mapping) < 2:
        errors.append("系列映射不足，至少需要两个系列")
    if not isinstance(swapped_series, Sequence) or isinstance(swapped_series, (str, bytes)) or len(swapped_series) != 2:
        errors.append("必须指定恰好两个待交换的图表系列")
    if errors:
        result["reason"] = "；".join(errors) + "。需人工复核。"
        return result

    mapping = {str(k): str(v) for k, v in series_mapping.items()}
    swap_names = [str(s) for s in swapped_series]
    if len(set(swap_names)) != 2 or any(s not in mapping for s in swap_names):
        result["reason"] = "待交换系列必须是映射中的两个不同图表系列。需人工复核。"
        return result
    targets = list(mapping.values())
    if len(set(targets)) != len(targets):
        result["reason"] = "系列映射不是一一对应，存在多个图表系列指向同一Excel系列。需人工复核。"
        return result
    cats_in_chart = sorted({p["category"] for p in chart})
    category_map = ({c: c for c in cats_in_chart} if category_mapping is None
                    else {str(k): str(v) for k, v in category_mapping.items()})
    if len(category_map) != len(set(category_map.values())):
        result["reason"] = "类别映射不是唯一的一一对应。需人工复核。"
        return result
    chart_series_seen = {p["series"] for p in chart}
    if chart_series_seen != set(mapping):
        result["reason"] = "图读系列与显式系列映射不完全一致。需人工复核。"
        return result
    if not set(cats_in_chart).issubset(category_map):
        result["reason"] = "部分图读类别没有唯一的Excel类别映射。需人工复核。"
        return result

    chart_by_key = {_point_key(p): p for p in chart}
    excel_by_key = {_point_key(p): p for p in excel}
    mapped_excel_series = set(mapping.values())
    expected_keys = sorted(k for k in excel_by_key if k[1] in mapped_excel_series)
    mapped_categories = {category_map.get(c) for c in cats_in_chart}
    if not expected_keys or any(category not in mapped_categories for category, _ in expected_keys):
        result["reason"] = "图读点与Excel标准点的类别覆盖不完整或为空。需人工复核。"
        return result
    if len({cat for cat, _ in expected_keys}) < 3:
        result["reason"] = "可比较类别少于3个，无法支持跨多个类别的组别互换判断；需人工复核。"
        return result
    for cat, series in expected_keys:
        if series not in mapped_excel_series:
            continue
        # Prevent silently ignoring unpaired standards or readings.
        if (cat, series) not in excel_by_key:
            result["reason"] = "Excel类别/系列点不完整，需人工复核。"
            return result
    if set(chart_by_key) != {(c, s) for c in cats_in_chart for s in mapping}:
        result["reason"] = "图读点存在缺点或额外点；不能静默改变评分分母，需人工复核。"
        return result
    if set(expected_keys) != {(c, s) for c in mapped_categories for s in mapped_excel_series}:
        result["reason"] = "Excel标准点存在缺点或额外映射点；需人工复核。"
        return result

    original = _score_mapping(chart_by_key, excel_by_key, expected_keys, mapping,
                              category_map, relative_tolerance, near_zero_tolerance)
    swapped_mapping = dict(mapping)
    a, b = swap_names
    swapped_mapping[a], swapped_mapping[b] = swapped_mapping[b], swapped_mapping[a]
    swapped = _score_mapping(chart_by_key, excel_by_key, expected_keys, swapped_mapping,
                             category_map, relative_tolerance, near_zero_tolerance)
    result["original"], result["swapped"] = original, swapped
    result["evidence"] = [{"category": point["category"],
                           "original": original["points"][i],
                           "swapped": swapped["points"][i]}
                          for i, point in enumerate(original["points"])]

    if any(point.get("finding") == "单位不一致"
           for score in (original, swapped) for point in score["points"]):
        result["reason"] = "图读点与Excel标准点的单位不一致，不能安全换算；需人工复核。"
        return result
    original_hits, swapped_hits, denominator = original["hits"], swapped["hits"], original["denominator"]
    corrected_categories = {p["category"] for i, p in enumerate(swapped["points"])
                            if p["within_tolerance"] and not original["points"][i]["within_tolerance"]}
    # Require broad, material improvement rather than a single bad bar: at
    # least 3 categories support the swap, >=2 more hits, >=25 percentage-point
    # gain, at least 80% swapped hits, and no more than half original hits.
    material_gain = (len(corrected_categories) >= 3
                     and swapped_hits >= max(3, math.ceil(0.8 * denominator))
                     and original_hits <= math.floor(0.5 * denominator)
                     and swapped_hits - original_hits >= max(2, math.ceil(0.25 * denominator)))
    if material_gain:
        result["status"] = STATUS_SUSPECT
        result["reason"] = (f"疑似两组系列映射颠倒：原映射 {original_hits}/{denominator} 个点命中，"
                            f"交换后 {swapped_hits}/{denominator} 个点命中；交换后在"
                            f"{len(corrected_categories)}个类别出现原来未命中的支持证据。请人工核对图例与Excel对应关系。")
    elif swapped_hits > original_hits and (swapped_hits - original_hits >= 2):
        result["reason"] = "交换映射有一定改善，但未达到跨类别、显著且广泛吻合的判定门槛；需人工复核。"
    elif original_hits == swapped_hits:
        result["reason"] = "原映射与交换映射命中数无差异，或数据不足以区分两组；需人工复核。"
    else:
        result["status"] = STATUS_NO_ISSUE
        result["reason"] = "数值证据未显示交换映射比原映射更吻合；未发现数据支持的整组互换迹象。"
    return result
