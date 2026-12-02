"""Step 6: AI-assisted XLSX structure understanding -> Python exact cell extraction.

AI inspects a compact text preview of the workbook and outputs a schema JSON
specifying the sheet, layout ('wide', 'long', or 'column_groups'), header/data
rows, columns, and aggregation rule. Python reads the original XLSX cells
directly (never letting the LLM transcribe or invent data numbers) and writes
standardized ``standard_data.csv``.
"""

from __future__ import annotations

import csv
import json
import re
import statistics
from collections import Counter, deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from . import ai_client
from .config import AIConfig, load_ai_config
from .units import parse_number, unit_text

STANDARD_CSV_COLUMNS = [
    "类别",
    "系列",
    "数值",
    "单位",
    "来源工作表",
    "原单元格",
    "聚合方式",
    "样本数",
    "复核状态",
    "备注",
    "子图编号",
]

XLSX_SCHEMA_SYSTEM_PROMPT = """你是一个科研实验数据表（XLSX）结构解析助手。
你的任务是阅读给定的工作簿结构预览（包含工作表名称、非空区域块、行列号和单元格示例），输出一个结构化的 JSON 描述文件。
后续由 Python 程序严格按照你提供的 JSON 从原始 XLSX 中精确复制或聚合计算数值。

重要原则：
1. 你只负责判断表格结构（工作表、布局类型、表头行、数据起止行、类别列、系列、数值列、聚合方式、单位及标签映射），不要自己抄写或计算汇总数值。
2. 支持三种常见布局：
   - "wide": 二维宽表，某一列为行分组列（category_col），其他若干列各自代表一个指标列（series_columns: [{"series": "列名", "col": "B"}]）。
   - "long": 长表，包含类别列（category_col）、系列列（series_col，单系列可空）和数值列（value_col），若同一类别+系列有多行重复观测，则按 aggregate 聚合。
   - "column_groups": 科研源表常见的列分组表（如每列对应一个样本组的多次重复测量值），series_columns 中每一项指定 {"category": "类别名", "series": "系列名", "col": "P"}，对 data_row_start..data_row_end 纵向聚合（如 mean）。
3. 聚合与汇总规则（非常关键）：
   - 若工作表中已经存在“Averaged values / Mean / 平均值”汇总区域，优先选择该汇总区域并设 aggregate="direct"。
   - 若你选择的是原始重复观测行（同一行标签在 data_row_start..data_row_end 出现多次），必须设置 aggregate="mean"（绝不要设为 "direct"）。
4. 转置、筛选与标签对齐（当提供了图表结构信息时）：
   - 如果图表的横轴类别（categories）对应 Excel 的列（即 `series_columns` 里的列），而图表的图例系列（series）对应 Excel 的行（即 `category_col` 里的行标签），**必须设置** "transpose_category_series": true（仅对 wide 布局生效，Python 会将列名输出为“类别”，将行标签输出为“系列”）。
   - 可选 "include_values": ["..."] 过滤无关行（始终匹配 `category_col` 里的原始行标签，只保留匹配列表中任一项的行，例如只保留 DS1 相关行而跳过 MG1655）。
   - 可选 "category_map": {"原表名": "图表类别名"} 和 "series_map": {"原表名": "图表系列名"}，用于把 Excel 标签精确对齐到图表的类别/系列名称（Python 会在备注中保留原表标签供追溯）。注意：当 `transpose_category_series` 为 true 时，`category_map` 映射转置后的类别（即列名），`series_map` 映射转置后的系列（即行标签）。
5. 若工作簿中存在多个可能对应目标图表的区域或列（例如多个相似数据列），请在 candidates 中全部列出并按可能性排序，并设 ambiguous=true。
6. 图上单个柱若代表多个分项之和，寻找与图例定义相符的整体指标。表头字面接近而含义可能不同时，将各映射列为候选并给出依据。逐项核对图例是否都能用工作表标签解释。
7. 若 column_groups 各列的重复测量数不同，请在每个 series_columns 元素内分别填写 data_row_start 和 data_row_end，范围包括该列真实观测。
8. 多级表头结合上方合并单元格解释；分项、总项、均值和误差列分别核实。类型编号与图例名称之间若缺少明确对应依据，列出候选并设 ambiguous=true，说明待确认之处。核查 include_values、起止行和每个列名覆盖提示中全部已知类别/系列组合。
9. 只输出单个合法 JSON 对象，不要包含多余说明。"""

