"""Aggregation-based pie source extraction and deterministic comparison.

A pie chart's slices are usually a grouped aggregation of the source table rather
than one row per slice. Two aggregation modes are supported:

- ``count`` (default): group a workbook by a chosen column, optionally keep only
  rows carrying an evidence flag, place each group into numeric buckets, and
  return standard aggregation rows. This fits detail tables where a multi-value
  column is split and groups are bucketed by how many rows they appear in.
- ``weighted``: group directly by a category column and sum a chosen numeric
  column per category, then derive each slice from the weighted share. This fits
  already-summarized wide tables (one row per category plus a count column) and
  supports filtering by an arbitrary text value rather than a hard-coded ``Y``.

The image-side reading is then compared with those rows by category. The model
receives masked workbook previews and never reads source values.
"""
from __future__ import annotations

import io
import json
import math
import re
import zipfile
from collections import Counter

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

from . import config
from .scatter_coverage import _model_json, workbook_preview

MAX_SHEETS = 128
MAX_COLS = 128
MAX_BUCKETS = 100
MAX_SEPARATOR_LEN = 5
MAX_LABEL_LEN = 100
MAX_FILTER_VALUE_LEN = 50
DEFAULT_BUCKET_CAP = 6
PIE_NEAR_ZERO = 1.0
PIE_NEAR_ZERO_ABS_FLOOR = 0.5
MODE_COUNT = "count"
MODE_WEIGHTED = "weighted"
AGG_MODES = (MODE_COUNT, MODE_WEIGHTED)


class PieAggregationError(ValueError):
    """Raised when an aggregation rule or source workbook cannot be processed."""


def _is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _column_index(letter, *, field):
    if not isinstance(letter, str) or not re.fullmatch(r"[A-Z]{1,3}", letter.strip().upper()):
        raise PieAggregationError(f"{field} 必须是列字母")
    index = column_index_from_string(letter.strip().upper())
    if index > MAX_COLS:
        raise PieAggregationError(f"{field} 超出列数安全上限")
    return index


def _open_workbook(blob):
    if not blob or len(blob) > config.MAX_SOURCE_BYTES:
        raise PieAggregationError("源表为空或超过 100 MiB 限制")
    if not zipfile.is_zipfile(io.BytesIO(blob)):
        raise PieAggregationError("仅支持有效的 XLSX 工作簿")
    try:
        return load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    except Exception:
        raise PieAggregationError("工作簿无法读取") from None


