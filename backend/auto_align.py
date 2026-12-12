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
import re

from openpyxl import load_workbook

MAX_ROWS = 20000
MAX_COLS = 60
MAX_HEADER_SCAN = 12

TRIVIAL_SERIES = {"", "未知", "单系列", "none", "null"}

# Absolute error floor, as a fraction of the source value span. Chart reading
# near the axis origin is limited by pixel resolution, so a pure relative
# tolerance would flag correct readings as differences.
ABS_FLOOR_RATIO = 0.05

# Panel labels such as "Fig 1c", "Figure 2A" or a bare "c".
_LABEL_RE = re.compile(r"(?:fig(?:ure)?\.?|图)\s*([0-9]+)?\s*[-–_.]?\s*([a-z])\b", re.I)
_BARE_LABEL_RE = re.compile(r"^\(?([a-z])\)?$", re.I)
# Marks a cell that names a figure panel ("Fig 1c", "Figure 2A", "图3b").
_FIGURE_RE = re.compile(r"fig(?:ure)?|图", re.I)
# Replicate counters: "Set1", "rep2", "#3", plain "1".
_GENERIC_RE = re.compile(
    r"^(?:set|rep|repeat|sample|run|trial|value|val|data|series|值|样本|重复|序号)?\s*#?\s*\d+$",
    re.I,
)
# Scale markers such as "*10^6" or "×10⁶" (kept as text, never a series name).
_SCALE_RE = re.compile(r"^[×xX*]?\s*10\s*\^?\s*[-–]?\s*\d+$")
_TIME_RE = re.compile(r"^(?:time(?:\s*points?)?|时间(?:点)?|t)$", re.I)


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


def _split_condition(value, chart_categories):
    """Split ``"EF SCoR2+/+"`` into ``("ef", "scor2+/+")``.

    Some sheets keep the axis category and the legend entry in one cell; the
    category prefix decides the mapping, the rest becomes the series name.
    """
    text = _cell_text(value).strip().lower()
    if not text:
        return None
    for cat in sorted(chart_categories, key=len, reverse=True):
        if not cat or not text.startswith(cat):
            continue
        tail = text[len(cat):]
        if tail[:1].isalnum():
            continue
        tail = tail.lstrip(" -_/|·:,，、").strip()
        if tail:
            return cat, tail
    return None


def _figure_row_filter(rows, candidates, hints):
    """Rows tagged with one of ``hints`` in a figure column, else ``None``."""
    if not hints or not candidates:
        return None
    width = max((len(r) for r in rows), default=0)
    for col in range(width):
        tagged = {i for i in candidates
                  if col < len(rows[i])
                  and (_label_tokens(_cell_text(rows[i][col])) & hints)}
        if len(tagged) >= 2 and len(tagged) < len(candidates):
            return tagged
    return None


def _combined_compare(rows, sheet_name, points, chart_categories, chart_series,
                      use_series, hints, repeat_policy):
    """Candidate for long tables that pack category and series into one column."""
    if not use_series or not chart_categories:
        return None
    width = max((len(r) for r in rows), default=0)
    best = None
    for text_col in range(width):
        entries = []
        for row_idx, row in enumerate(rows):
            if text_col >= len(row):
                continue
            hit = _split_condition(row[text_col], chart_categories)
            if hit:
                entries.append((row_idx, hit[0], hit[1]))
        if len(entries) < 2:
            continue
        if {series for _, _, series in entries} & chart_series == set():
            continue
        keep = _figure_row_filter(rows, {row_idx for row_idx, _, _ in entries}, hints)
        if keep:
            entries = [entry for entry in entries if entry[0] in keep]
        if len({cat for _, cat, _ in entries}) < 2:
            continue
        for value_col in range(width):
            if value_col == text_col:
                continue
            grouped = {}
            for row_idx, cat, series in entries:
                if value_col >= len(rows[row_idx]):
                    continue
                number = _as_number(rows[row_idx][value_col])
                if number is None:
                    continue
                grouped.setdefault((cat, series), []).append(number)
            if not grouped:
                continue
            if repeat_policy == "first":
                mapping = {key: values[0] for key, values in grouped.items()}
            else:
                mapping = {key: sum(values) / len(values) for key, values in grouped.items()}
            hits = _score(mapping, points, True)
            if hits > 0 and (best is None or hits > best[0]):
                best = (hits, mapping, {"sheet": sheet_name, "header_row": None,
                                        "category_column": text_col,
                                        "series_column": text_col,
                                        "value_column": value_col,
                                        "mode": "combined"})
    return best