XLSX_SCHEMA_USER_TEMPLATE = """请分析以下 XLSX 工作簿预览，输出整理方案 JSON。
{hint_block}
期望输出的 JSON 结构：
{{
  "ambiguous": false,
  "selected_index": 0,
  "candidates": [
    {{
      "name": "候选方案名称",
      "sheet": "工作表名",
      "layout": "wide | long | column_groups",
      "header_row": 1,
      "data_row_start": 2,
      "data_row_end": 10,
      "category_col": "A",
      "series_col": null,
      "value_col": null,
      "series_columns": [
        {{"series": "Control", "col": "B", "category": null}}
      ],
      "transpose_category_series": false,
      "include_values": [],
      "category_map": {{}},
      "series_map": {{}},
      "aggregate": "direct | mean | median | sum",
      "unit": "单位或空字符串",
      "reason": "判断该区域为目标表的依据"
    }}
  ]
}}

工作簿预览如下：
{preview_text}"""


def _col_to_index(col_ref: Any, max_column: int) -> int | None:
    if col_ref is None or col_ref == "":
        return None
    text = str(col_ref).strip()
    if not text:
        return None
    try:
        idx = int(text) if text.isdecimal() else column_index_from_string(text.upper())
    except ValueError as exc:
        raise ValueError(f"无效的工作表列 {col_ref!r}") from exc
    if not 1 <= idx <= max_column:
        raise ValueError(f"所选列 {col_ref!r} 超出表格范围 A..{get_column_letter(max_column)}")
    return idx


def _is_non_empty(val: Any) -> bool:
    return val is not None and str(val).strip() != ""


def _detect_blocks(ws_val, ws_raw, *, scan_rows: int = 120, scan_cols: int = 40) -> list[dict[str, Any]]:
    """Find contiguous non-empty rectangular regions in a worksheet preview window."""
    max_r = min(ws_val.max_row or 0, scan_rows)
    max_c = min(ws_val.max_column or 0, scan_cols)
    if max_r == 0 or max_c == 0:
        return []

    occupied: set[tuple[int, int]] = set()
    for r in range(1, max_r + 1):
        for c in range(1, max_c + 1):
            v = ws_val.cell(r, c).value
            raw = ws_raw.cell(r, c).value
            if _is_non_empty(v) or _is_non_empty(raw):
                occupied.add((r, c))

    visited: set[tuple[int, int]] = set()
    blocks: list[dict[str, Any]] = []
    for start in sorted(occupied):
        if start in visited:
            continue
        q = deque([start])
        visited.add(start)
        min_r = max_r_b = start[0]
        min_c = max_c_b = start[1]
        count = 0
        while q:
            r, c = q.popleft()
            count += 1
            min_r, max_r_b = min(min_r, r), max(max_r_b, r)
            min_c, max_c_b = min(min_c, c), max(max_c_b, c)
            for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nb = (r + dr, c + dc)
                if nb in occupied and nb not in visited:
                    visited.add(nb)
                    q.append(nb)
        blocks.append(
            {
                "range": f"{get_column_letter(min_c)}{min_r}:{get_column_letter(max_c_b)}{max_r_b}",
                "row_start": min_r,
                "row_end": max_r_b,
                "col_start": min_c,
                "col_end": max_c_b,
                "cell_count": count,
            }
        )
    return blocks


def _format_cell_preview(cached: Any, raw: Any) -> str:
    if isinstance(raw, str) and raw.startswith("=") and cached is None:
        return f"<FORMULA_NO_CACHE:{raw}>"
    val = cached if cached is not None else raw
    if val is None:
        return ""
    text = str(val).replace("\r", " ").replace("\n", " ").strip()
    if len(text) > 40:
        text = text[:37] + "..."
    return text