def validate_rule(rule):
    """Validate and normalize an aggregation rule supplied by AI or the user."""
    if not isinstance(rule, dict):
        raise PieAggregationError("聚合规则必须是对象")
    required = ("sheet", "header_row", "group_column", "separator", "buckets")
    missing = [key for key in required if key not in rule]
    if missing:
        raise PieAggregationError("聚合规则缺少字段：" + ", ".join(missing))

    mode = str(rule.get("mode", MODE_COUNT)).strip().lower()
    if mode not in AGG_MODES:
        raise PieAggregationError("mode 只能是 count 或 weighted")

    sheet = rule.get("sheet")
    if not isinstance(sheet, str) or not sheet.strip():
        raise PieAggregationError("sheet 必须是非空工作表名")
    header_row = rule.get("header_row")
    if isinstance(header_row, bool) or not isinstance(header_row, int) or not 1 <= header_row:
        raise PieAggregationError("header_row 必须是正整数")

    group_index = _column_index(rule.get("group_column"), field="group_column")

    value_index = None
    if mode == MODE_WEIGHTED:
        if "value_column" not in rule:
            raise PieAggregationError("weighted 模式必须提供 value_column")
        value_index = _column_index(rule.get("value_column"), field="value_column")
        if value_index == group_index:
            raise PieAggregationError("数值列不能与分组列相同")

    filter_value = str(rule.get("filter_value", "Y"))
    if not filter_value.strip() or len(filter_value) > MAX_FILTER_VALUE_LEN:
        raise PieAggregationError("filter_value 必须是长度受限的非空字符串")
    filter_value = filter_value.strip()

    filter_column = rule.get("filter_column")
    filter_required = bool(rule.get("filter_required", False))
    filter_index = None
    if filter_required:
        filter_index = _column_index(filter_column, field="filter_column")
        if filter_index == group_index:
            raise PieAggregationError("过滤列不能与分组列相同")
        if value_index is not None and filter_index == value_index:
            raise PieAggregationError("过滤列不能与数值列相同")

    separator = rule.get("separator")
    if not isinstance(separator, str) or not separator.strip() or len(separator) > MAX_SEPARATOR_LEN:
        raise PieAggregationError("分隔符必须是长度受限的非空字符串")
    separator = separator.strip()

    raw_buckets = rule.get("buckets")
    if not isinstance(raw_buckets, list) or not raw_buckets or len(raw_buckets) > MAX_BUCKETS:
        raise PieAggregationError("buckets 必须是 1 至 100 项的数组")
    buckets = []
    seen_labels = set()
    seen_ranges = []
    for item in raw_buckets:
        if not isinstance(item, dict) or "label" not in item:
            raise PieAggregationError("每个 bucket 必须包含 label")
        label = item.get("label")
        if not isinstance(label, str) or not label.strip() or len(label) > MAX_LABEL_LEN:
            raise PieAggregationError("bucket 标签必须是非空字符串")
        label = label.strip()
        if label.casefold() in seen_labels:
            raise PieAggregationError("bucket 标签不能重复")
        seen_labels.add(label.casefold())

        if mode == MODE_COUNT:
            if set(item) != {"label", "min", "max"}:
                raise PieAggregationError("count 模式每个 bucket 只能含 label/min/max")
            lo = item.get("min")
            hi = item.get("max")
            if isinstance(lo, bool) or not isinstance(lo, int) or lo < 1:
                raise PieAggregationError("bucket.min 必须是正整数")
            if hi is not None and (isinstance(hi, bool) or not isinstance(hi, int) or hi < lo):
                raise PieAggregationError("bucket.max 必须是不小于 min 的整数或 null")
            for prev_lo, prev_hi in seen_ranges:
                if not (hi is not None and hi < prev_lo) and not (prev_hi is not None and prev_hi < lo):
                    raise PieAggregationError("buckets 区间不能重叠")
            seen_ranges.append((lo, hi))
            buckets.append({"label": label, "min": lo, "max": hi})
        else:
            # weighted 模式：label 即类别白名单，min/max 若提供则忽略。
            buckets.append({"label": label})

    normalized = {
        "mode": mode,
        "sheet": sheet.strip(), "header_row": header_row,
        "group_column": rule.get("group_column").strip().upper(), "group_index": group_index,
        "value_column": (rule.get("value_column").strip().upper() if value_index else None),
        "value_index": value_index,
        "filter_column": filter_column.strip().upper() if (filter_required and filter_column) else None,
        "filter_index": filter_index, "filter_required": filter_required,
        "filter_value": filter_value,
        "separator": separator, "buckets": buckets,
        "value_name": str(rule.get("value_name", "占比")).strip() or "占比",
        "value_unit": str(rule.get("value_unit", "%")).strip(),
    }
    return normalized


def _row_kept(values, rule):
    """Whether a row passes the (optional) filter condition."""
    if not rule["filter_required"]:
        return True
    observed = values[rule["filter_index"] - 1]
    if observed is None:
        return False
    return str(observed).strip() == rule["filter_value"]


def _aggregate_count(sheet, rule, needed):
    """Detail-row mode: split the group column and bucket groups by row count."""
    group_count = Counter()
    for values in sheet.iter_rows(min_row=rule["header_row"] + 1,
                                 max_row=sheet.max_row, max_col=needed, values_only=True):
        if not _row_kept(values, rule):
            continue
        raw = values[rule["group_index"] - 1]
        if raw is None:
            continue
        for part in str(raw).split(rule["separator"]):
            part = part.strip()
            if part:
                group_count[part] += 1

    total = len(group_count)
    if not total:
        raise PieAggregationError("没有可用的分组，无法计算占比")
    bucket_count = Counter()
    for size in group_count.values():
        for bucket in rule["buckets"]:
            if size >= bucket["min"] and (bucket["max"] is None or size <= bucket["max"]):
                bucket_count[bucket["label"]] += 1
                break

    rows = []
    for bucket in rule["buckets"]:
        count = bucket_count.get(bucket["label"], 0)
        rows.append({
            "category": bucket["label"],
            "value": round(count * 100 / total, 2),
            "count": count, "sheet": sheet.title, "total_groups": total,
            "status": "ready" if count else "review",
        })
    return rows


def _aggregate_weighted(sheet, rule, needed):
    """Summarized-table mode: sum a numeric column per category label."""
    weighted = Counter()
    for values in sheet.iter_rows(min_row=rule["header_row"] + 1,
                                 max_row=sheet.max_row, max_col=needed, values_only=True):
        if not _row_kept(values, rule):
            continue
        raw = values[rule["group_index"] - 1]
        if raw is None:
            continue
        category = str(raw).strip()
        if not category:
            continue
        amount = values[rule["value_index"] - 1]
        if not _is_number(amount):
            continue
        weighted[category] += float(amount)

    # 饼图只展示白名单内的类别，扇区合计为 100%，故分母只取所选类别之和。
    selected = [weighted.get(bucket["label"], 0.0) for bucket in rule["buckets"]]
    grand_total = sum(selected)
    if grand_total <= 0:
        raise PieAggregationError("没有可用的数值列汇总，无法计算占比")

    rows = []
    for bucket in rule["buckets"]:
        label = bucket["label"]
        amount = weighted.get(label, 0.0)
        rows.append({
            "category": label,
            "value": round(amount * 100 / grand_total, 2),
            "count": round(amount, 4), "sheet": sheet.title,
            "total_groups": len(rule["buckets"]),
            "status": "ready" if amount > 0 else "review",
        })
    return rows