def _score(mapping, points, use_series):
    hit = 0
    for point in points:
        key = (_norm(point.get("category")), _norm(point.get("series")) if use_series else "")
        if key in mapping:
            hit += 1
    return hit


def _cell_text(value):
    """Return a label string for text cells; numbers and blanks yield ""."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return ""
    return str(value).strip()


def _label_tokens(text):
    """Panel-label tokens found in ``text`` (``{"c"}`` or ``{"c", "1c"}``)."""
    if not text:
        return set()
    raw = str(text).strip()
    tokens = set()
    for num, letter in _LABEL_RE.findall(raw):
        letter = letter.lower()
        tokens.add(letter)
        if num:
            tokens.add(f"{num}{letter}")
    bare = _BARE_LABEL_RE.match(raw)
    if bare:
        tokens.add(bare.group(1).lower())
    return tokens


def _is_generic_label(text):
    """True for replicate counters, scale markers and time-axis headings."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    compact = stripped.replace(" ", "")
    if _GENERIC_RE.match(stripped) or _GENERIC_RE.match(compact):
        return True
    if _SCALE_RE.match(compact):
        return True
    if _TIME_RE.match(stripped):
        return True
    return False


def _panel_blocks(rows, width):
    """Column ranges owned by each panel label found near the top of a sheet.

    ``Fig 1b | Fig 1c | Fig 1d`` spread across one sheet is the usual layout of
    multi-panel supplementary tables; each label opens a block that runs until
    the next label.
    """
    marks = {}
    for row_idx in range(min(10, len(rows))):
        row = rows[row_idx]
        for col in range(min(width, len(row))):
            text = _cell_text(row[col])
            if not text:
                continue
            tokens = _label_tokens(text)
            if not tokens or col in marks:
                continue
            # A bare letter only counts next to a "Fig" marker; otherwise a
            # plain column header such as "Y" would open a bogus block.
            marked = any(ch.isdigit() for token in tokens for ch in token)
            if not marked and not _FIGURE_RE.search(text):
                continue
            marks[col] = {"start": col, "tokens": tokens, "text": text, "row": row_idx}
    ordered = [marks[col] for col in sorted(marks)]
    for index, block in enumerate(ordered):
        block["end"] = ordered[index + 1]["start"] if index + 1 < len(ordered) else width
    return ordered


def _group_label(rows, col, data_start):
    """Nearest non-generic label above the data block for ``col``."""
    for row_idx in range(data_start - 1, max(-1, data_start - 9), -1):
        if row_idx >= len(rows):
            continue
        row = rows[row_idx]
        if col >= len(row):
            continue
        text = _cell_text(row[col])
        if not text or _is_generic_label(text):
            continue
        return text
    return ""


def _series_names(rows, cols, data_start, cat_col=None):
    """(series name, group opener column) per column.

    Unnamed columns keep their own column as the opener so that two unrelated
    blocks are never merged into one series.
    """
    names = {}
    for col in sorted(cols):
        name = _group_label(rows, col, data_start)
        anchor = col
        if not name:
            floor = cat_col if cat_col is not None else -1
            for back in range(col - 1, floor, -1):
                if names.get(back, ("", None))[0]:
                    name = names[back][0]
                    anchor = names[back][1]
                    break
        names[col] = (name, anchor)
    return names


def _category_rows(rows, cat_col):
    """(row_index, normalized_label) for rows that carry a real category."""
    picked = []
    for row_idx, row in enumerate(rows):
        if cat_col >= len(row):
            continue
        cell = row[cat_col]
        key = _norm(cell)
        if not key:
            continue
        text = _cell_text(cell)
        if text and _is_generic_label(text):
            continue
        if text and _label_tokens(text):
            # A panel heading such as "Fig 1d" sits in the same column as the
            # category values; it is a label, not a data row.
            continue
        picked.append((row_idx, key))
    return picked