def preview_xlsx(
    xlsx_path: str | Path,
    *,
    max_rows_per_sheet: int = 80,
    max_cols_per_sheet: int = 26,
    max_scan_rows: int = 150,
) -> dict[str, Any]:
    """Read workbook safely and produce structured metadata + compact LLM preview text."""
    path = Path(xlsx_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"XLSX file not found: {path}")

    wb_val = load_workbook(filename=path, read_only=False, data_only=True)
    wb_raw = load_workbook(filename=path, read_only=False, data_only=False)
    try:
        sheets_info: list[dict[str, Any]] = []
        preview_lines: list[str] = [f"文件: {path.name}", f"工作表数量: {len(wb_val.sheetnames)}", ""]

        for name in wb_val.sheetnames:
            ws_val = wb_val[name]
            ws_raw = wb_raw[name]
            max_r = ws_val.max_row or 0
            max_c = ws_val.max_column or 0
            blocks = _detect_blocks(ws_val, ws_raw)

            preview_lines.append(
                f"=== 工作表: {name} (总行数={max_r}, 总列数={max_c}, 非空块数={len(blocks)}) ==="
            )
            if blocks:
                block_desc = ", ".join(f"{b['range']}({b['cell_count']} cells)" for b in blocks[:8])
                preview_lines.append(f"候选区域块: {block_desc}")

            scan_r = min(max_r, max_scan_rows)
            show_c = min(max_c, max_cols_per_sheet)
            if scan_r > 0 and show_c > 0:
                col_headers = [get_column_letter(c) for c in range(1, show_c + 1)]
                preview_lines.append("列号: " + " | ".join(col_headers))
                shown_nonempty = 0
                last_scanned_r = 0
                for r in range(1, scan_r + 1):
                    last_scanned_r = r
                    row_cells = []
                    has_any = False
                    for c in range(1, show_c + 1):
                        txt = _format_cell_preview(
                            ws_val.cell(r, c).value,
                            ws_raw.cell(r, c).value,
                        )
                        if txt:
                            has_any = True
                            row_cells.append(f"{get_column_letter(c)}{r}={txt}")
                    if has_any:
                        preview_lines.append(f"Row {r}: " + " | ".join(row_cells))
                        shown_nonempty += 1
                        if shown_nonempty >= max_rows_per_sheet:
                            break
                if max_r > last_scanned_r:
                    preview_lines.append(f"... (后续第 {last_scanned_r + 1}..{max_r} 行未展开)")
            preview_lines.append("")

            sheets_info.append(
                {
                    "name": name,
                    "max_row": max_r,
                    "max_column": max_c,
                    "blocks": blocks,
                }
            )
    finally:
        wb_val.close()
        wb_raw.close()

    return {
        "xlsx_path": str(path),
        "sheets": sheets_info,
        "preview_text": "\n".join(preview_lines).strip(),
    }


def _aggregate_values(values: list[float], method: str) -> float:
    m = (method or "direct").strip().lower()
    if m == "direct":
        return values[0]
    if m == "mean":
        return float(statistics.fmean(values))
    if m == "median":
        return float(statistics.median(values))
    if m == "sum":
        return float(sum(values))
    raise ValueError(f"Unsupported aggregate method: {method!r}")


def _number_text(value: float | None) -> str:
    if value is None:
        return ""
    return str(value).removesuffix(".0")


