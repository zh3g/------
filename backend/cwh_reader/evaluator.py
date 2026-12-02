"""Step 8: Align chart CSV and standard CSV, compute accuracy, and flag large differences.

Supports both Chinese and English column names so it works out-of-the-box with
``chart_reader.chart_json_to_csv``, ``xlsx_normalizer.xlsx_to_standard_csv``,
and external teammate standard CSV files.
"""

from __future__ import annotations

import csv
import json
import math
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

if __package__:
    from .units import parse_number, unit_text
else:  # sample_check.py also supports direct script execution.
    from units import parse_number, unit_text

COMPARISON_CSV_COLUMNS = [
    "panel_id",
    "category",
    "series",
    "chart_value",
    "standard_value",
    "abs_error",
    "rel_error_pct",
    "status",
    "status_label",
    "unit_chart",
    "unit_standard",
    "source_sheet",
    "source_cell",
    "reason",
]

_ALIASES = {
    "panel_id": ("panel_id", "子图编号", "子图", "panel"),
    "category": ("category", "类别", "x", "label", "group"),
    "series": ("series", "系列", "legend", "系列名"),
    "value": ("value", "数值", "val", "y", "chart_value", "standard_value"),
    "unit": ("unit", "单位"),
    "review_status": ("review_status", "复核状态", "status"),
    "confidence": ("confidence", "识别把握", "置信度"),
    "value_source": ("value_source", "数值来源"),
    "note": ("note", "备注", "reason"),
    "source_sheet": ("来源工作表", "source_sheet", "sheet"),
    "source_cell": ("原单元格", "source_cell", "cell", "range"),
}


def _norm_key(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(text)).casefold().split())