def aggregate_pie_source(blob, rule):
    """Group the workbook and return one standard row per bucket."""
    rule = validate_rule(rule)
    workbook = _open_workbook(blob)
    if len(workbook.worksheets) > MAX_SHEETS:
        workbook.close()
        raise PieAggregationError("工作表数量超过安全上限")
    try:
        if rule["sheet"] not in workbook.sheetnames:
            raise PieAggregationError("所选工作表不存在")
        sheet = workbook[rule["sheet"]]
        if (sheet.max_column or 0) > MAX_COLS:
            raise PieAggregationError("工作表超出列数安全上限")
        needed = max(rule["group_index"], rule["value_index"] or 0,
                     rule["filter_index"] or 0)
        if needed > (sheet.max_column or needed):
            raise PieAggregationError("分组列或过滤列超出工作表范围")

        if rule["mode"] == MODE_WEIGHTED:
            return _aggregate_weighted(sheet, rule, needed)
        return _aggregate_count(sheet, rule, needed)
    finally:
        workbook.close()


def parse_bucket_label(label):
    """Derive a (min, max) range from a slice label such as '1 gene' or '≥6 genes'."""
    if not isinstance(label, str):
        return None
    match = re.search(r"(\d+)", label)
    if not match:
        return None
    number = int(match.group(1))
    open_ended = bool(re.search(r"[≥>]", label))
    return (number, None) if open_ended else (number, number)


def buckets_from_chart(chart):
    """Build buckets from the image-side slice labels; fall back to defaults."""
    points = chart.get("points") if isinstance(chart, dict) else None
    buckets = []
    if isinstance(points, list):
        for point in points:
            if not isinstance(point, dict):
                continue
            label = str(point.get("category", "")).strip()
            parsed = parse_bucket_label(label)
            if label and parsed:
                buckets.append({"label": label, "min": parsed[0], "max": parsed[1]})
    if buckets:
        return buckets
    return [{"label": str(i), "min": i, "max": i} for i in range(1, DEFAULT_BUCKET_CAP)] + [
        {"label": f"≥{DEFAULT_BUCKET_CAP}", "min": DEFAULT_BUCKET_CAP, "max": None}]


def propose_aggregation_rule(blob, chart):
    """Recommend sheet/group/filter coordinates using masked workbook previews."""
    if not isinstance(chart, dict) or not isinstance(chart.get("points"), list):
        raise PieAggregationError("图读结果无效")
    sheets = workbook_preview(blob)
    context = {
        "chart_type": chart.get("chart_type", "pie"),
        "slice_labels": [str(p.get("category", ""))[:MAX_LABEL_LEN]
                         for p in chart["points"][:100] if isinstance(p, dict)],
        "sheets": sheets,
    }
    prompt = (
        "这是一张饼图，扇区通常是对源表按某列分组、再按每组数量分桶的聚合结果。"
        "请根据遮蔽数值的工作表预览，推荐用于分组的列，以及用于过滤的证据列（若需要）。"
        "工作簿数值已遮蔽，不得猜测或输出任何数据值。只返回 JSON："
        '{"sheet":"工作表名","header_row":整数,"group_column":"分组列字母",'
        '"filter_column":"证据列字母或null","filter_required":true或false,'
        '"separator":"分组列多值分隔符","reason":"依据","uncertain":true或false}。'
        "无法判断时返回 {\"error\":\"原因\"}。\n" + json.dumps(context, ensure_ascii=False))
    proposal = _model_json(prompt)
    if proposal.get("error"):
        raise PieAggregationError("无法确定聚合位置：" + str(proposal["error"])[:200])

    try:
        sheet = proposal["sheet"]
        target_sheet = next((item for item in sheets if item["sheet"] == sheet), None)
        header_row = proposal["header_row"]
        if target_sheet is None or isinstance(header_row, bool) or not isinstance(header_row, int):
            raise ValueError()
        if not 1 <= header_row < (target_sheet["max_row"] or header_row + 1):
            raise ValueError()
        group_column = str(proposal["group_column"]).strip().upper()
        if not re.fullmatch(r"[A-Z]{1,3}", group_column):
            raise ValueError()
        if column_index_from_string(group_column) > (target_sheet["max_column"] or MAX_COLS):
            raise ValueError()
        filter_required = bool(proposal.get("filter_required", False))
        raw_filter = proposal.get("filter_column")
        if filter_required:
            if not isinstance(raw_filter, str) or not re.fullmatch(r"[A-Z]{1,3}", raw_filter.strip().upper()):
                raise ValueError()
            filter_column = raw_filter.strip().upper()
        else:
            filter_column = None
        separator = str(proposal.get("separator", ",")).strip()
        if not separator or len(separator) > MAX_SEPARATOR_LEN:
            separator = ","
        if not isinstance(proposal.get("uncertain"), bool):
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PieAggregationError("AI 返回的聚合位置无效，请手动确认") from None

    rule = {
        "sheet": sheet, "header_row": header_row, "group_column": group_column,
        "filter_column": filter_column, "filter_required": filter_required,
        "separator": separator,
        "value_name": chart.get("value_name", "占比"),
        "value_unit": chart.get("value_unit", "%"),
        "buckets": buckets_from_chart(chart),
    }
    validated = validate_rule(rule)
    validated.pop("group_index"); validated.pop("filter_index")
    validated["reason"] = str(proposal.get("reason", ""))[:300]
    validated["uncertain"] = bool(proposal["uncertain"])
    return validated


