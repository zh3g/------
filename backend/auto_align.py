"""Deterministic image-vs-source alignment for the one-piece flow.

The AI ``source-proposal`` route is good at odd layouts but fragile on plain
tables: it may pick the wrong value column or lose numeric label formatting
(e.g. ``1`` vs ``1.0``). For the "one-click" page we prefer a transparent,
repeatable alignment that reads the whole table and matches labels directly.

Supported table shapes
- wide: ``Category | S1 | S2`` where the header cells carry the series names
- long: ``Category | Series | Value`` with an explicit series column
"""
from __future__ import annotations

import io
import math

from openpyxl import load_workbook

MAX_ROWS = 20000
MAX_COLS = 60
MAX_HEADER_SCAN = 12

TRIVIAL_SERIES = {"", "未知", "单系列", "none", "null"}


def _norm(value):
    """Normalize a label so ``1``, ``1.0`` and `` 1 `` compare equal."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).casefold()
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return ""
        return "%.10g" % float(value)
    text = str(value).strip()
    if not text:
        return ""
    try:
        return "%.10g" % float(text)
    except ValueError:
        return text.casefold()


def _as_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    try:
        number = float(str(value).strip())
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _load_grid(blob):
    wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    grids = []
    try:
        for ws in wb.worksheets:
            max_row = min(ws.max_row or 0, MAX_ROWS)
            max_col = min(ws.max_column or 0, MAX_COLS)
            if max_row < 2 or max_col < 2:
                continue
            rows = []
            for row in ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col, values_only=True):
                rows.append(list(row))
            grids.append((ws.title, rows))
    finally:
        wb.close()
    return grids


def _column_is_numeric(rows, index):
    total = 0
    numeric = 0
    for row in rows:
        if index >= len(row):
            continue
        cell = row[index]
        if cell is None or (isinstance(cell, str) and not cell.strip()):
            continue
        total += 1
        if _as_number(cell) is not None:
            numeric += 1
    return total > 0 and numeric / total >= 0.7


def _best_category_column(header_row, data_rows, chart_categories):
    """Column whose values best overlap the chart's categories.

    Numeric categories (e.g. an X axis of 1,2,3,4) are valid; a text column is
    preferred only when it ties with a numeric one.
    """
    width = max((len(r) for r in data_rows), default=0)
    best = (None, -1, False)
    for col in range(width):
        values = {_norm(r[col]) for r in data_rows if col < len(r) and _norm(r[col])}
        if not values:
            continue
        score = len(values & chart_categories)
        if score == 0:
            continue
        numeric = _column_is_numeric(data_rows, col)
        # Prefer text columns on ties (score equal), otherwise higher overlap wins.
        if score > best[1] or (score == best[1] and best[2] and not numeric):
            best = (col, score, numeric)
    return best[0], max(best[1], 0)


def _build_map_wide(cat_col, numeric_cols, header_row, data_rows, series_headers_by_col, use_series):
    """(category, series)->value for wide tables."""
    mapping = {}
    for row in data_rows:
        if cat_col >= len(row):
            continue
        cat = _norm(row[cat_col])
        if not cat:
            continue
        for col in numeric_cols:
            if col >= len(row):
                continue
            value = _as_number(row[col])
            if value is None:
                continue
            series = _norm(series_headers_by_col.get(col, "")) if use_series else ""
            mapping.setdefault((cat, series), value)
    return mapping


def _build_map_long(cat_col, series_col, value_col, data_rows):
    mapping = {}
    for row in data_rows:
        if max(cat_col, series_col, value_col) >= len(row):
            continue
        cat = _norm(row[cat_col])
        value = _as_number(row[value_col])
        if not cat or value is None:
            continue
        mapping.setdefault((cat, _norm(row[series_col])), value)
    return mapping


def _score(mapping, points, use_series):
    hit = 0
    for point in points:
        key = (_norm(point.get("category")), _norm(point.get("series")) if use_series else "")
        if key in mapping:
            hit += 1
    return hit


def auto_compare(blob, filename, chart, tolerance=0.05):
    """Align chart points to a source table and compute absolute/relative errors."""
    from .source_adapter import normalize_source

    if not isinstance(chart, dict) or not isinstance(chart.get("points"), list) or not chart["points"]:
        raise ValueError("图读数据为空，无法对比")
    points = [p for p in chart["points"] if isinstance(p, dict)]
    if len(points) > 5000:
        raise ValueError("图读数据点过多")

    xlsx, _ = normalize_source(blob, filename)
    if not xlsx:
        raise ValueError("源表为空")
    grids = _load_grid(xlsx)

    chart_categories = {_norm(p.get("category")) for p in points if _norm(p.get("category"))}
    chart_series = {_norm(p.get("series")) for p in points}
    chart_series -= TRIVIAL_SERIES
    use_series = len(chart_series) > 1

    best = None  # (hits, mapping, meta)
    for sheet_name, rows in grids:
        scan = min(MAX_HEADER_SCAN, max(0, len(rows) - 1))
        for header_idx in range(scan):
            header = rows[header_idx]
            data_rows = rows[header_idx + 1:]
            if not data_rows:
                continue
            cat_col, cat_score = _best_category_column(header, data_rows, chart_categories)
            if cat_col is None or cat_score == 0:
                continue
            width = max((len(r) for r in data_rows), default=0)
            numeric_cols = [c for c in range(width) if c != cat_col and _column_is_numeric(data_rows, c)]
            if not numeric_cols:
                continue

            if use_series:
                # Wide: series names sit in the header of each numeric column.
                series_headers = {c: (header[c] if c < len(header) else "") for c in numeric_cols}
                mapping = _build_map_wide(cat_col, numeric_cols, header, data_rows,
                                          series_headers, use_series=True)
                hits = _score(mapping, points, True)
                if best is None or hits > best[0]:
                    best = (hits, mapping, {"sheet": sheet_name, "header_row": header_idx + 1,
                                            "category_column": cat_col, "series_column": None,
                                            "value_column": numeric_cols[0], "mode": "wide"})
                # Long: an explicit text series column plus one value column.
                text_cols = [c for c in range(width) if c != cat_col and c not in numeric_cols]
                for sc in text_cols:
                    series_values = {_norm(r[sc]) for r in data_rows if sc < len(r) and _norm(r[sc])}
                    if not (series_values & chart_series):
                        continue
                    for vc in numeric_cols:
                        mapping = _build_map_long(cat_col, sc, vc, data_rows)
                        hits = _score(mapping, points, True)
                        if best is None or hits > best[0]:
                            best = (hits, mapping, {"sheet": sheet_name, "header_row": header_idx + 1,
                                                    "category_column": cat_col, "series_column": sc,
                                                    "value_column": vc, "mode": "long"})
            else:
                # Single series: every numeric column maps category->value; keep the best.
                for vc in numeric_cols:
                    mapping = _build_map_wide(cat_col, [vc], header, data_rows, {}, use_series=False)
                    hits = _score(mapping, points, False)
                    if best is None or hits > best[0]:
                        best = (hits, mapping, {"sheet": sheet_name, "header_row": header_idx + 1,
                                                "category_column": cat_col, "series_column": None,
                                                "value_column": vc, "mode": "single"})

    if best is None:
        raise ValueError("无法在源表中定位与图上类别对应的数据列")

    hits, mapping, meta = best
    result_rows = []
    matched = within = 0
    for point in points:
        category = point.get("category")
        series = point.get("series")
        image_value = _as_number(point.get("value"))
        use_key = use_series and meta["mode"] == "wide"
        key = (_norm(category), _norm(series) if use_key else "")
        source_value = mapping.get(key)
        if source_value is None and not use_key:
            # Fall back to category-only lookup (covers stray series labels).
            source_value = mapping.get((_norm(category), ""))
        absolute_error = relative_error = None
        status = "待确认"
        if image_value is not None and source_value is not None:
            matched += 1
            absolute_error = round(image_value - source_value, 6)
            abs_error = abs(absolute_error)
            if abs(source_value) >= 1e-9:
                relative_error = round(abs_error / abs(source_value), 6)
                within_now = relative_error <= tolerance
            else:
                within_now = abs_error <= 0.5
            status = "符合" if within_now else "差异"
            within += int(within_now)
        result_rows.append({
            "category": category, "series": series,
            "image_value": image_value, "source_value": source_value,
            "absolute_error": absolute_error, "relative_error": relative_error,
            "status": status,
        })

    return {
        "rows": result_rows,
        "matched": matched,
        "within": within,
        "total": len(points),
        "tolerance": tolerance,
        "mapping": {k: v for k, v in meta.items()},
        "accuracy": (within / matched) if matched else None,
        "note": "确定性对齐：按类别（多系列再按系列）标签匹配源表数值；容差为相对误差。",
    }
