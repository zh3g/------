"""Adapt completed chart/source alignments to the two evidence-only audits."""
from itertools import combinations
from collections import defaultdict
import logging
import math

from . import bar_tolerance

from .axis_truncation_audit import audit_axis_truncation
from .group_swap_audit import audit_group_swap


def _usable(row):
    return row.get("comparison_status") in {"matched", "different"}


def _explicit(label):
    return bool(label and str(label).strip().casefold() not in {"未知", "单系列", "unknown"})


def _logical_labels(row):
    if row.get("series_match_basis") == "combined_category_series":
        return {**row, "category": row["chart_category"], "series": row["chart_series_original"]}
    return row


def _score_with_reading_tolerances(scored, aligned):
    """Use the source value of each hypothesis and the pixel floor of its assigned reading."""
    if not scored["evidence"]:
        return
    readings = {(str(r["category"]).strip(), r["chart_series_original"].strip()): r for r in aligned}
    incompatible = False
    for assignment in ("original", "swapped"):
        score = scored[assignment]
        for point in score["points"]:
            if point["absolute_error"] is None:
                incompatible = True
                continue
            row = readings[(point["category"], point["chart_series"])]
            rule = row["tolerance"]
            limit = bar_tolerance.absolute_limit(point["expected"], rule["rule"],
                                                 rule["relative_limit"], rule["pixel_floor"])
            hit = bar_tolerance.within_limit(point["absolute_error"], limit)
            point.update(absolute_limit=limit, within_tolerance=hit, finding="命中" if hit else "超出容差")
            point.pop("near_zero_rule", None)
        score["hits"] = sum(p["within_tolerance"] for p in score["points"])
        score["support_categories"] = sorted({p["category"] for p in score["points"] if p["within_tolerance"]})
    if incompatible:
        scored.update(status="review", reason="对应点的单位或读数不支持比较两种映射。")
        return
    before, after = scored["original"]["hits"], scored["swapped"]["hits"]
    denominator = scored["original"]["denominator"]
    supporting = {e["category"] for e in scored["evidence"]
                  if e["swapped"]["within_tolerance"] and not e["original"]["within_tolerance"]}
    if (len(supporting) >= 3 and after >= max(3, math.ceil(.8 * denominator))
            and before <= denominator // 2 and after - before >= max(2, math.ceil(.25 * denominator))):
        scored.update(status="suspect", reason=f"按逐点容差，原映射命中 {before}/{denominator}，交换后命中 {after}/{denominator}，请核对图例。")
    elif after >= before:
        scored.update(status="review", reason="按逐点容差，交换后的证据不足以区分或判定组别互换。")
    else:
        scored.update(status="no_issue", reason="按逐点容差，原系列映射更符合源数据。")


def _group_swap(chart_rows, comparison):
    names = sorted({r["series"].strip() for r in chart_rows if _explicit(r.get("series"))})
    if len(names) < 2 or not comparison:
        return {"status": "review", "pairs": [], "reason": "需要两个明确的系列及已选定的标准数据。"}
    comparison = [_logical_labels(r) for r in comparison]
    pairs = []
    for pair in combinations(names, 2):
        # Use only unique, existing step-8 alignments. Preserve chart series
        # spelling separately from source series names and compare both assignments.
        aligned = [r for r in comparison if (r.get("chart_series_original") or "").strip() in pair]
        chart_points, source_points, mapping = [], [], {}
        for row in aligned:
            series = row["chart_series_original"]
            mapping[series.strip()] = row["series"].strip()
            common = {"category": row["category"], "status": "ok" if _usable(row) else "review"}
            chart_points.append({**common, "series": series, "value": row["chart_value"],
                                 "unit": bar_tolerance.unit_key(row.get("chart_unit"))})
            source_points.append({**common, "series": row["series"], "value": row["value"],
                                  "unit": bar_tolerance.unit_key(row.get("unit") or row.get("unit_normalization_evidence", {}).get("normalized_unit"))})
        scored = audit_group_swap(chart_points, source_points, mapping, swapped_series=pair)
        _score_with_reading_tolerances(scored, aligned)
        source_names = set(mapping.values()) | set(pair)
        if (len(aligned) != sum((r.get("series") or "").strip() in pair for r in chart_rows)
                or len(aligned) != sum((r.get("series") or "").strip() in source_names for r in comparison
                                       if r.get("comparison_status") != "unmatched_chart")):
            scored.update(status="review", reason="此系列对存在未能唯一对齐的点，须先核对来源。")
        cells = {(str(r["category"]).strip(), r["series"].strip()): r for r in aligned}
        support = set()
        for item in scored["evidence"]:
            original, swapped = item["original"], item["swapped"]
            ref = cells[(original["category"], original["excel_series"])]
            item.update(source_sheet=ref.get("source_sheet"), source_file=ref.get("source_file"),
                        source_cell=ref.get("source_cell"))
            if swapped["within_tolerance"] and not original["within_tolerance"]:
                support.add(item["category"])
        pairs.append({**scored, "series": list(pair), "support_categories": sorted(support)})
    priority = {"suspect": 0, "review": 1, "no_issue": 2}
    summary = min(pairs, key=lambda p: priority[p["status"]])
    return {"status": summary["status"], "reason": summary["reason"], "pairs": pairs}


def _axis_review(reason, status="review"):
    return {"status": status, "axis_truncated": None, "axis_start": None, "baseline_value": None,
            "visual_amplification": [], "review_reasons": [reason], "limitations": [], "evidence": []}


def _axis_diagnostic(chart, rows, comparison):
    observation = chart.get("observation") or {}
    axes = [r["axis"] for r in rows if r.get("axis")]
    if (set(chart["chart_types"]) != {"bar"} or observation.get("chart_type") == "stacked_bar"
            or any(a.get("bar_layout") == "stacked" for a in axes)):
        return _axis_review("此诊断适用于共用线性纵轴的普通柱或分组柱。", "not_applicable")
    if any(a.get("bar_layout") not in {None, "ordinary", "grouped"} for a in axes):
        return _axis_review("柱形结构不明，需确认这些柱是否共用底边。")
    excluded = [r for r in comparison if not _usable(r)]
    comparison = [_logical_labels(r) for r in comparison if _usable(r)]
    if not comparison:
        return _axis_review("需取得可逐点对齐的源表数值、图读数值及相符单位。")
    if not axes or any(a.get("value_axis") != "y" or a.get("scale") != "linear" for a in axes):
        return _axis_review("需要明确的线性纵轴。")
    baselines = {a["baseline_value"] for a in axes if a.get("baseline_value") is not None}
    observed_base = (observation.get("y_axis") or {}).get("baseline_value")
    if isinstance(observed_base, (float, int)) and not isinstance(observed_base, bool):
        baselines.add(observed_base)
    if len(baselines) != 1:
        return _axis_review("图中未读到唯一的柱底对应刻度，无法确认基线。")
    baseline = baselines.pop()
    values = [r["value"] for r in comparison]
    reads = [r["chart_value"] for r in comparison]
    if baseline < 0 or any(min(v, h) < 0 or h < baseline for v, h in zip(values, reads)):
        return _axis_review("存在负值或向下延伸的柱，当前高度模型不适用。")
    units = {r["chart_unit"] for r in comparison}
    if len(units) != 1:
        return _axis_review("读出的柱值单位不统一，无法比较柱高。")
    # With multiple series the intended contrast is between bars for one
    # category. Never compare bars that differ in both category and series.
    grouped = len({r["series"] for r in comparison}) > 1
    blocks = defaultdict(list)
    for row in comparison:
        blocks[row["category"] if grouped else row["series"]].append(row)
    blocks = [block for block in blocks.values() if len(block) >= 2]
    if not blocks:
        return _axis_review("缺少同一类别内可对照的系列或同一系列内可对照的类别。")
    ticks = sorted(max(axes, key=lambda a: len(a["ticks"]))["ticks"],
                   key=lambda t: -t["coordinate"])
    axis = {"ticks": [{"value": t["value"], "coord": t["coordinate"]} for t in ticks],
            "direction": "increasing_up", "scale_type": "linear", "baseline_value": baseline,
            "unit": units.pop()}
    def bars(block):
        return [{"value": r["chart_value"], "unit": r["chart_unit"],
                 "label": f"{r['category']} / {r['series']}" if r.get("series") else str(r["category"])}
                for r in block]
    result = audit_axis_truncation(axis, bars(blocks[0]))
    if result["status"] == "review":
        return result
    # The native audit checks the common scale. Check every other observation
    # against that scale before computing visible/chart vs actual/source gaps.
    bottom, top = ticks[0], ticks[-1]
    span = top["value"] - bottom["value"]
    slope = span / (top["coordinate"] - bottom["coordinate"])
    for a in axes:
        for t in a["ticks"]:
            expected = bottom["value"] + slope * (t["coordinate"] - bottom["coordinate"])
            if abs(expected - t["value"]) > 0.03 * span:
                return _axis_review("不同柱的刻度几何不能由同一根线性纵轴解释。")
    result["evidence"] = result["evidence"][:1]
    pairs = []
    for index, block in enumerate(blocks):
        audit = result if index == 0 else audit_axis_truncation(axis, bars(block))
        for p, (first, second) in zip(audit["visual_amplification"], combinations(block, 2)):
            pairs.append(_source_contrast(p, first, second))
    result["visual_amplification"] = pairs
    result["excluded_points"] = [
        {key: row.get(key) for key in ("category", "series", "source_sheet", "source_cell",
                                       "comparison_status", "comparison_reason")} for row in excluded]
    if excluded:
        result["limitations"] = [*result["limitations"],
                                 f"仅比较已对齐的点；{len(excluded)} 个点缺少可靠对应，见逐点比对。"]
    return result


def _source_contrast(p, first, second):
    a, b = first["value"], second["value"]
    h1, h2 = p["visible_heights"]
    gap = _gap_percent(a, b)
    visual = _gap_percent(h1, h2)
    factor = visual / gap if visual is not None and gap else None
    if factor is not None and not math.isfinite(factor):
        factor = None
    reason = None if factor is not None else "源表差距为零或百分比分母为零。"
    if not p["computable"]:
        factor, reason = None, p["reason"]
    if first["comparison_status"] == "different" or second["comparison_status"] == "different":
        factor = None
        reason = "柱读数与源表数值的偏差超出容差，无法把差距比例归因于纵轴设置。"
    p.update(values=[a, b], chart_values=[first["chart_value"], second["chart_value"]], data_gap_percent=gap,
             visible_gap_percent=visual, amplification_factor=factor, computable=factor is not None,
             source_cells=[first.get("source_cell"), second.get("source_cell")],
             source_sheets=[first.get("source_sheet"), second.get("source_sheet")],
             reason=reason)
    return p


def _gap_percent(first, second):
    low = min(first, second)
    if low <= 0:
        return None
    gap = abs(first - second) / low * 100
    return gap if math.isfinite(gap) else None


def _axis_results(chart, rows, comparison):
    axis_groups = defaultdict(list)
    for row in rows:
        axis_groups[(row.get("axis") or {}).get("axis_id")].append(row)
    if len(axis_groups) <= 1:
        axis_result = _axis_diagnostic(chart, rows, comparison)
    else:
        # Only compare visible heights within the same physical axis.
        by_axis = {}
        for key, group in axis_groups.items():
            aligned = [r for r in comparison if (r.get("chart_axis") or {}).get("axis_id") == key]
            subchart = {**chart, "observation": {**(chart.get("observation") or {}), "y_axis": {}}}
            by_axis[str(key)] = _axis_diagnostic(subchart, group, aligned)
        statuses = {a["status"] for a in by_axis.values()}
        axis_result = _axis_review("并排子纵轴分别诊断，每组柱高仅与本轴比较。")
        axis_result.update(axes=by_axis, visual_amplification=[
            {**pair, "axis_id": key} for key, a in by_axis.items() for pair in a["visual_amplification"]])
        if statuses == {"not_truncated"} or "confirmed_truncated" in statuses:
            truncated = "confirmed_truncated" in statuses
            axis_result.update(status="confirmed_truncated" if truncated else "not_truncated",
                               axis_truncated=truncated)
    return axis_result


def diagnose(chart, rows, comparison):
    try:
        swap = _group_swap(rows, comparison)
    except Exception:  # Diagnostics are optional evidence in a completed reading.
        logging.getLogger(__name__).exception("Unable to assemble group-swap evidence")
        swap = {"status": "review", "pairs": [], "reason": "系列对应证据不完整，请核对逐项结果。"}
    try:
        axis = _axis_results(chart, rows, comparison)
    except Exception:  # Diagnostics are optional evidence in a completed reading.
        logging.getLogger(__name__).exception("Unable to assemble axis evidence")
        axis = _axis_review("纵轴证据不完整，请核对逐项结果。")
    return {"group_swap": swap, "axis_truncation": axis}