def _label(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _cell_list(cells: list[str], separator: str) -> str:
    if len(cells) == 1:
        return cells[0]
    # Groups can contain only some rows, or span multiple columns after
    # mapping labels. A rectangular range would claim unrelated cells.
    parts = [re.fullmatch(r"([A-Z]+)([0-9]+)", cell).groups() for cell in cells]
    col, first = parts[0]
    if all(c == col and int(r) == int(first) + i for i, (c, r) in enumerate(parts)):
        return separator.join((cells[0], cells[-1]))
    return ",".join(cells)


def _extract_cell_number(ws_val, ws_raw, row: int, col: int, unit: str) -> tuple[float | None, bool, str]:
    """Return (numeric_value, formula_missing_cache, note)."""
    cached = ws_val.cell(row, col).value
    raw = ws_raw.cell(row, col).value
    if isinstance(raw, str) and raw.startswith("=") and cached is None:
        return None, True, f"单元格 {get_column_letter(col)}{row} 为公式({raw})但缺少缓存计算结果"
    num = parse_number(cached if cached is not None else raw)
    if num is None:
        raw_present = _is_non_empty(cached) or _is_non_empty(raw)
        if raw_present:
            return None, False, f"单元格 {get_column_letter(col)}{row} 非数值({cached if cached is not None else raw})"
        return None, False, ""
    # Excel stores a displayed percentage as a fraction. A plain numeric cell
    # with a percent unit in the header already contains percentage points.
    if unit == "%" and isinstance(cached, (float, int)):
        fmt = re.sub(r'"[^"]*"|\\.', '', ws_val.cell(row, col).number_format)
        if "%" in fmt:
            return num * 100, False, "由 Excel 百分比格式换算为百分点"
    return num, False, ""


def _norm_label_key(text: Any) -> str:
    return " ".join(_label(text).casefold().split())


def _matches_include_values(raw_text: str, include_values: list[str] | None) -> bool:
    if not include_values:
        return True
    raw_norm = _norm_label_key(raw_text)
    if not raw_norm:
        return False
    for inc in include_values:
        inc_norm = _norm_label_key(inc)
        if not inc_norm:
            continue
        if raw_norm == inc_norm or re.search(r"(?<![\w.+-])" + re.escape(inc_norm) + r"(?![\w.+-])", raw_norm):
            return True
    return False


def _prepare_label_map(raw_map: Any) -> dict[str, str]:
    if not isinstance(raw_map, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw_map.items():
        nk = _norm_label_key(k)
        sv = _label(v)
        if nk and sv:
            out[nk] = sv
    return out


def _apply_label_map(raw_label: str, prepared_map: dict[str, str]) -> tuple[str, str]:
    """Return (mapped_label, audit_note_if_remapped)."""
    if not prepared_map or not raw_label:
        return raw_label, ""
    nk = _norm_label_key(raw_label)
    mapped = prepared_map.get(nk)
    if mapped and mapped != raw_label:
        return mapped, f"原表标签: {raw_label}"
    return raw_label, ""


def _extract_rows_from_candidate(
    ws_val,
    ws_raw,
    sheet_name: str,
    candidate: dict[str, Any],
) -> list[dict[str, str]]:
    layout = str(candidate.get("layout") or "wide").strip().lower()
    aggregate = str(candidate.get("aggregate") or "direct").strip().lower()
    if aggregate not in {"direct", "mean", "median", "sum"}:
        raise ValueError(f"不支持的聚合方式 {aggregate!r}")
    unit = unit_text(candidate.get("unit"))
    max_column = ws_val.max_column
    header_row = int(candidate.get("header_row") or 1)
    row_start = int(candidate.get("data_row_start") or (header_row + 1))
    row_end = int(candidate.get("data_row_end") or ws_val.max_row or row_start)
    if not (1 <= header_row <= ws_val.max_row and 1 <= row_start <= row_end <= ws_val.max_row):
        raise ValueError(f"表头或取值范围超出工作表：{header_row=}，{row_start=}，{row_end=}")

    include_values = [str(v).strip() for v in (candidate.get("include_values") or []) if str(v).strip()]
    cat_map = _prepare_label_map(candidate.get("category_map"))
    ser_map = _prepare_label_map(candidate.get("series_map"))

    out_rows: list[dict[str, str]] = []

    if layout == "wide":
        cat_col = _col_to_index(candidate.get("category_col"), max_column)
        if cat_col is None:
            raise ValueError("wide 布局必须提供 category_col")
        series_cols = candidate.get("series_columns") or []
        if not series_cols:
            raise ValueError("wide 布局必须提供 series_columns")
        transpose = bool(candidate.get("transpose_category_series"))

        grouped_wide: dict[tuple[str, str], dict[str, Any]] = {}
        order_wide: list[tuple[str, str]] = []
        for r in range(row_start, row_end + 1):
            cat_val = ws_val.cell(r, cat_col).value
            if cat_val is None:
                cat_val = ws_raw.cell(r, cat_col).value
            cat_str = _label(cat_val)
            if not cat_str or not _matches_include_values(cat_str, include_values):
                continue
            for item in series_cols:
                c_idx = _col_to_index(item.get("col"), max_column)
                if c_idx is None:
                    raise ValueError("series_columns 的每一项都需要指定 col")
                series_name = _label(item.get("series")) or _label(ws_val.cell(header_row, c_idx).value) or get_column_letter(c_idx)
                raw_out_cat, raw_out_ser = (series_name, cat_str) if transpose else (cat_str, series_name)
                out_cat, cat_map_note = _apply_label_map(raw_out_cat, cat_map)
                out_ser, ser_map_note = _apply_label_map(raw_out_ser, ser_map)
                map_notes = [n for n in (cat_map_note, ser_map_note) if n]
                key = (out_cat, out_ser)
                if aggregate == "direct":
                    cell_ref = f"{get_column_letter(c_idx)}{r}"
                    num, formula_missing, note = _extract_cell_number(ws_val, ws_raw, r, c_idx, unit)
                    status = "ok"
                    if formula_missing or num is None:
                        status = "review"
                        if not note:
                            note = f"单元格 {cell_ref} 为空"
                    all_notes = [n for n in [note, *map_notes] if n]
                    out_rows.append(
                        {
                            "类别": out_cat,
                            "系列": out_ser,
                            "数值": _number_text(num),
                            "单位": unit,
                            "来源工作表": sheet_name,
                            "原单元格": cell_ref,
                            "聚合方式": "direct",
                            "样本数": "0" if num is None else "1",
                            "复核状态": status,
                            "备注": "; ".join(all_notes),
                        }
                    )
                else:
                    if key not in grouped_wide:
                        grouped_wide[key] = {
                            "nums": [],
                            "cells": [],
                            "notes": list(map_notes),
                            "formula_missing": False,
                            "empty_count": 0,
                        }
                        order_wide.append(key)
                    cell_ref = f"{get_column_letter(c_idx)}{r}"
                    num, formula_missing, note = _extract_cell_number(ws_val, ws_raw, r, c_idx, unit)
                    grouped_wide[key]["cells"].append(cell_ref)
                    if formula_missing:
                        grouped_wide[key]["formula_missing"] = True
                    if note and note not in grouped_wide[key]["notes"]:
                        grouped_wide[key]["notes"].append(note)
                    if num is None:
                        grouped_wide[key]["empty_count"] += 1
                    else:
                        grouped_wide[key]["nums"].append(num)

        if aggregate != "direct":
            for key in order_wide:
                out_cat, out_ser = key
                bucket = grouped_wide[key]
                nums = bucket["nums"]
                cells = bucket["cells"]
                cell_desc = _cell_list(cells, ":")
                notes = list(bucket["notes"])
                status = "ok"
                agg_val: float | None = None
                if bucket["formula_missing"] or not nums:
                    status = "review"
                    if not notes:
                        notes.append(f"{cell_desc} 内无有效数值")
                else:
                    if bucket["empty_count"]:
                        status = "review"
                        notes.append(f"{cell_desc} 存在 {bucket['empty_count']}/{len(cells)} 个空/无效单元格")
                    agg_val = _aggregate_values(nums, aggregate)
                out_rows.append(
                    {
                        "类别": out_cat,
                        "系列": out_ser,
                        "数值": _number_text(agg_val),
                        "单位": unit,
                        "来源工作表": sheet_name,
                        "原单元格": cell_desc,
                        "聚合方式": aggregate,
                        "样本数": str(len(nums)),
                        "复核状态": status,
                        "备注": "; ".join(notes[:5]),
                    }
                )

    elif layout == "long":
        cat_col = _col_to_index(candidate.get("category_col"), max_column)
        val_col = _col_to_index(candidate.get("value_col"), max_column)
        ser_col = _col_to_index(candidate.get("series_col"), max_column)
        if cat_col is None or val_col is None:
            raise ValueError("long 布局必须提供 category_col 和 value_col")

        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for r in range(row_start, row_end + 1):
            cat_val = ws_val.cell(r, cat_col).value
            if cat_val is None:
                cat_val = ws_raw.cell(r, cat_col).value
            raw_cat_str = _label(cat_val)
            if not raw_cat_str or not _matches_include_values(raw_cat_str, include_values):
                continue
            raw_ser_str = ""
            if ser_col is not None:
                sv = ws_val.cell(r, ser_col).value
                if sv is None:
                    sv = ws_raw.cell(r, ser_col).value
                raw_ser_str = _label(sv)
            cat_str, cat_map_note = _apply_label_map(raw_cat_str, cat_map)
            ser_str, ser_map_note = _apply_label_map(raw_ser_str, ser_map)
            map_notes = [n for n in (cat_map_note, ser_map_note) if n]
            key = (cat_str, ser_str)
            if key not in grouped:
                grouped[key] = {"nums": [], "cells": [], "notes": list(map_notes), "formula_missing": False}
                order.append(key)
            cell_ref = f"{get_column_letter(val_col)}{r}"
            num, formula_missing, note = _extract_cell_number(ws_val, ws_raw, r, val_col, unit)
            grouped[key]["cells"].append(cell_ref)
            if formula_missing:
                grouped[key]["formula_missing"] = True
            if note and note not in grouped[key]["notes"]:
                grouped[key]["notes"].append(note)
            if num is not None:
                grouped[key]["nums"].append(num)

        for key in order:
            cat_str, ser_str = key
            bucket = grouped[key]
            nums = bucket["nums"]
            cells = bucket["cells"]
            cell_desc = _cell_list(cells, "..")
            notes = list(bucket["notes"])
            status = "ok"
            agg_val: float | None = None
            if bucket["formula_missing"] or not nums:
                status = "review"
                if not notes:
                    notes.append("无有效数值")
            elif aggregate == "direct" and len(nums) > 1:
                status = "review"
                notes.append(f"存在 {len(nums)} 条重复记录且聚合方式为 direct")
            else:
                agg_val = _aggregate_values(nums, aggregate)
                if len(cells) != len(nums):
                    status = "review"
                    notes.append("所选记录含空值或非数值")

            out_rows.append(
                {
                    "类别": cat_str,
                    "系列": ser_str,
                    "数值": _number_text(agg_val),
                    "单位": unit,
                    "来源工作表": sheet_name,
                    "原单元格": cell_desc,
                    "聚合方式": aggregate,
                    "样本数": str(len(nums)),
                    "复核状态": status,
                    "备注": "; ".join(notes),
                }
            )

    elif layout == "column_groups":
        series_cols = candidate.get("series_columns") or []
        if not series_cols:
            raise ValueError("column_groups 布局必须提供 series_columns")
        for item in series_cols:
            start = int(item.get("data_row_start", row_start))
            end = int(item.get("data_row_end", row_end))
            if not (1 <= start <= end <= ws_val.max_row):
                raise ValueError(f"列 {item.get('col')} 范围无效：{start}..{end}")
            c_idx = _col_to_index(item.get("col"), max_column)
            if c_idx is None:
                raise ValueError("series_columns 的每一项都需要指定 col")
            col_letter = get_column_letter(c_idx)
            raw_cat_str = _label(item.get("category")) or _label(ws_val.cell(header_row, c_idx).value) or col_letter
            raw_ser_str = _label(item.get("series"))
            cat_str, cat_map_note = _apply_label_map(raw_cat_str, cat_map)
            ser_str, ser_map_note = _apply_label_map(raw_ser_str, ser_map)
            nums: list[float] = []
            notes: list[str] = [n for n in (cat_map_note, ser_map_note) if n]
            missing_rows: list[int] = []
            formula_missing_any = False

            # A shared block may bound replicate columns of unequal lengths.
            # Honor explicit per-column ranges, formulas and interior gaps.
            if "data_row_end" not in item and aggregate != "direct":
                block_end = end
                while end > start and ws_raw.cell(end, c_idx).value is None:
                    end -= 1
                if end < block_end:
                    notes.append(f"该列最后一个观测在第 {end} 行，表块末尾有 {block_end-end} 个空格")
            for r in range(start, end + 1):
                num, formula_missing, note = _extract_cell_number(ws_val, ws_raw, r, c_idx, unit)
                if formula_missing:
                    formula_missing_any = True
                if note:
                    notes.append(note)
                if num is None:
                    missing_rows.append(r)
                else:
                    nums.append(num)

            expected_n = end - start + 1
            a1_range = f"{col_letter}{start}:{col_letter}{end}"
            status = "ok"
            agg_val: float | None = None
            if formula_missing_any or not nums:
                status = "review"
                if not notes:
                    notes.append(f"{a1_range} 内无有效数值")
            elif aggregate == "direct" and len(nums) != 1:
                status = "review"
                notes.append("direct 对应多个观测值，需指定聚合方式")
            else:
                if missing_rows:
                    status = "review"
                    notes.append(f"{a1_range} 存在 {len(missing_rows)}/{expected_n} 个空/无效单元格")
                agg_val = _aggregate_values(nums, aggregate)

            out_rows.append(
                {
                    "类别": cat_str,
                    "系列": ser_str,
                    "数值": _number_text(agg_val),
                    "单位": unit,
                    "来源工作表": sheet_name,
                    "原单元格": a1_range,
                    "聚合方式": aggregate,
                    "样本数": str(len(nums)),
                    "复核状态": status,
                    "备注": "; ".join(notes[:5]),
                }
            )
    else:
        raise ValueError(f"不支持的表格布局类型: {layout!r}")

    return out_rows


def xlsx_to_standard_csv(
    xlsx_path: str | Path,
    schema_json_or_path: dict[str, Any] | str | Path,
    out_csv_path: str | Path,
    *,
    candidate_index: int | None = None,
    expected_points: Iterable[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Extract standardized CSV directly from XLSX cells according to ``schema_json``."""
    path = Path(xlsx_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"XLSX file not found: {path}")

    if isinstance(schema_json_or_path, (str, Path)):
        schema = json.loads(Path(schema_json_or_path).read_text(encoding="utf-8"))
    else:
        schema = dict(schema_json_or_path)

    candidates = schema.get("candidates") or []
    if not candidates and "sheet" in schema:
        candidates = [schema]
    if not isinstance(candidates, list) or not candidates or not all(isinstance(c, dict) for c in candidates):
        raise ValueError("schema JSON 中没有可用的 candidates")

    idx = candidate_index if candidate_index is not None else int(schema.get("selected_index") or 0)
    if idx < 0 or idx >= len(candidates):
        raise IndexError(f"candidate_index={idx} 超出范围（共 {len(candidates)} 个候选）")
    cand = candidates[idx]
    sheet_name = str(cand.get("sheet") or "").strip()

    wb_val = load_workbook(filename=path, read_only=False, data_only=True)
    wb_raw = load_workbook(filename=path, read_only=False, data_only=False)
    try:
        if sheet_name not in wb_val.sheetnames:
            raise ValueError(f"工作表 {sheet_name!r} 不存在；可用工作表: {wb_val.sheetnames}")
        rows = _extract_rows_from_candidate(wb_val[sheet_name], wb_raw[sheet_name], sheet_name, cand)
        if not rows:
            raise ValueError("映射未产生数据行，请核查区域、类别筛选和数值列")
    finally:
        wb_val.close()
        wb_raw.close()

    structure_check = None
    actual = Counter((_norm_label_key(r["类别"]), _norm_label_key(r["系列"])) for r in rows)
    if expected_points is None:
        expected_points = (schema.get("structure_check") or {}).get("expected_points")
    missing = []
    if expected_points is not None:
        unknown = {"", "unknown", "未知", "?"}
        expected = {}
        for category, series in sorted(expected_points):
            key = (_norm_label_key(category), _norm_label_key(series))
            if key[0] not in unknown and key[1] not in {"unknown", "未知", "?"}:
                expected[key] = (_label(category), _label(series))
        missing = [{"category": c, "series": s} for k, (c, s) in expected.items() if k not in actual]
        structure_check = {
            "candidate_index": idx,
            "expected_points": list(expected.values()),
            "expected_count": len(expected),
            "matched_count": sum(actual[k] == 1 for k in expected),
            "missing_points": missing,
            "duplicate_points": [{"category": c, "series": s, "count": count}
                                 for (c, s), count in actual.items() if count > 1],
        }
    reasons = []
    if schema.get("ambiguous") or len(candidates) > 1:
        reasons.append("候选区域有歧义")
    if missing:
        reasons.append(f"映射缺少图上 {len(missing)} 个类别/系列组合，见 structure_check")
    ambiguous = bool(reasons) and candidate_index is None
    for row in rows:
        row["子图编号"] = _label(schema.get("panel_id") or cand.get("panel_id"))
        if ambiguous:
            row["复核状态"] = "review"
            row["备注"] = "；".join(filter(None, (row["备注"], *reasons, "需指定 candidate_index")))
        if actual[(_norm_label_key(row["类别"]), _norm_label_key(row["系列"]))] > 1:
            row["复核状态"] = "review"
            row["备注"] = "；".join(filter(None, (row["备注"], "多个标准值对应同一类别和系列，请核对映射或聚合规则")))

    csv_path = Path(out_csv_path).resolve()
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=STANDARD_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    ok_count = sum(1 for r in rows if r["复核状态"] == "ok")
    review_count = len(rows) - ok_count
    return {
        "csv_path": str(csv_path),
        "sheet": sheet_name,
        "candidate_index": idx,
        "candidate_count": len(candidates),
        "ambiguous": ambiguous,
        "structure_check": structure_check,
        "total_rows": len(rows),
        "ok_count": ok_count,
        "review_count": review_count,
    }


def infer_xlsx_schema_with_ai(
    xlsx_path: str | Path,
    out_dir: str | Path,
    *,
    hint: str | None = None,
    ai_config: AIConfig | None = None,
    from_json: str | Path | None = None,
    candidate_index: int | None = None,
    preview_only: bool = False,
    expected_points: Iterable[tuple[str, str]] | None = None,
    panel_id: str | None = None,
) -> dict[str, Any]:
    """Preview an XLSX, infer schema JSON with AI (or load ``from_json``), and write ``standard_data.csv``."""
    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    preview = preview_xlsx(xlsx_path)
    preview_path = dest_dir / "xlsx_preview.txt"
    preview_path.write_text(preview["preview_text"], encoding="utf-8")

    if preview_only:
        return {
            "ok": True,
            "mode": "preview_only",
            "preview_path": str(preview_path),
            "sheets": preview["sheets"],
        }

    schema_path = dest_dir / "xlsx_schema.json"
    csv_path = dest_dir / "standard_data.csv"

    def convert(schema: dict[str, Any], mode: str, model: str | None = None) -> dict[str, Any]:
        if not isinstance(schema, dict):
            return {"ok": False, "error": "XLSX 映射必须是 JSON 对象"}
        if panel_id:
            schema["panel_id"] = panel_id
        result = {
            "mode": mode,
            "preview_path": str(preview_path),
            "schema_path": str(schema_path),
        }
        if model:
            result["model"] = model
        try:
            csv_summary = xlsx_to_standard_csv(xlsx_path, schema, csv_path, candidate_index=candidate_index,
                                               expected_points=expected_points)
        except (ValueError, IndexError, KeyError, TypeError, AttributeError) as error:
            schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"ok": False, **result, "error": f"无法按此映射整理工作簿：{error}"}
        if csv_summary["structure_check"] is not None:
            schema["structure_check"] = csv_summary["structure_check"]
        schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, **result, **csv_summary}

    if from_json is not None:
        schema = json.loads(Path(from_json).resolve().read_text(encoding="utf-8-sig"))
        return convert(schema, "from_json")

    cfg = ai_config or load_ai_config("llm")
    hint_block = f"\n补充参考提示（来自图表侧信息）：{hint.strip()}\n" if hint and hint.strip() else ""
    user_prompt = XLSX_SCHEMA_USER_TEMPLATE.format(
        hint_block=hint_block,
        preview_text=preview["preview_text"],
    )
    messages = [
        {"role": "system", "content": XLSX_SCHEMA_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    resp = ai_client.chat_json(cfg, messages, max_tokens=3000, timeout=120, required_keys=("candidates",))
    if not resp["ok"] or resp["parsed"] is None:
        error_path = dest_dir / "xlsx_schema_error.json"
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
            "preview_path": str(preview_path),
            "error_path": str(error_path),
        }

    schema = resp["parsed"]
    schema.pop("structure_check", None)
    return convert(schema, "llm", resp.get("model"))
