"""Fixed, image-agnostic schema for normalized chart-reading rows.

This module validates supplied VLM output. It does not inspect images, infer
labels, or estimate values from pixels; geometric estimates are performed by
``chart_upload`` after this validation.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from numbers import Real
from typing import Any


SCHEMA_VERSION = "chart-reading.v4"
UNKNOWN = "未知"
CHART_TYPES = frozenset({"bar", "line", "pie", "bar_line", "scatter"})
STATUSES = frozenset({"recognized", "review"})
VALUE_SOURCES = frozenset({"printed", "unknown"})
AXIS_SCALES = frozenset({"linear", "log", "other", "unknown"})
FIELDS = (
    "chart_id", "chart_title", "chart_type", "category", "series", "value", "value_source",
    "unit", "value_axis_title", "position", "axis", "status", "confidence", "review_reason",
)
UNKNOWN_VALUE_MARKERS = frozenset({
    "", "未知", "不明", "看不清", "无法辨认", "无法识别", "unknown", "unclear", "n/a",
})


class ChartReadingValidationError(ValueError):
    """Raised when one or more records do not satisfy the fixed schema."""

    def __init__(self, errors: list[str]):
        self.errors = tuple(errors)
        super().__init__("图表读取结果校验失败：" + "；".join(errors))


def _unknown_value(value: Any) -> bool:
    return isinstance(value, str) and value.strip().casefold() in UNKNOWN_VALUE_MARKERS


def _required_text(record: Mapping[str, Any], field: str, errors: list[str], *, allow_unknown=False):
    value = record.get(field)
    if not isinstance(value, str):
        errors.append(f"{field} 必须是字符串")
        return None
    value = value.strip()
    if not value:
        errors.append(f"{field} 不能为空")
        return None
    if not allow_unknown and value.casefold() in UNKNOWN_VALUE_MARKERS:
        errors.append(f"{field} 不能使用未知标记")
        return None
    return UNKNOWN if allow_unknown and value.casefold() in UNKNOWN_VALUE_MARKERS else value


def _number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, Real) and math.isfinite(float(value))


def _validate_position(value: Any, errors: list[str]):
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {"x", "y"}:
        errors.append("position 必须为 null 或只含 x/y 的归一化坐标对象")
        return None
    coords = {}
    for axis in ("x", "y"):
        raw = value.get(axis)
        if not _number(raw) or not 0 <= float(raw) <= 1:
            errors.append(f"position.{axis} 必须为 0 到 1 的有限数字")
        else:
            coords[axis] = float(raw)
    return coords if len(coords) == 2 else None


def _validate_axis(value: Any, errors: list[str]):
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) - {"baseline_value", "bar_layout"} != {"value_axis", "scale", "ticks"}:
        errors.append("axis 必须为 null 或含 value_axis/scale/ticks 的对象")
        return None
    value_axis = value.get("value_axis")
    if not isinstance(value_axis, str) or value_axis not in {"x", "y", "unknown"}:
        errors.append("axis.value_axis 必须是 x、y 或 unknown")
    scale = value.get("scale")
    if not isinstance(scale, str) or scale not in AXIS_SCALES:
        errors.append("axis.scale 必须是 linear、log、other 或 unknown")
    raw_ticks = value.get("ticks")
    ticks = []
    if not isinstance(raw_ticks, list) or len(raw_ticks) > 100:
        errors.append("axis.ticks 必须为最多 100 项的数组")
    else:
        for index, tick in enumerate(raw_ticks):
            if not isinstance(tick, Mapping) or set(tick) != {"value", "coordinate"}:
                errors.append(f"axis.ticks[{index}] 必须只含 value/coordinate")
                continue
            if not _number(tick.get("value")):
                errors.append(f"axis.ticks[{index}].value 必须为有限数字")
                continue
            coordinate = tick.get("coordinate")
            if not _number(coordinate) or not 0 <= float(coordinate) <= 1:
                errors.append(f"axis.ticks[{index}].coordinate 必须为 0 到 1 的有限数字")
                continue
            ticks.append({"value": float(tick["value"]), "coordinate": float(coordinate)})
    if (not isinstance(value_axis, str) or value_axis not in {"x", "y", "unknown"}
            or not isinstance(scale, str) or scale not in AXIS_SCALES):
        return None
    axis = {"value_axis": value_axis, "scale": scale, "ticks": ticks}
    if "baseline_value" in value:
        baseline = value["baseline_value"]
        axis["baseline_value"] = float(baseline) if _number(baseline) else None
    if "bar_layout" in value:
        axis["bar_layout"] = str(value["bar_layout"] or "unknown")
    return axis


def validate_reading(record: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one VLM row and return a canonical dictionary.

    The model may provide directly printed values or geometry for Python to use.
    It cannot provide a geometry-estimated value: estimation is deliberately
    reserved for Python after this validation boundary.
    """
    if not isinstance(record, Mapping):
        raise ChartReadingValidationError(["每条读取结果必须是对象"])

    errors: list[str] = []
    missing = [field for field in FIELDS if field not in record]
    if missing:
        errors.extend(f"缺少必填字段 {field}" for field in missing)
    extra = sorted(map(str, set(record) - set(FIELDS)))
    if extra:
        errors.append("包含schema未定义字段：" + ", ".join(map(str, extra)))
    if errors:
        raise ChartReadingValidationError(errors)

    chart_id = _required_text(record, "chart_id", errors)
    chart_title = _required_text(record, "chart_title", errors, allow_unknown=True)
    chart_type = _required_text(record, "chart_type", errors)
    if chart_type is not None and chart_type not in CHART_TYPES:
        errors.append(f"chart_type 必须是以下之一：{', '.join(sorted(CHART_TYPES))}")
    category = _required_text(record, "category", errors, allow_unknown=True)
    series = _required_text(record, "series", errors, allow_unknown=True)

    raw_value = record["value"]
    marked_unknown = raw_value is None or _unknown_value(raw_value)
    value = None
    if not marked_unknown:
        if not _number(raw_value):
            errors.append("value 必须是有限数字、None 或明确的未知标记")
        else:
            value = float(raw_value)

    value_source = record["value_source"]
    if not isinstance(value_source, str) or value_source not in VALUE_SOURCES:
        errors.append("value_source 必须是 printed 或 unknown；estimated 仅由 Python 生成")
    elif (value_source == "printed") == marked_unknown:
        errors.append("printed 必须有直接标注数值，unknown 必须没有数值")

    unit = record["unit"]
    if not isinstance(unit, str):
        errors.append("unit 必须是字符串（无单位时使用空字符串）")
    else:
        unit = unit.strip()
    value_axis_title = record["value_axis_title"]
    if value_axis_title is None:
        value_axis_title = UNKNOWN
    elif not isinstance(value_axis_title, str):
        errors.append("value_axis_title 必须是图中数值轴标题字符串或 null")
    else:
        value_axis_title = value_axis_title.strip() or UNKNOWN
        if value_axis_title.casefold() in UNKNOWN_VALUE_MARKERS:
            value_axis_title = UNKNOWN
    position = _validate_position(record["position"], errors)
    axis = _validate_axis(record["axis"], errors)

    status = record["status"]
    if not isinstance(status, str) or status not in STATUSES:
        errors.append("status 必须是 recognized 或 review")
    confidence = record["confidence"]
    if confidence is not None:
        if not _number(confidence) or not 0.0 <= float(confidence) <= 1.0:
            errors.append("confidence 必须是 0 到 1 的有限数字或 None")
        else:
            confidence = float(confidence)
    reason = record["review_reason"]
    if reason is not None and not isinstance(reason, str):
        errors.append("review_reason 必须是字符串或 None")
    elif isinstance(reason, str):
        reason = reason.strip() or None

    needs_review = category == UNKNOWN or series == UNKNOWN
    if needs_review and status == "recognized":
        # Vision models sometimes return a usable value but forget to change
        # the row status when a label is unreadable. Preserve the observation
        # while conservatively downgrading it; never turn an unknown label into
        # a guessed category or series.
        status = "review"
        reason = reason or "类别或系列无法确认"
    if status == "review" and reason is None:
        errors.append("status=review 时必须提供 review_reason")

    if errors:
        raise ChartReadingValidationError(errors)
    return {
        "chart_id": chart_id, "chart_title": chart_title,
        "chart_type": chart_type, "category": category,
        "series": series, "value": value, "value_source": value_source,
        "unit": unit, "value_axis_title": value_axis_title,
        "position": position, "axis": axis,
        "status": status, "confidence": confidence, "review_reason": reason,
    }


def validate_readings(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate a non-empty collection and reject duplicate point keys."""
    if isinstance(records, (str, bytes, Mapping)):
        raise ChartReadingValidationError(["读取结果必须是非空记录序列"])
    try:
        source = list(records)
    except TypeError as exc:
        raise ChartReadingValidationError(["读取结果必须是非空记录序列"]) from exc
    if not source:
        raise ChartReadingValidationError(["读取结果不能为空"])

    normalized: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for index, record in enumerate(source):
        try:
            row = validate_reading(record)
        except ChartReadingValidationError as exc:
            errors.extend(f"第 {index + 1} 条：{msg}" for msg in exc.errors)
            continue
        # Unknown dimensions are not stable point keys. Repeated unknown labels
        # can represent distinct unreadable points in a multi-series chart, so
        # preserve them as separate review rows rather than rejecting the batch.
        if row["category"] != UNKNOWN and row["series"] != UNKNOWN:
            key = (row["chart_id"], row["category"], row["series"])
            if key in seen:
                errors.append(f"第 {index + 1} 条：类别/系列重复（同一图表的点键已存在）")
            else:
                seen.add(key)
        normalized.append(row)
    if errors:
        raise ChartReadingValidationError(errors)
    return normalized