def _contiguous_rows(data, start_index):
    """Keep the run of rows around ``start_index``; stop at big vertical gaps."""
    picked = []
    previous = None
    for index, (row_idx, key) in enumerate(data):
        if index < start_index:
            continue
        if previous is not None and row_idx - previous > 2:
            break
        picked.append((row_idx, key))
        previous = row_idx
    return picked


def _column_has_numbers(rows, col, data):
    """Numeric check restricted to the rows that belong to this data block."""
    total = 0
    numeric = 0
    for row_idx, _key in data:
        if row_idx >= len(rows):
            continue
        row = rows[row_idx]
        if col >= len(row):
            continue
        cell = row[col]
        if cell is None or (isinstance(cell, str) and not cell.strip()):
            continue
        total += 1
        if _as_number(cell) is not None:
            numeric += 1
    return total > 0 and numeric / total >= 0.6


def _column_clusters(cols):
    clusters = []
    for col in sorted(cols):
        if clusters and col == clusters[-1][-1] + 1:
            clusters[-1].append(col)
        else:
            clusters.append([col])
    return clusters


def _median_rel_error(mapping, points, use_series):
    errors = []
    for point in points:
        image_value = _as_number(point.get("value"))
        if image_value is None:
            continue
        key = (_norm(point.get("category")), _norm(point.get("series")) if use_series else "")
        source = mapping.get(key)
        if source is None and use_series:
            source = mapping.get((key[0], ""))
        if source is None:
            continue
        if abs(source) >= 1e-9:
            errors.append(abs(image_value - source) / abs(source))
        else:
            errors.append(abs(image_value))
    if not errors:
        return float("inf")
    errors.sort()
    mid = len(errors) // 2
    return errors[mid] if len(errors) % 2 else (errors[mid - 1] + errors[mid]) / 2


def _panel_compare(rows, width, points, chart_categories, use_series, repeat_policy, allowed):
    """Header-block aware candidate for tables that stack several panels.

    Unlike the row-header scan above this walks the category column to find the
    real data rows, reads series names upwards from that block (inheriting them
    to the right), and keeps only the column cluster closest to the category
    column so a neighbouring panel cannot leak values in.
    """
    best = None
    for cat_col in range(min(width, MAX_COLS)):
        if allowed and not (allowed[0] <= cat_col < allowed[1]):
            continue
        data_all = _category_rows(rows, cat_col)
        data = [(row_idx, key) for row_idx, key in data_all if key in chart_categories]
        if not data:
            continue
        first = next(i for i, item in enumerate(data_all) if item[0] == data[0][0])
        data_all = _contiguous_rows(data_all, first)
        data = [(row_idx, key) for row_idx, key in data_all if key in chart_categories]
        data_start = data[0][0]
        cols = [
            c for c in range(width)
            if c != cat_col
            and (not allowed or allowed[0] <= c < allowed[1])
            and _column_has_numbers(rows, c, data_all)
        ]
        if not cols:
            continue
        names = _series_names(rows, cols, data_start, cat_col)
        # group -> {(category, series, opener): {column: value}}; a group is one
        # opener column plus the columns it labels, so panels never blend.
        # Every real category row is kept (not just the charted ones) so a chart
        # on a 0/8/12/24 grid can still snap onto a 0/6/12/18 table.
        groups = {}
        for row_idx, key in data_all:
            row = rows[row_idx]
            for col in cols:
                if col >= len(row):
                    continue
                value = _as_number(row[col])
                if value is None:
                    continue
                name, anchor = names.get(col, ("", col))
                groups.setdefault((key, _norm(name), anchor), {}).setdefault(col, value)

        def collapse(pairs):
            """{(category, series): (distance, cluster, values)} keeping the nearest cluster."""
            out = {}
            for (key, series, _anchor), per_col in pairs:
                clusters = _column_clusters(per_col)
                clusters.sort(key=lambda cluster: (abs(cluster[0] - cat_col), cluster[0]))
                chosen = clusters[0]
                distance = min(abs(min(chosen) - cat_col), abs(max(chosen) - cat_col))
                mkey = (key, series)
                current = out.get(mkey)
                if current is None or distance < current[0]:
                    out[mkey] = (distance, chosen, [per_col[col] for col in chosen])
            return out

        def finalize(picked):
            mapping = {}
            used = {}
            for key, (_distance, cluster, values) in picked.items():
                if not use_series:
                    key = (key[0], "")
                mapping[key] = values[0] if repeat_policy == "first" else sum(values) / len(values)
                used[key] = cluster
            return mapping, used

        if use_series:
            candidates = [finalize(collapse(groups.items()))]
        else:
            # A single-series chart cannot say which MOI group it is; try every
            # named group of this block and let the scoring pick the closest.
            by_name = {}
            for (key, series, anchor), per_col in groups.items():
                by_name.setdefault(series, []).append(((key, series, anchor), per_col))
            candidates = [finalize(collapse(items)) for items in by_name.values()]

        for mapping, used in candidates:
            hits = _score(mapping, points, use_series)
            if hits <= 0:
                continue
            wanted = {
                (_norm(p.get("category")), _norm(p.get("series")) if use_series else "")
                for p in points
            }
            touched = [cluster for key, cluster in used.items() if key in wanted]
            meta = {
                "sheet": None,
                "header_row": data_start,
                "category_column": cat_col,
                "series_column": None,
                "value_column": min(touched[0]) if touched else None,
                "mode": "panel",
                "repeat": repeat_policy,
                "value_columns": sorted({col for cluster in touched for col in cluster}),
            }
            score = (hits, -_median_rel_error(mapping, points, use_series))
            if best is None or score > best[0]:
                best = (score, hits, mapping, meta)
    if best is None:
        return None
    _, hits, mapping, meta = best
    return hits, mapping, meta