def _read_csv_records(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return []
        col_map: dict[str, str] = {}
        lower_fields = {fn.strip().lower(): fn for fn in reader.fieldnames if fn}
        for canonical, aliases in _ALIASES.items():
            for alias in aliases:
                hit = lower_fields.get(alias.lower())
                if hit:
                    col_map[canonical] = hit
                    break
        if "category" not in col_map or "value" not in col_map:
            raise ValueError(f"{path.name} 缺少类别或数值列")
        records: list[dict[str, str]] = []
        for raw in reader:
            rec = {
                k: str(raw.get(col_map[k]) or "").strip() if k in col_map else ""
                for k in _ALIASES
            }
            if not rec["category"] and not rec["value"] and not rec["series"]:
                continue
            if not rec["unit"] and rec["value"].endswith(("%", "％")):
                rec["unit"] = "%"
            records.append(rec)
        return records


def _is_review_flag(status_text: str) -> bool:
    s = (status_text or "").strip().lower()
    return s not in ("", "ok", "confirmed", "verified", "approved", "已确认", "已复核", "通过")


def _status_label(status: str) -> str:
    return {
        "correct": "一致",
        "small_diff": "轻微差异",
        "large_diff": "【相差大】",
        "review": "待复核",
    }.get(status, status)


def evaluate_csvs(
    chart_csv_path: str | Path,
    standard_csv_path: str | Path,
    out_dir: str | Path,
    *,
    rel_tol: float = 0.05,
    abs_tol: float = 0.05,
    large_diff_rel: float = 0.10,
    large_diff_abs: float = 0.10,
) -> dict[str, Any]:
    """Align chart CSV and standard CSV, compute accuracy, and flag large discrepancies."""
    chart_path = Path(chart_csv_path).resolve()
    std_path = Path(standard_csv_path).resolve()
    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    chart_rows = _read_csv_records(chart_path)
    std_rows = _read_csv_records(std_path)

    if any(not math.isfinite(t) or t < 0 for t in (rel_tol, abs_tol, large_diff_rel, large_diff_abs)):
        raise ValueError("误差阈值必须是有限的非负数")
    if large_diff_rel < rel_tol or large_diff_abs < abs_tol:
        raise ValueError("大差异阈值须大于或等于相应的一致容差")
    rel_limit, abs_limit, rel_large, abs_large = (
        Decimal(str(t)) for t in (rel_tol, abs_tol, large_diff_rel, large_diff_abs)
    )
    # A legacy single-panel CSV often omits its panel column. Only infer a
    # missing identifier when the combined inputs describe a single panel.
    all_rows = chart_rows + std_rows
    panels = {_norm_key(r["panel_id"]) for r in all_rows if r["panel_id"]}
    implicit_panel = next(iter(panels)) if len(panels) == 1 else ""

    def panel(r: dict[str, str]) -> str:
        return _norm_key(r["panel_id"]) or implicit_panel

    series_by_panel: dict[str, set[str]] = defaultdict(set)
    for r in all_rows:
        if r["series"]:
            series_by_panel[panel(r)].add(_norm_key(r["series"]))

    def key(r: dict[str, str]) -> tuple[str, str, str]:
        pid = panel(r)
        series = _norm_key(r["series"])
        if not series and len(series_by_panel[pid]) == 1:
            series = next(iter(series_by_panel[pid]))
        return pid, _norm_key(r["category"]), series

    std_index: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for i, r in enumerate(std_rows):
        std_index[key(r)].append(i)
    chart_counts = Counter(key(r) for r in chart_rows)

    matched_std_indices: set[int] = set()
    comparison_rows: list[dict[str, str]] = []

    comparable_count = 0
    correct_count = 0
    small_diff_count = 0
    large_diff_count = 0
    review_count = 0
    abs_errors: list[float] = []
    rel_errors: list[float] = []
    large_diff_items: list[dict[str, Any]] = []

    for c_row in chart_rows:
        point_key = key(c_row)
        std_match_list = std_index.get(point_key, [])

        if len(std_match_list) == 0:
            review_count += 1
            comparison_rows.append(
                {
                    "panel_id": c_row["panel_id"],
                    "category": c_row["category"],
                    "series": c_row["series"],
                    "chart_value": c_row["value"],
                    "standard_value": "",
                    "abs_error": "",
                    "rel_error_pct": "",
                    "status": "review",
                    "status_label": _status_label("review"),
                    "unit_chart": c_row["unit"],
                    "unit_standard": "",
                    "source_sheet": "",
                    "source_cell": "",
                    "reason": "标准 CSV 中未找到匹配的类别/系列",
                }
            )
            continue

        if len(std_match_list) > 1 or chart_counts[point_key] > 1:
            review_count += 1
            comparison_rows.append(
                {
                    "panel_id": c_row["panel_id"],
                    "category": c_row["category"],
                    "series": c_row["series"],
                    "chart_value": c_row["value"],
                    "standard_value": "",
                    "abs_error": "",
                    "rel_error_pct": "",
                    "status": "review",
                    "status_label": _status_label("review"),
                    "unit_chart": c_row["unit"],
                    "unit_standard": "",
                    "source_sheet": "",
                    "source_cell": "",
                    "reason": f"匹配键重复，读图 {chart_counts[point_key]} 条，标准 {len(std_match_list)} 条",
                }
            )
            continue

        std_idx = std_match_list[0]
        matched_std_indices.add(std_idx)
        s_row = std_rows[std_idx]

        c_val = parse_number(c_row["value"])
        s_val = parse_number(s_row["value"])
        c_review = (_is_review_flag(c_row["review_status"])
                    or c_row["confidence"].casefold() in {"low", "unknown", "低", "未知"}
                    or c_row["value_source"].casefold() in {"unknown", "未知"})
        s_review = _is_review_flag(s_row["review_status"])
        reasons = []
        if point_key[1] in ("", "unknown", "未知", "?") or point_key[2] in ("unknown", "未知", "?"):
            reasons.append("类别或系列未知")
        if len(panels) > 1 and not point_key[0]:
            reasons.append("多子图数据缺少子图编号")
        units = (unit_text(c_row["unit"]), unit_text(s_row["unit"]))
        if any(u.casefold() in {"unknown", "未知", "?"} for u in units):
            reasons.append("单位标为未知")
        elif units[0] != units[1]:
            reasons.append("两侧单位不一致或一侧缺失单位")
        if reasons or c_review or s_review or c_val is None or s_val is None:
            review_count += 1
            if c_review or c_val is None:
                reasons.append(f"读图侧待复核({c_row['note'] or '无有效数值'})")
            if s_review or s_val is None:
                reasons.append(f"标准侧待复核({s_row['note'] or '无有效数值'})")
            comparison_rows.append(
                {
                    "panel_id": c_row["panel_id"],
                    "category": c_row["category"],
                    "series": c_row["series"] or s_row["series"],
                    "chart_value": c_row["value"],
                    "standard_value": s_row["value"],
                    "abs_error": "",
                    "rel_error_pct": "",
                    "status": "review",
                    "status_label": _status_label("review"),
                    "unit_chart": c_row["unit"],
                    "unit_standard": s_row["unit"],
                    "source_sheet": s_row["source_sheet"],
                    "source_cell": s_row["source_cell"],
                    "reason": "; ".join(reasons),
                }
            )
            continue

        comparable_count += 1
        # Compare decimal input against decimal cutoffs: 1.05 vs 1 is exactly 5%.
        reference = Decimal(str(s_val))
        delta = abs(Decimal(str(c_val)) - reference)
        abs_err = float(delta)
        abs_errors.append(abs_err)
        near_zero = abs(s_val) < 1.0
        rel_err: float | None = None
        if s_val != 0:
            rel_err = abs_err / abs(s_val)
            rel_errors.append(rel_err)

        within_tol = delta <= (abs_limit if near_zero else abs(reference) * rel_limit)
        if within_tol:
            status = "correct"
            correct_count += 1
            reason = (
                f"绝对误差 {abs_err:.4g} <= {abs_tol}"
                if near_zero
                else f"相对误差 {rel_err * 100:.2f}% <= {rel_tol * 100:.1f}%"
            )
        else:
            is_large = delta >= (abs_large if near_zero else abs(reference) * rel_large)
            if is_large:
                status = "large_diff"
                large_diff_count += 1
                reason = (
                    f"【相差大】绝对误差 {abs_err:.4g} >= {large_diff_abs}"
                    if near_zero
                    else f"【相差大】相对误差 {rel_err * 100:.2f}% >= {large_diff_rel * 100:.1f}%"
                )
            else:
                status = "small_diff"
                small_diff_count += 1
                reason = (
                    f"超出容差但未达大差异阈值（绝对误差 {abs_err:.4g}）"
                    if near_zero
                    else f"超出容差但未达大差异阈值（相对误差 {rel_err * 100:.2f}%）"
                )

        row_dict = {
            "panel_id": c_row["panel_id"],
            "category": c_row["category"],
            "series": c_row["series"] or s_row["series"],
            "chart_value": c_row["value"],
            "standard_value": s_row["value"],
            "abs_error": f"{abs_err:.6g}",
            "rel_error_pct": "" if rel_err is None else f"{rel_err * 100:.2f}%",
            "status": status,
            "status_label": _status_label(status),
            "unit_chart": c_row["unit"],
            "unit_standard": s_row["unit"],
            "source_sheet": s_row["source_sheet"],
            "source_cell": s_row["source_cell"],
            "reason": reason,
        }
        comparison_rows.append(row_dict)
        if status == "large_diff":
            large_diff_items.append(row_dict)

    # Also report unmatched rows that exist in standard CSV but were missed in chart CSV
    for i, s_row in enumerate(std_rows):
        if i in matched_std_indices:
            continue
        review_count += 1
        comparison_rows.append(
            {
                "panel_id": s_row["panel_id"],
                "category": s_row["category"],
                "series": s_row["series"],
                "chart_value": "",
                "standard_value": s_row["value"],
                "abs_error": "",
                "rel_error_pct": "",
                "status": "review",
                "status_label": _status_label("review"),
                "unit_chart": "",
                "unit_standard": s_row["unit"],
                "source_sheet": s_row["source_sheet"],
                "source_cell": s_row["source_cell"],
                "reason": "标准 CSV 中存在该项，但读图 CSV 中缺失/漏读",
            }
        )

    total_items = len(comparison_rows)
    accuracy = (correct_count / comparable_count) if comparable_count > 0 else None
    overall_accuracy = (correct_count / total_items) if total_items > 0 else None
    mae = (sum(abs_errors) / len(abs_errors)) if abs_errors else None
    mean_rel_error = (sum(rel_errors) / len(rel_errors)) if rel_errors else None

    diagnostic: str | None = None
    if comparable_count == 0 and chart_rows and std_rows:
        swapped_keys = {(_norm_key(r["series"]), _norm_key(r["category"])) for r in std_rows}
        swapped_hits = sum(
            1 for r in chart_rows if (_norm_key(r["category"]), _norm_key(r["series"])) in swapped_keys
        )
        if swapped_hits > 0:
            diagnostic = (
                f"检测到双方类别与系列可能行列转置：若将标准 CSV 的 (类别, 系列) 对调，可对齐 {swapped_hits} 条数据；"
                "建议在 xlsx_schema 中启用 transpose_category_series=true 后重新整理。"
            )

    comp_csv_path = dest_dir / "comparison.csv"
    with comp_csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COMPARISON_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(comparison_rows)

    summary = {
        "chart_csv": str(chart_path),
        "standard_csv": str(std_path),
        "comparison_csv": str(comp_csv_path),
        "thresholds": {
            "rel_tol": rel_tol,
            "abs_tol": abs_tol,
            "large_diff_rel": large_diff_rel,
            "large_diff_abs": large_diff_abs,
        },
        "counts": {
            "chart_count": len(chart_rows),
            "standard_count": len(std_rows),
            "total_items": total_items,
            "comparable_count": comparable_count,
            "correct_count": correct_count,
            "small_diff_count": small_diff_count,
            "large_diff_count": large_diff_count,
            "review_count": review_count,
        },
        "metrics": {
            "coverage": comparable_count / len(std_rows) if std_rows else None,
            "standard_hit_rate": correct_count / len(std_rows) if std_rows else None,
            "accuracy": None if accuracy is None else round(accuracy, 6),
            "accuracy_pct": None if accuracy is None else round(accuracy * 100.0, 2),
            "overall_accuracy_including_review": None if overall_accuracy is None else round(overall_accuracy, 6),
            "mae": mae,
            "mean_rel_error_pct": None if mean_rel_error is None else round(mean_rel_error * 100.0, 2),
        },
        "diagnostic": diagnostic,
        "large_diff_items": large_diff_items,
        "rows": comparison_rows,
    }

    report_json_path = dest_dir / "report.json"
    report_json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        "# ChartAudit v2 双 CSV 核验与准确率报告",
        "",
        f"- 读图 CSV：`{chart_path.name}`",
        f"- 标准 CSV：`{std_path.name}`",
        f"- 可比较点 / 全部标准点（覆盖）　`{comparable_count}/{len(std_rows)}`",
        f"- 容差内点 / 全部标准点（全量命中）　`{correct_count}/{len(std_rows)}`",
        f"- 可比较数据点总数：`{comparable_count}`（总条目 `{total_items}`，待复核 `{review_count}`）",
        f"- 一致点数：`{correct_count}`，轻微差异：`{small_diff_count}`，**相差大：`{large_diff_count}`**",
        (
            f"- **准确率（正确点数 ÷ 可比较点数）**：`{correct_count}/{comparable_count} = {accuracy * 100:.2f}%`"
            if accuracy is not None
            else "- **准确率（正确点数 ÷ 可比较点数）**：暂无可比较数据点"
        ),
        (
            f"- 平均绝对误差（MAE）：`{mae:.4f}`"
            if mae is not None
            else "- 平均绝对误差（MAE）：暂无"
        ),
    ]
    if diagnostic:
        md_lines.extend(["", f"> **对齐诊断提示**：{diagnostic}"])
    md_lines.extend(["", "## 【相差大】重点标出项", ""])
    if large_diff_items:
        md_lines.append("| 类别 | 系列 | 读图值 | 标准值 | 绝对误差 | 相对误差 | 来源位置 | 说明 |")
        md_lines.append("| --- | --- | ---: | ---: | ---: | ---: | --- | --- |")
        for item in large_diff_items:
            src_loc = f"{item['source_sheet']}!{item['source_cell']}" if item["source_sheet"] or item["source_cell"] else "—"
            md_lines.append(
                f"| {item['category']} | {item['series'] or '—'} | {item['chart_value']} | "
                f"{item['standard_value']} | {item['abs_error']} | {item['rel_error_pct'] or '—'} | "
                f"{src_loc} | {item['reason']} |"
            )
    else:
        md_lines.append("无【相差大】的数据点。")

    md_lines.extend(["", "## 全量逐项比对", "", "| 状态 | 类别 | 系列 | 读图值 | 标准值 | 相对误差 | 原因 |", "| --- | --- | --- | ---: | ---: | ---: | --- |"])
    for item in comparison_rows:
        md_lines.append(
            f"| {item['status_label']} | {item['category']} | {item['series'] or '—'} | "
            f"{item['chart_value'] or '—'} | {item['standard_value'] or '—'} | "
            f"{item['rel_error_pct'] or '—'} | {item['reason']} |"
        )

    report_md_path = dest_dir / "report.md"
    report_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    summary["report_json"] = str(report_json_path)
    summary["report_md"] = str(report_md_path)
    return summary