def compare_pie(chart, source_rows, tolerance):
    """Compare image-side slices with standard aggregation rows by category."""
    if not isinstance(chart, dict) or not isinstance(chart.get("points"), list):
        raise PieAggregationError("图读结果无效")
    if _is_number(tolerance):
        tolerance = float(tolerance)
    else:
        raise PieAggregationError("允许误差必须是非负有限数")
    if tolerance < 0:
        raise PieAggregationError("允许误差不能为负")
    if not source_rows:
        raise PieAggregationError("标准聚合结果为空，无法比较")

    source_by_key = {}
    for row in source_rows:
        key = str(row.get("category", "")).strip().casefold()
        if not key or key in source_by_key:
            raise PieAggregationError("标准结果类别为空或重复")
        source_by_key[key] = row

    chart_counts = Counter()
    for point in chart["points"]:
        if isinstance(point, dict):
            chart_counts[str(point.get("category", "")).strip().casefold()] += 1

    results = []
    seen = set()
    for point in chart["points"]:
        label = str(point.get("category", "")).strip()
        key = label.casefold()
        source = source_by_key.get(key)
        image_value = point.get("value")
        source_value = source.get("value") if source else None
        absolute_error = None
        relative_error = None
        if source and _is_number(image_value) and _is_number(source_value) and chart_counts[key] == 1:
            absolute_error = round(float(image_value) - float(source_value), 6)
            abs_error = abs(absolute_error)
            if abs(float(source_value)) < PIE_NEAR_ZERO:
                # 近零占比：相对误差会被小分母放大，改用绝对百分点下限判断
                within = abs_error <= PIE_NEAR_ZERO_ABS_FLOOR
            else:
                relative_error = round(abs_error / abs(float(source_value)), 6)
                within = relative_error <= tolerance
            status = "符合" if within else "差异"
        elif not source:
            status = "多读"
        else:
            status = "待确认"
        if source:
            seen.add(key)
        results.append({
            "category": label, "image_value": image_value if _is_number(image_value) else None,
            "source_value": source_value, "source_count": source.get("count") if source else None,
            "sheet": source.get("sheet") if source else None,
            "absolute_error": absolute_error, "relative_error": relative_error,
            "status": status,
        })
    for key, source in source_by_key.items():
        if key not in seen:
            results.append({
                "category": source.get("category", ""), "image_value": None,
                "source_value": source.get("value"), "source_count": source.get("count"),
                "sheet": source.get("sheet"), "difference": None, "status": "漏读",
            })

    correct = sum(item["status"] == "符合" for item in results)
    total = len(source_by_key)
    return {
        "rows": results, "tolerance": tolerance,
        "correct": correct, "total": total,
        "missing": sum(item["status"] == "漏读" for item in results),
        "extra": sum(item["status"] == "多读" for item in results),
        "accuracy": correct / total,
        "note": "容差为相对误差（|图读−源表|源表），源表占比近零时改用绝对百分点下限；分母为标准聚合桶数。",
    }


def source_rows_csv(rows):
    import csv
    output = io.StringIO(newline="")
    fields = ["category", "value", "count", "sheet", "total_groups", "status"]
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def comparison_csv(comparison):
    import csv
    output = io.StringIO(newline="")
    fields = ["category", "image_value", "source_value", "source_count", "sheet", "absolute_error", "relative_error", "status"]
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(comparison["rows"])
    return output.getvalue()