def _cat_number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _nearest_key(mapping, cat_norm, series_norm, use_series):
    """Nearest source category when the exact one is missing.

    Only snaps within half of the smallest gap between neighbouring source
    categories, so a chart whose time grid differs (8 h vs 6 h) still lines up
    while an unrelated point (72 h against a table ending at 66 h) does not.
    """
    target = _cat_number(cat_norm)
    if target is None:
        return None, None
    cats = {}
    for (cat, series) in mapping:
        if use_series and series != series_norm:
            continue
        value = _cat_number(cat)
        if value is None:
            continue
        cats[cat] = value
    if not cats:
        return None, None
    ordered = sorted(set(cats.values()))
    limit = None
    if len(ordered) > 1:
        gaps = [b - a for a, b in zip(ordered, ordered[1:]) if b > a]
        if gaps:
            limit = min(gaps) / 2.0
    best_cat, best_value = min(cats.items(), key=lambda item: abs(item[1] - target))
    if limit is not None and abs(best_value - target) > limit:
        return None, None
    key = (best_cat, series_norm) if use_series else (best_cat, "")
    return key, best_value


def auto_compare(blob, filename, chart, tolerance=0.05, panel_label="", repeat_policy="mean"):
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

    repeat_policy = "first" if str(repeat_policy or "").lower() == "first" else "mean"
    hints = set()
    for text in (panel_label, chart.get("chart_title"), chart.get("chart_id"),
                 chart.get("title"), chart.get("panel_label")):
        hints |= _label_tokens(text)

    best = None  # (hits, mapping, meta)
    panel_best = None  # (hits, mapping, meta)
    label_locked = False  # user picked a panel and the sheet has that panel label
    for sheet_name, rows in grids:
        sheet_width = min(MAX_COLS, max((len(r) for r in rows), default=0))
        if sheet_width < 2:
            continue
        allowed = None
        if hints:
            blocks = [b for b in _panel_blocks(rows, sheet_width) if b["tokens"] & hints]
            if blocks:
                allowed = (min(b["start"] for b in blocks), max(b["end"] for b in blocks))
                label_locked = True

        combined = _combined_compare(rows, sheet_name, points, chart_categories,
                                     chart_series, use_series, hints, repeat_policy)
        if combined is not None and (best is None or combined[0] >= best[0]):
            best = combined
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
                if hits > 0 and (best is None or hits > best[0]):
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
                        if hits > 0 and (best is None or hits > best[0]):
                            best = (hits, mapping, {"sheet": sheet_name, "header_row": header_idx + 1,
                                                    "category_column": cat_col, "series_column": sc,
                                                    "value_column": vc, "mode": "long"})
            else:
                # Single series: every numeric column maps category->value; keep the best.
                for vc in numeric_cols:
                    mapping = _build_map_wide(cat_col, [vc], header, data_rows, {}, use_series=False)
                    hits = _score(mapping, points, False)
                    if hits > 0 and (best is None or hits > best[0]):
                        best = (hits, mapping, {"sheet": sheet_name, "header_row": header_idx + 1,
                                                "category_column": cat_col, "series_column": None,
                                                "value_column": vc, "mode": "single"})

        candidate = _panel_compare(rows, sheet_width, points, chart_categories,
                                   use_series, repeat_policy, allowed)
        if candidate is not None:
            if candidate[2] is not None:
                candidate[2]["sheet"] = sheet_name
            if (panel_best is None
                    or candidate[0] > panel_best[0]
                    or (candidate[0] == panel_best[0]
                        and _median_rel_error(candidate[1], points, use_series)
                        < _median_rel_error(panel_best[1], points, use_series))):
                panel_best = candidate

    if panel_best is not None:
        if label_locked:
            # The user picked a panel and the sheet carries that panel label:
            # that block wins over the header-scan guess.
            best = panel_best
        elif best is None or panel_best[0] > best[0]:
            best = panel_best
        elif panel_best[0] == best[0] and (
                _median_rel_error(panel_best[1], points, use_series)
                < _median_rel_error(best[1], points, use_series)):
            best = panel_best

    if best is None:
        raise ValueError("无法在源表中定位与图上类别对应的数据列")

    hits, mapping, meta = best
    # Reading error on a chart is bounded by pixel resolution, so a purely
    # relative tolerance is meaningless near the axis origin. Add an absolute
    # floor tied to the value span of the matched source block.
    source_values = [v for v in mapping.values() if isinstance(v, (int, float))]
    span = (max(source_values) - min(source_values)) if source_values else 0.0
    abs_floor = round(ABS_FLOOR_RATIO * span, 6)
    result_rows = []
    matched = within = unread = unpaired = 0
    for point in points:
        category = point.get("category")
        series = point.get("series")
        image_value = _as_number(point.get("value"))
        use_key = use_series and meta["mode"] in ("wide", "long", "panel", "combined")
        key = (_norm(category), _norm(series) if use_key else "")
        source_value = mapping.get(key)
        source_category = category
        snapped = False
        if source_value is None:
            near_key, near_cat = _nearest_key(mapping, key[0], key[1], use_key and use_series)
            if near_key is not None:
                source_value = mapping[near_key]
                source_category = near_cat
                snapped = True
        if source_value is None and not use_key:
            # Fall back to category-only lookup (covers stray series labels).
            source_value = mapping.get((_norm(category), ""))
        absolute_error = relative_error = None
        status = "待确认"
        if image_value is None and source_value is not None:
            status = "图未读出"
            unread += 1
        elif image_value is not None and source_value is None:
            status = "源表无该类"
            unpaired += 1
        elif image_value is not None and source_value is not None:
            matched += 1
            absolute_error = round(image_value - source_value, 6)
            abs_error = abs(absolute_error)
            if abs(source_value) >= 1e-9:
                relative_error = round(abs_error / abs(source_value), 6)
                within_now = relative_error <= tolerance or abs_error <= abs_floor
            else:
                within_now = abs_error <= max(abs_floor, 0.5)
            status = "符合" if within_now else "差异"
            within += int(within_now)
        result_rows.append({
            "category": category, "series": series,
            "image_value": image_value, "source_value": source_value,
            "absolute_error": absolute_error, "relative_error": relative_error,
            "source_category": source_category if snapped else None,
            "status": status,
        })

    return {
        "rows": result_rows,
        "matched": matched,
        "within": within,
        "unread": unread,
        "unpaired": unpaired,
        "total": len(points),
        "tolerance": tolerance,
        "abs_floor": abs_floor,
        "mapping": {k: v for k, v in meta.items()},
        "accuracy": (within / matched) if matched else None,
        "note": "确定性对齐：按类别（多系列再按系列）标签匹配源表数值；容差为相对误差，"
                "并以源表数值量程的固定比例作为绝对误差下界（贴近坐标轴的小数值不按纯相对误差判定）；"
                "类别缺失时按最近的源表类别近似匹配（不超过源表最小间隔的一半）。",
    }
