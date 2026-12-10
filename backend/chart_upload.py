"""Chart upload analysis with strict image/source separation.

Visual chart readings are obtained from the configured VLM using only chart-image
bytes. Python inspects workbook structure, extracts source values with provenance,
aligns explicit category/series labels, and applies the configured numeric tolerance.
Ambiguous mappings and unreadable values remain review items; Excel answers never
flow back into the visual chart-reading prompt.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
from decimal import Decimal, InvalidOperation
from collections import Counter, defaultdict

import numpy as np
from PIL import Image
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from . import bar_fill, bar_tolerance, rasterread
from .chart_diagnostics import diagnose

REL5 = 0.05
NEAR_ZERO = 1.0
ABS5 = 0.05
MEAN_WORDS = ("mean", "average", "avg", "均值", "平均")
UNIT_WORDS = ("%", "percent", "degs", "count", "unit", "cells", "genes", "fold", "ratio", "log", "倍", "个", "率")


class ChartUploadError(ValueError):
    pass


class ChartImageDecodeError(ChartUploadError):
    """The uploaded bytes cannot be decoded as a supported chart image."""


def _norm(text):
    """Strict normalization: lowercase alphanumeric/CJK only; numeric allowed."""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", str(text or "").lower())


def _has_ratio_evidence(text):
    """Auditable ratio marker: ratio as a token (underscore is a delimiter)."""
    return bool(re.search(r"(?<![a-z])ratio(?![a-z])", str(text or "").casefold()))


def _has_percent_evidence(text):
    return bool(re.search(r"%|percent(?:age)?|百分(?:比|数)?|百分之", str(text or "").casefold()))


def _has_proportion_evidence(text):
    return bool(re.search(r"\bproportions?\b|占比|比例", str(text or "").casefold()))


def _normalized_chart_unit(unit, axis_title):
    """Normalize only explicit axis semantics; never infer general units."""
    raw = str(unit or "").strip()
    title = str(axis_title).strip()
    for pattern, canonical, aliases in (
        (r"(?:normalized|normalised) enrichment score|NES", "NES", {"nes", "score"}),
        (r".*\brelative to (?:the )?control\b.*", "fold", {"fold","fold change","dimensionless"}),
        (r"N|count|number", "count", {"count","counts","n"}),
        (r"expected density factor", "density factor", {"density factor","dimensionless"}),
        (r"variance .* explained by .*signature", "R²", {"r²","r2","dimensionless"}),
    ):
        if re.fullmatch(pattern, title, re.I) and (not raw or raw.casefold() in aliases):
            return canonical
    if re.fullmatch(r"\s*(?:#\s*|number of\s+)colou?rs\s*",str(axis_title),re.I) and raw.lower() in ("","colors","colours","count"):
        return "colors"
    if (re.search(r"\b(?:number of genes|gene count)\b|基因数", str(axis_title), re.I)
            and raw.casefold() in {"", "gene", "genes", "count", "基因"}):
        return "genes"
    if re.search(r"\b(?:number of cells|cell count)\b", str(axis_title), re.I) and raw.casefold() in {"","cells","cell","count"}:
        return "cells"
    if _has_ratio_evidence(axis_title) and (not raw or bar_tolerance.unit_key(raw) == "ratio"):
        return "ratio"
    if _has_percent_evidence(axis_title) and (not raw or bar_tolerance.unit_key(raw) == "%"):
        return "%"
    if _has_proportion_evidence(axis_title) and (
            not raw or raw.casefold() in {"proportion", "占比", "比例", "unitless", "dimensionless", "无量纲"}):
        return "proportion"
    return raw


def _numeric_category_key(value):
    """Canonicalize a numeric x-axis label without float precision loss."""
    try:
        number = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number.normalize()


def _label_match(text, label):
    """STRICT equality of normalized labels. No substring (Control != TreatedControl)."""
    a, b = bar_tolerance.label_key(text), bar_tolerance.label_key(label)
    return bool(a) and bool(b) and a == b


def _ocr_boxes(arr):
    from .ocr_engine import recognize
    results = recognize(arr[:, :, ::-1])
    results = results[0] if isinstance(results, tuple) else results
    out = []
    for points, text, conf in results or []:
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
        out.append({
            "text": str(text).strip(),
            "cx": (min(xs) + max(xs)) / 2.0, "cy": (min(ys) + max(ys)) / 2.0,
            "x0": min(xs), "x1": max(xs), "y0": min(ys), "y1": max(ys),
            "conf": float(conf),
        })
    return out


def _color_distance(a, b):
    return sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)) ** 0.5


def _legend_series(arr, result, boxes):
    """Read series names from legend swatch colors in the IMAGE only.

    Returns (series_labels, reason).  A legend is usable only when we see >= 2
    distinct bar fills and exactly one legend swatch per color with a text label.
    If no reliable legend is found, series stays unknown (never from Excel).
    """
    bars = result["bars"]
    fills = [tuple(b.get("fill_rgb") or ()) for b in bars]
    uniq = []
    for f in fills:
        if not any(_color_distance(f, u) < 0.12 for u in uniq):
            uniq.append(f)
    if len(uniq) < 2:
        return None, "图中只有一个填充色，系列未知"
    # Legend area: right/top of the plot, labels right of small colour chips.
    frame = result.get("frame") or {}
    candidates = []
    for bx in boxes:
        if bx["conf"] < 0.45 or not _norm(bx["text"]):
            continue
        if bx["cx"] < frame.get("right", arr.shape[1]) - 40:
            continue
        # sample the pixel just left of the text (legend swatch)
        sx = int(max(0, bx["x0"] - 12))
        sy = int(max(0, bx["cy"]))
        if sy >= arr.shape[0] or sx >= arr.shape[1]:
            continue
        rgb = tuple(float(v) / 255.0 for v in arr[sy, sx])
        match = next((u for u in uniq if _color_distance(rgb, u) < 0.22), None)
        if match is not None:
            candidates.append((uniq.index(match), bx["text"], bx["cx"]))
    series = []
    for i in range(len(uniq)):
        hits = [c for c in candidates if c[0] == i]
        if len(hits) != 1:
            return None, "图例颜色与文字不能一一对应（%d 色）" % len(uniq)
        series.append(hits[0][1])
    return series, None


def _bar_labels(arr, result, boxes):
    """Assign an x-axis category label to each bar (image evidence only)."""
    frame = result["frame"] or {}
    baseline = float(frame.get("bottom", arr.shape[0] - 1))
    ceiling = float(frame.get("top", 0))
    band = [b for b in boxes
            if baseline - 2 <= b["cy"] <= baseline + 70
            and b["conf"] >= 0.45 and _norm(b["text"])
            and not str(b["text"]).replace(".", "").isdigit()]
    labels = []
    for bar in result["bars"]:
        cx = (float(bar["rect"][0]) + float(bar["rect"][2])) / 2.0
        half = max(12.0, (float(bar["rect"][2]) - float(bar["rect"][0])) / 2.0)
        near = [b for b in band if abs(b["cx"] - cx) <= max(140.0, 6 * half)]
        labels.append(near[0]["text"] if len(near) == 1 else None)
    if any(l is None for l in labels) and len(band) == len(result["bars"]):
        labels = [b["text"] for b in sorted(band, key=lambda b: b["cx"])]
    return labels, _axis_unit(boxes, ceiling)


def _axis_unit(boxes, ceiling):
    """Find an actual axis/unit text from the image; None means evidence lacking."""
    for b in boxes:
        text = b["text"]
        if b["y1"] < ceiling + 60 and any(w in text.lower() for w in UNIT_WORDS):
            return text
        if re.fullmatch(r"[\(\（][^\)\）]{1,30}[\)\）]", text):
            return text
    return None


def read_chart(image_bytes):
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            im.load()
            arr = np.asarray(im.convert("RGB"))
    except (OSError, ValueError) as exc:
        raise ChartImageDecodeError(
            "图像文件损坏或格式不受支持，请上传有效 PNG/JPEG") from exc
    result = rasterread.read_bars(arr, use_ocr=True, max_bars=40)
    if not result.get("ok"):
        reason = str(result.get("reason") or "未知原因")
        if reason == "axis_not_calibrated":
            raise ChartUploadError(
                "读图失败（待复核）：无法标定纵轴刻度（axis_not_calibrated）；"
                "请确认所选子图包含清晰的纵轴刻度。")
        raise ChartUploadError("读图失败（待复核）：%s" % reason)
    bar_fill.refine_tops(arr, result)
    boxes = _ocr_boxes(arr)
    labels, unit = _bar_labels(arr, result, boxes)
    if len(result["bars"]) > 20:
        raise ChartUploadError("疑似复合图（%d 根柱），请上传单张柱图或已裁子图" % len(result["bars"]))
    series, series_reason = _legend_series(arr, result, boxes)
    return result, labels, unit, series, series_reason


# --------------------------------------------------------------------------- #
# source tables
# --------------------------------------------------------------------------- #

def read_tables(xlsx_bytes):
    from .workbook_candidates import MAX_COLS, MAX_ROWS, MAX_SHEET_CELLS, sheet_dimensions

    wb = load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    tables = []
    try:
        for ws in wb.worksheets:
            row_count, column_count = sheet_dimensions(ws)
            if row_count > MAX_ROWS or column_count > MAX_COLS or row_count * column_count > MAX_SHEET_CELLS:
                continue
            rows = [["" if v is None else str(v).strip() for v in values]
                    for values in ws.iter_rows(values_only=True)]
            if rows:
                tables.append({"sheet": ws.title, "rows": rows})
    finally:
        wb.close()
    if not tables:
        raise ChartUploadError("源表没有可读取的工作表")
    return tables


def _header_index(rows):
    best = None
    for i, row in enumerate(rows[:30]):
        texts = sum(1 for c in row if c and not re.fullmatch(r"[-+]?[\d.,%]+", str(c)))
        nums = sum(1 for rr in rows[i + 1:i + 6] for c in rr
                   if isinstance(c, (int, float)) or re.fullmatch(r"[-+]?\d+(?:\.\d+)?", str(c) or ""))
        score = texts * 2 + min(nums, 8)
        if texts >= 2 and (best is None or score > best[0]):
            best = (score, i)
    return best[1] if best else None


def _num(value):
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or "").replace(",", "").replace("%", "").strip()
    return float(s) if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s) else None


def _unit_from_source(header, rows, hi):
    """Collect explicit unit text from header or a row labelled unit/单位."""
    parts = [h for h in header if h and _norm(h) not in ("unit", "units", "单位")
             and any(w in h.lower() for w in UNIT_WORDS)]
    for row in rows[hi + 1:hi + 4]:
        if row and _norm(row[0]) in ("unit", "units", "单位"):
            parts.extend(c for c in row[1:] if c)
    return " ".join(dict.fromkeys(parts)) or None


def _unit_conflict(img_unit, src_unit):
    """Require exact normalized unit agreement; conversions are not inferred."""
    if not img_unit or not src_unit:
        return None  # evidence lacking is reported separately
    if bar_tolerance.unit_key(img_unit) != bar_tolerance.unit_key(src_unit):
        return "单位不一致（未执行单位换算）：图=%s；源表=%s" % (img_unit, src_unit)
    return None


def _cellref(col, row):
    return "%s%d" % (get_column_letter(col + 1), row + 1)


def _candidates(tables, category, series, img_unit, used_cells):
    """Return candidates [(value, evidence, reason)] from text evidence only.

    ``series`` comes from image legend only; if None, wide tables with multiple
    series rows remain ambiguous and long tables with multiple rows/mean stay review.
    """
    out = []
    for table in tables:
        sheet, rows = table["sheet"], table["rows"]
        hi = _header_index(rows)
        if hi is None:
            continue
        header = rows[hi]
        src_unit = _unit_from_source(header, rows, hi)
        unit_reason = _unit_conflict(img_unit, src_unit)
        if not img_unit or not src_unit:
            evidence_gap = "单位证据不足（图=%s；源表=%s）" % (img_unit or "未识别", src_unit or "未标注")
        else:
            evidence_gap = None
        common = {"sheet": sheet, "header": " | ".join(x for x in header if x),
                  "source_unit": src_unit, "image_unit": img_unit}

        def emit(value, cells, rule, cat_text, ser_text, allow_multi=False):
            refs = [_cellref(c, r) for c, r in cells]
            if any(ref in used_cells for ref in refs):
                out.append((None, common, "源表单元格 %s 已被另一根柱使用，拒绝复用" % ",".join(refs)))
                return
            if unit_reason:
                out.append((None, common, unit_reason))
                return
            if evidence_gap:
                out.append((None, common, evidence_gap))
                return
            out.append((value, {**common,
                                "cell": refs[0] if len(refs) == 1 else "、".join(refs),
                                "range": refs[0] if len(refs) == 1 else "%s..%s" % (refs[0], refs[-1]),
                                "cells": refs,
                                "matched_category": cat_text,
                                "matched_series": ser_text or "未知（图中系列未识别）",
                                "rule": rule}, None))

        # ---- wide table: category header + series row ----
        cat_cols = [j for j, h in enumerate(header) if j > 0 and _label_match(h, category)]
        for j in cat_cols:
            hits = []
            for ri in range(hi + 1, len(rows)):
                row = rows[ri]
                v = _num(row[j]) if j < len(row) else None
                if v is not None:
                    hits.append((ri, j, v, row[0] if row else ""))
            if series is not None:
                hits = [h for h in hits if _label_match(h[3], series)]
            if len(hits) == 1:
                ri, cj, v, row_label = hits[0]
                emit(v, [(cj, ri)], "宽表直接取值：列头=类别，行头=系列（系列来自图例）",
                     header[cj], series or row_label)
            elif len(hits) > 1:
                out.append((None, common,
                            "同一类别命中 %d 个源表候选且系列证据不足，不做强匹配" % len(hits)))

        # ---- long table: category column + explicit value/mean column ----
        cat_j = next((j for j, h in enumerate(header)
                      if any(_label_match(h, w) for w in ("category", "类别", "group", "分组"))), None)
        val_js = [j for j, h in enumerate(header)
                  if any(_label_match(h, w) for w in ("value", "数值", "mean", "均值", "average"))
                  or h.lower().strip() in ("count", "counts")]
        explicit = [j for j in val_js if any(w in header[j].lower() for w in MEAN_WORDS)]
        if explicit:
            val_js = explicit
        if cat_j is not None and val_js:
            grouped = defaultdict(list)
            ser_j = next((j for j, h in enumerate(header)
                          if any(_label_match(h, w) for w in ("series", "系列", "legend", "组"))), None)
            for ri in range(hi + 1, len(rows)):
                row = rows[ri]
                if cat_j >= len(row) or not _label_match(row[cat_j], category):
                    continue
                if ser_j is not None and series is not None and (
                        ser_j >= len(row) or not _label_match(row[ser_j], series)):
                    continue
                for vj in val_js:
                    v = _num(row[vj]) if vj < len(row) else None
                    if v is not None:
                        grouped[vj].append((ri, vj, v))
            if len(grouped) > 1:
                out.append((None, common, "多个候选数值列（%s），口径不明" %
                            ", ".join(header[j] for j in grouped)))
            for vj, cells in grouped.items():
                col = header[vj]
                if len(cells) == 1:
                    ri, _, v = cells[0]
                    emit(v, [(vj, ri)], "长表单行直接取值（%s）" % col, category, series)
                elif any(w in col.lower() for w in MEAN_WORDS):
                    # Multiple mean rows: NEVER auto-average; require image series.
                    if series is None:
                        out.append((None, common, "同类别 %d 行 mean 值但图中系列未识别，不做强匹配" % len(cells)))
                    else:
                        # with series annotation each row must be one series; find exact
                        out.append((None, common, "多个 mean 行需逐系列核对；实际单元格：%s" %
                                    ", ".join(_cellref(c, r) for r, c, _ in cells)))
                else:
                    out.append((None, common, "同类别 %d 行但列 %s 不是明确均值口径，不做强匹配" %
                                (len(cells), col)))
    return out


def analyze(image_bytes, xlsx_bytes=None):
    result, labels, img_unit, series_labels, series_reason = read_chart(image_bytes)
    tables = read_tables(xlsx_bytes) if xlsx_bytes is not None else []
    records = []
    used = set()
    for bar, label in zip(result["bars"], labels):
        color = tuple(bar.get("fill_rgb") or ())
        uniq_colors = []
        for bb in result["bars"]:
            fc = tuple(bb.get("fill_rgb") or ())
            if not any(_color_distance(fc, u) < 0.12 for u in uniq_colors):
                uniq_colors.append(fc)
        ci = next((i for i, u in enumerate(uniq_colors) if _color_distance(color, u) < 0.12), 0)
        bar_series = series_labels[ci] if series_labels and ci < len(series_labels) else None
        rec = {
            "index": bar["index"], "category": label or "未知（横轴标签未识别）",
            "series": bar_series or "未知（图例未识别）",
            "chart_value": round(float(bar["value"]), 4),
            "rect": bar["rect"], "top_y": bar["rect"][1],
            "source": None, "absolute_error": None, "relative_error": None,
            "status": "review", "reason": None, "within_5_percent": None,
        }
        if xlsx_bytes is None:
            rec["reason"] = "未上传 Excel，当前仅从图片读取柱值"
        elif not label:
            rec["reason"] = "横轴类别标签未能从图片读出，禁止按数值猜测映射"
        elif series_labels is None and len(uniq_colors) > 1:
            rec["reason"] = series_reason or "多个系列但图例无法识别，不从 Excel 推断系列"
        else:
            cands = _candidates(tables, label, bar_series, img_unit, used)
            usable = [c for c in cands if c[0] is not None]
            rejected = [c for c in cands if c[0] is None]
            if len(usable) == 1 and not rejected:
                src_value, ev, _ = usable[0]
                used.update(ev.get("cells") or [])
                rec["source"] = {"value": round(src_value, 4), **ev}
                abs_err = abs(float(bar["value"]) - src_value)
                rel = abs_err / abs(src_value) if abs(src_value) > 1e-12 else math.inf
                rec["absolute_error"] = round(abs_err, 4)
                rec["relative_error"] = None if math.isinf(rel) else round(rel, 6)
                rec["within_5_percent"] = bar_tolerance.within_limit(abs_err, ABS5 if abs(src_value) < NEAR_ZERO else abs(src_value) * REL5)
                rec["status"] = "matched"
            elif rejected:
                rec["reason"] = "；".join(dict.fromkeys(c[2] for c in rejected if c[2]))
            else:
                rec["reason"] = "无文本证据匹配的源表项（候选 %d 个）" % len(cands)
        records.append(rec)
    scored = [r for r in records if r["within_5_percent"] is not None]
    hits = sum(1 for r in scored if r["within_5_percent"])
    return {
        "bars": records,
        "chart": {"method": result.get("method"), "uncertainty": result.get("uncertainty"),
                  "axis": result.get("axis"), "ocr_used": result.get("ocr_used"),
                  "image_unit": img_unit, "legend_series": series_labels,
                  "legend_reason": series_reason},
        "metric": {
            "name": "已匹配目标的 ±5% 读数一致率",
            "numerator": hits, "denominator": len(scored),
            "value": (hits / len(scored)) if scored else None,
            "display": ("%d/%d (%.1f%%)" % (hits, len(scored), 100 * hits / len(scored))) if scored else "n/a（无标准值）",
            "note": "仅统计有文本证据匹配并有源表值的柱；未匹配/待复核不进分母。这是读数一致率，不是盲测准确率。近零阈值 0.05。",
        },
        "scope_note": "仅支持单张普通线性竖柱图；复合图、堆叠柱、系列或单位证据不足一律待复核。禁止按数值接近度选映射。",
    }


def analyze_batch(pairs):
    """Batch: pairs of (image, xlsx, label, expected?).

    ``expected`` is INDEPENDENT annotation: list of dicts with keys
    ``category`` (exact), optional ``series`` (exact from image legend),
    ``sheet``, ``cell`` (exact source location) and ``value``.  A match is
    counted only when category AND series AND source sheet/cell AND value all
    agree. A legacy (category, value) pair is accepted but scored only as a
    READING check (labelled accordingly), never as full mapping accuracy.
    """
    rows = []
    for idx, item in enumerate(pairs):
        image_bytes, xlsx_bytes = item[0], item[1]
        label = item[2] if len(item) > 2 else str(idx)
        expected = item[3] if len(item) > 3 else None
        try:
            result = analyze(image_bytes, xlsx_bytes)
            result["label"] = label
        except ChartUploadError as exc:
            result = {"label": label, "error": str(exc), "bars": [],
                      "metric": {"numerator": 0, "denominator": 0, "value": None}}
        if expected is not None:
            by_key = {(r["category"], r["series"]): r for r in result.get("bars", [])}
            correct = reading_correct = 0
            full = reading_den = 0
            for exp in expected:
                if isinstance(exp, (list, tuple)):  # legacy (cat, value)
                    reading_den += 1
                    matches = [r for r in result.get("bars", [])
                               if r["category"] == exp[0] and r["status"] == "matched"]
                    if len(matches) == 1:
                        want = float(exp[1]); got = float(matches[0]["chart_value"])
                        if (abs(want - got) <= ABS5 if abs(want) < NEAR_ZERO
                                else abs(want - got) / abs(want) <= REL5):
                            reading_correct += 1
                    continue
                full += 1
                key = (exp.get("category"), exp.get("series", "未知（图例未识别）"))
                r = by_key.get(key)
                if not r or r["status"] != "matched":
                    continue
                src = r.get("source") or {}
                if src.get("sheet") != exp.get("sheet") or src.get("cell") != exp.get("cell"):
                    continue  # numeric equality with wrong source cell is a wrong match
                want = float(exp["value"])
                if abs(want - float(r["chart_value"])) <= ABS5 or (
                        abs(want) >= NEAR_ZERO and abs(want - float(r["chart_value"])) / abs(want) <= REL5):
                    correct += 1
            result["blind"] = {
                "correct": correct, "denominator": full,
                "value": (correct / full) if full else None,
                "name": "独立标注盲测准确率（类别+系列+源表位置+数值）",
            }
            if reading_den:
                result["reading_check"] = {
                    "correct": reading_correct, "denominator": reading_den,
                    "value": reading_correct / reading_den,
                    "name": "旧式 (类别,值) 标注的读数一致率（不含映射位置验证）",
                }
        rows.append(result)
    mnum = sum((r.get("metric") or {}).get("numerator", 0) or 0 for r in rows)
    mden = sum((r.get("metric") or {}).get("denominator", 0) or 0 for r in rows)
    bok = sum((r.get("blind") or {}).get("correct", 0) or 0 for r in rows)
    bden = sum((r.get("blind") or {}).get("denominator", 0) or 0 for r in rows)
    return {
        "images": rows,
        "matched_reading_consistency": {
            "numerator": mnum, "denominator": mden,
            "value": (mnum / mden) if mden else None,
            "meaning": "已匹配柱的 ±5% 读数一致率；不是盲测准确率",
        },
        "blind_accuracy": {
            "correct": bok, "denominator": bden,
            "value": (bok / bden) if bden else None,
            "meaning": "独立标注的类别+系列+源表位置+数值全对才算命中；漏读/配错/待复核计失败",
        },
        "errors": [r["error"] for r in rows if r.get("error")],
    }


def to_csv(payload):
    lines = ["index,category,series,chart_value,source_sheet,source_cell,source_value,absolute_error,relative_error,status,reason,within_5_percent"]
    for r in payload["bars"]:
        src = r.get("source") or {}
        def cell(v):
            return "" if v is None or v == "" else ('"%s"' % str(v).replace('"', '""'))
        lines.append(",".join(cell(x) for x in [
            r["index"], r["category"], r["series"], r["chart_value"],
            src.get("sheet"), src.get("cell"), src.get("value"),
            r["absolute_error"], r["relative_error"], r["status"], r["reason"],
            "" if r["within_5_percent"] is None else ("1" if r["within_5_percent"] else "0"),
        ]))
    return "\n".join(lines) + "\n"


def _chart_rows(result, labels, series_labels):
    bars = result["bars"]
    colors = []
    for bar in bars:
        color = tuple(bar.get("fill_rgb") or ())
        if not any(_color_distance(color, old) < 0.12 for old in colors):
            colors.append(color)
    rows = []
    for i, bar in enumerate(bars):
        color = tuple(bar.get("fill_rgb") or ())
        color_index = next((j for j, old in enumerate(colors)
                           if _color_distance(color, old) < 0.12), 0)
        rows.append({
            "index": i,
            "category": labels[i] if i < len(labels) and labels[i] else "",
            "series": (series_labels[color_index]
                       if series_labels and color_index < len(series_labels) else ""),
            "chart_value": round(float(bar["value"]), 4),
            "rect": bar.get("rect"),
            "status": "read" if i < len(labels) and labels[i] else "review",
            "reason": "" if i < len(labels) and labels[i] else "横轴类别未能可靠识别",
        })
    return rows


def _candidate_preview(blob, candidate, sheets):
    from .workbook_candidates import extract_standard_rows
    _, rows, complete = extract_standard_rows(blob, candidate, sheets)
    return {"candidate": candidate, "preview_rows": rows[:8],
            "range_complete": complete,
            "range_note": "已由 Python 从原工作簿读取；公式缓存缺失/空值会保留为待复核"}


def _single_series_alignment_evidence(chart_rows, standard_rows, candidate, key_text=bar_tolerance.label_key):
    """Return auditable evidence for a structural one-series fallback, else None."""
    if not chart_rows or not standard_rows:
        return None
    if any(row.get("series") != "单系列" for row in chart_rows):
        return None
    chart_categories = [key_text(row.get("category")) for row in chart_rows]
    if (not all(chart_categories)
            or not all(key_text(row.get("category")) for row in standard_rows)):
        return None

    source_series = {key_text(row.get("series")) for row in standard_rows}
    if candidate.get("groups"):
        if not source_series <= {"", "单系列"} or candidate.get("series_aliases"):
            return None
        structure = "聚合候选无多系列（单系列结构）"
    elif candidate.get("series_col"):
        if len(source_series) != 1 or "" in source_series:
            return None
        structure = "series_col=%s，范围内唯一系列=%s" % (
            candidate["series_col"], next(iter(source_series)))
    elif candidate.get("value_cols"):
        if len(candidate["value_cols"]) != 1 or len(source_series - {""}) > 1:
            return None
        structure = "value_cols 仅含一列（%s）" % candidate["value_cols"][0]
    else:
        if source_series != {""}:
            return None
        structure = "标准候选无 series_col/value_cols（单值列结构）"
    return {
        "basis": "single_series_structure",
        "evidence": "图像模型明确标记单系列；%s；按类别分别检查两侧键的唯一性" % structure,
    }


def _reading_tolerance(chart, source, relative=0.05):
    axis = chart.get("axis") or {}
    dimension = axis.get("image_height") or chart.get("image_height")
    method = chart.get("value_source")
    if chart.get("chart_type") not in {"bar", "grouped_bar"} or not dimension:
        return bar_tolerance.tolerance(source, "legacy", relative=relative)
    if method == "printed":
        return bar_tolerance.tolerance(source, method, relative=relative)
    if method != "estimated" or not axis.get("ticks") or axis.get("scale") != "linear":
        return bar_tolerance.tolerance(source, "legacy", relative=relative)
    if axis.get("value_axis") == "x":
        dimension = axis.get("image_width") or chart.get("image_width")
    if not dimension:
        return bar_tolerance.tolerance(source, "legacy", relative=relative)
    calibration = bar_tolerance.linear_scale(
        (t["coordinate"] * dimension, t["value"]) for t in axis["ticks"])
    return bar_tolerance.tolerance(source, method, calibration, relative=relative)


def _combined_bar_index(chart_rows, source_keys):
    """Choose one concatenation order for the whole source column; keep collisions visible."""
    source_labels = {category for category, _ in source_keys}
    if (not source_labels or "" in source_labels or len(source_labels) != len(source_keys)
            or any(series for _, series in source_keys)):
        return {}
    for row in chart_rows:
        if (row.get("chart_type") not in {"bar", "grouped_bar"}
                or bar_tolerance.label_key(row.get("category")) in {"", "未知", "unknown"}
                or bar_tolerance.label_key(row.get("series")) in {"", "未知", "unknown", "单系列"}):
            return {}
    for first, second in (("category", "series"), ("series", "category")):
        index = defaultdict(list)
        for row in chart_rows:
            combined = bar_tolerance.label_key(f"{row[first]} {row[second]}")
            index[combined].append(row)
        if not source_labels.isdisjoint(index):
            return index
    return {}


def _missing_excel_measure(row):
    return (row.get("status") == "review" and row.get("value") is None
            and bool(row.get("source_sheet") and row.get("source_cell") and row.get("category_cell"))
            and row.get("reason") in {"数值为空", "公式没有缓存结果，未补值",
                                      "数值单元格不是可读数字（可能为标题/注释）"})


def _compare_rows(chart_rows, standard_rows, candidate, range_complete,
                  review_reason=None, selection_source="AI唯一候选", relative_tolerance=0.05):
    # Declarative rules have already mapped both labels. Preserve signs such as CyA + / CyA -.
    declared = bool(candidate.get("groups") or candidate.get("category_aliases") or candidate.get("series_aliases"))
    ready = [r for r in standard_rows if r["status"] == "ready"]
    # A missing measurement does not erase a verified Excel row label. Include
    # it in key uniqueness checks, but never in the numeric agreement score.
    bar_chart = any(r.get("chart_type") in {"bar", "grouped_bar", "stacked_bar"} for r in chart_rows)
    missing_cells = {id(r) for r in standard_rows if _missing_excel_measure(r)} if bar_chart else set()
    key_rows = [r for r in standard_rows if r["status"] == "ready" or id(r) in missing_cells]
    key_text = (lambda label: str(label or "").strip()) if declared else bar_tolerance.label_key
    keys = [(key_text(r["category"]), key_text(r["series"])) for r in key_rows]
    combined_index = {}
    if not declared and not candidate.get("series_col") and not candidate.get("value_cols"):
        combined_index = _combined_bar_index(chart_rows, keys)
    key_counts = Counter(keys)
    unique_keys = all(count == 1 for count in key_counts.values())
    source_series = list(dict.fromkeys(r["series"] for r in key_rows))
    chart_series = list(dict.fromkeys(
        r["series"] for r in chart_rows
        if r.get("series") and r.get("series") not in ("未知", "单系列")))
    # Unknown series cannot be assigned to multiple explicit source series.
    series_ambiguous = bool((candidate.get("series_col") or candidate.get("value_cols"))
                            and len(source_series) > 1 and not chart_series)
    single_series_evidence = None
    if not candidate.get("series_aliases"):
        single_series_evidence = _single_series_alignment_evidence(chart_rows, standard_rows, candidate, key_text)
    single_category_counts = Counter(category for category, _ in keys) if single_series_evidence else {}
    chart_index = {}
    scatter_numeric_index = {}
    single_series_index = {}
    scatter_single_series_index = {}
    numeric_source_keys = [
        (_numeric_category_key(r["category"]), key_text(r["series"]))
        for r in ready if _numeric_category_key(r["category"]) is not None
    ]
    numeric_source_key_counts = Counter(numeric_source_keys)
    for chart_row in chart_rows:
        if (chart_row.get("category") and chart_row["category"] != "未知"
                and chart_row.get("series") and chart_row["series"] != "未知"):
            cat_key, series_key = key_text(chart_row["category"]), key_text(chart_row["series"])
            if chart_row["series"] != "单系列":
                chart_index.setdefault((cat_key, series_key), []).append(chart_row)
            if single_series_evidence:
                single_series_index.setdefault(cat_key, []).append(chart_row)
            if chart_row.get("chart_type") == "scatter":
                numeric_category = _numeric_category_key(chart_row["category"])
                if numeric_category is not None:
                    if chart_row["series"] != "单系列":
                        scatter_numeric_index.setdefault((numeric_category, series_key), []).append(chart_row)
                    if single_series_evidence:
                        scatter_single_series_index.setdefault(numeric_category, []).append(chart_row)
    comparison = []
    mapped_chart_ids = set()
    hits = 0
    matched = 0
    metric_complete = bool(range_complete and ready and len(ready) == len(standard_rows) and unique_keys)
    unit = candidate.get("unit")
    for src in standard_rows:
        row = {**src, "chart_value": None, "absolute_error": None,
               "relative_error": None, "comparison_status": "review",
               "comparison_reason": src.get("reason") or "",
               "chart_series_original": None, "series_match_basis": None,
               "series_match_evidence": None}
        if src["status"] == "ready" or id(src) in missing_cells:
            source_key = (key_text(src["category"]), key_text(src["series"]))
            if key_counts.get(source_key, 0) > 1 or single_category_counts.get(source_key[0], 0) > 1:
                metric_complete = False
                row["comparison_status"] = "review"
                row["comparison_reason"] = "标准表类别/系列键重复，无法唯一对齐"
                comparison.append(row)
                continue
            is_scatter = any(r.get("chart_type") == "scatter" for r in chart_rows)
            numeric_category = _numeric_category_key(src["category"]) if is_scatter else None
            numeric_key = ((numeric_category, key_text(src["series"]))
                           if numeric_category is not None else None)
            if numeric_key is not None and numeric_source_key_counts.get(numeric_key, 0) > 1:
                row["comparison_reason"] = "散点图数值 x 类别重复，无法唯一对齐"
                comparison.append(row)
                continue
            matches = chart_index.get(source_key, [])
            series_match_basis = "declared_labels" if declared else "exact_category_series"
            series_match_evidence = "按显式规则核对图标签与源标签" if declared else "类别与模型原始系列标签分别按规范化全等匹配"
            if not matches and numeric_key is not None:
                matches = scatter_numeric_index.get(numeric_key, [])
            if not matches and single_series_evidence:
                matches = single_series_index.get(key_text(src["category"]), [])
                if not matches and numeric_category is not None:
                    matches = scatter_single_series_index.get(numeric_category, [])
                if matches:
                    series_match_basis = single_series_evidence["basis"]
                    series_match_evidence = single_series_evidence["evidence"]
            if not matches and source_key[0] in combined_index:
                matches = combined_index[source_key[0]]
                series_match_basis = "combined_category_series"
                series_match_evidence = "源表未单独分系列列，按图上类别与系列拼接后的规范化标签严格 1 对 1 对齐（保留 +/- 等语义符号）"
            if len(matches) == 1:
                chart = matches[0]
                mapped_chart_ids.add(id(chart))
                row["chart_id"] = chart.get("chart_id")
                row["chart_category"] = chart.get("category")
                row["chart_series"] = chart.get("series")
                row["chart_series_original"] = chart.get("series")
                row["series_match_basis"] = series_match_basis
                row["series_match_evidence"] = series_match_evidence
                row["chart_value"] = chart.get("chart_value")
                row["chart_value_source"] = chart.get("value_source")
                row["tick_extrapolated"] = bool(chart.get("tick_extrapolated"))
                row["chart_unit"] = chart.get("unit")
                row["chart_confidence"] = chart.get("confidence")
                row["confidence_level"] = chart.get("confidence_level")
                row["chart_position"] = chart.get("position")
                if chart.get("category_anchor"):
                    row["chart_category_anchor"] = chart["category_anchor"]
                row["chart_axis"] = chart.get("axis")
                row["chart_read_status"] = chart.get("status")
                row["chart_read_reason"] = chart.get("reason")
                if id(src) in missing_cells:
                    metric_complete = False
                    row["comparison_reason"] = src["reason"]
                elif chart.get("status") != "recognized" or chart.get("chart_value") is None:
                    metric_complete = False
                    row["comparison_status"] = "review"
                    row["comparison_reason"] = chart.get("reason") or "图读值或标签待复核，暂不计入一致率"
                elif candidate.get("semantic_review"):
                    metric_complete = False
                    row["comparison_reason"] = candidate["semantic_review"]
                elif src["value"] is None:
                    metric_complete = False
                    row["comparison_reason"] = "已定位源表行，尚无唯一可比较的标准值"
                else:
                    chart_unit = chart.get("unit")
                    source_unit = src.get("unit") or unit
                    axis_title = chart.get("value_axis_title") or "未知"
                    headers = candidate.get("headers") or {}
                    value_headers = headers.get("value_columns") or {}
                    source_header = headers.get("value") or ""
                    source_cell = str(src.get("source_cell") or "")
                    cell_match = re.match(r"^([A-Z]{1,3})\d+$", source_cell.upper())
                    if value_headers:
                        source_header = value_headers.get(cell_match.group(1), "") if cell_match else ""
                    axis_ratio = _has_ratio_evidence(axis_title)
                    source_ratio = _has_ratio_evidence(source_header) or _has_ratio_evidence(source_unit)
                    ratio_evidence = {
                        "rule": "ratio-v1: axis title AND selected source value header/unit must explicitly contain ratio",
                        "axis_title": axis_title, "axis_ratio_explicit": axis_ratio,
                        "source_value_header": source_header,
                        "source_cell": source_cell,
                        "source_unit": source_unit, "source_ratio_explicit": source_ratio,
                        "normalized_unit": "ratio" if axis_ratio and source_ratio else None,
                    }
                    row["unit_normalization_evidence"] = ratio_evidence
                    if axis_ratio and source_ratio and not source_unit:
                        # A source header such as ratio_mean is itself auditable unit evidence.
                        source_unit = "ratio"
                    if axis_ratio != source_ratio or ((axis_ratio or source_ratio) and not (axis_ratio and source_ratio)):
                        metric_complete = False
                        row["comparison_status"] = "review"
                        row["comparison_reason"] = "dimensionless ratio 标准化证据不完整：图轴与源表数值表头/单位必须双方明确含 ratio"
                    elif axis_ratio and source_ratio and (bar_tolerance.unit_key(chart_unit) != "ratio" or bar_tolerance.unit_key(source_unit) != "ratio"):
                        metric_complete = False
                        row["comparison_reason"] = "ratio 双边证据成立但单位字段未规范化为 ratio，保留复核"
                    elif not chart_unit or not source_unit:
                        metric_complete = False
                        row["comparison_status"] = "review"
                        row["comparison_reason"] = "该数据点缺少明确图表/标准表单位证据"
                    elif bar_tolerance.unit_key(chart_unit) != bar_tolerance.unit_key(source_unit):
                        metric_complete = False
                        row["comparison_status"] = "review"
                        row["comparison_reason"] = "该数据点图表单位与标准表单位不一致，禁止直接比较"
                    else:
                        error = abs(chart["chart_value"] - src["value"])
                        rel = error / abs(src["value"]) if abs(src["value"]) > 1e-12 else None
                        row["absolute_error"] = round(error, 4)
                        row["relative_error"] = round(rel, 6) if rel is not None else None
                        matched += 1
                        try:
                            rule = _reading_tolerance(chart, src["value"], relative=relative_tolerance)
                        except (ValueError, TypeError, KeyError):
                            metric_complete = False
                            row["comparison_reason"] = "纵轴刻度无法线性标定，待复核"
                        else:
                            row["tolerance"] = rule
                            within = bar_tolerance.within_limit(error, rule["absolute_limit"])
                            hits += int(within)
                            row["comparison_status"] = "matched" if within else "different"
                            alignment = ("按明确单系列结构一对一对齐（非系列字符串等价）" if series_match_basis == "single_series_structure"
                                         else "图表与源表标签唯一对齐")
                            row["comparison_reason"] = alignment + ("；单位一致" if within else "；误差超过逐点容差")
            elif id(src) in missing_cells:
                row["comparison_reason"] = src["reason"]
            elif not matches:
                metric_complete = False
                row["comparison_status"] = "not_read"
                row["comparison_reason"] = "图上未读到此标准类别/系列；该点仍计入期望点分母"
            else:
                metric_complete = False
                row["comparison_reason"] = "图中类别/系列重复，不能唯一对齐"
        comparison.append(row)

    # Unit disagreement makes every numeric comparison unsafe; preserve the
    # extracted values but downgrade the status and aggregate metric.
    image_unit = None
    if chart_rows:
        image_unit = chart_rows[0].get("image_unit")
    # No unit conversion is defined in the basic flow. The sole dimensionless
    # exception is ratio-v1, proven by both the axis title and selected value header/unit.
    ratio_comparisons = [r for r in comparison
                         if r.get("comparison_status") in ("matched", "different")]
    ratio_bilateral = bool(ratio_comparisons and all(
        (r.get("unit_normalization_evidence") or {}).get("normalized_unit") == "ratio"
        for r in ratio_comparisons
    ) and (not unit or _has_ratio_evidence(unit)))
    if ratio_bilateral:
        image_unit, unit = "ratio", "ratio"
    unit_conflict = bool(image_unit and unit and bar_tolerance.unit_key(image_unit) != bar_tolerance.unit_key(unit))
    unit_missing = not image_unit or not unit
    if unit_conflict or unit_missing or series_ambiguous:
        metric_complete = False
        for row in comparison:
            if row["comparison_status"] in ("matched", "different"):
                row["comparison_status"] = "review"
                if unit_conflict:
                    row["comparison_reason"] = "图表单位与标准表单位不一致，禁止直接比较"
                elif unit_missing:
                    row["comparison_reason"] = "图表/标准表缺少明确单位证据，待复核"
                else:
                    row["comparison_reason"] = "图中系列未识别且标准范围含多个系列，待复核"
        hits = 0

    unmatched_chart_rows = [row for row in chart_rows
                            if not row.get("category") or id(row) not in mapped_chart_ids]
    if unmatched_chart_rows:
        metric_complete = False

    structural_series_matches = sum(
        1 for row in comparison if row.get("series_match_basis") == "single_series_structure")
    tolerance_percent = relative_tolerance * 100
    if metric_complete:
        denominator = len(standard_rows)
        metric = {
            "state": "complete", "name": f"标准点读数一致率（±{tolerance_percent:g}%规则；非盲测准确率）",
            "numerator": hits, "denominator": denominator,
            "value": hits / denominator if denominator else None,
            "display": ("%d/%d（%.1f%%）" % (hits, denominator, hits * 100 / denominator)
                        if denominator else "待复核"),
            "note": (f"分母为选定范围内全部标准数据行，图上漏读也计入。每点的实际误差界限见 tolerance.absolute_limit；相对容差为 {tolerance_percent:g}%。"
                     f"例如 60.3421 对 60.0000 的误差约为 0.57%，在 {tolerance_percent:g}% 以内。"
                     "已校准柱使用相对误差或像素下限，印刷值使用严格相对容差。"
                     "范围由 AI 提出，非独立标注盲测，因此不是盲测准确率。" +
                      ("其中 %d 点按明确单系列结构对齐（不是系列字符串等价），详见 comparison 的 series_match_basis。" % structural_series_matches
                       if structural_series_matches else "逐项对齐依据见 comparison 的 series_match_basis。"))
        }
    else:
        partial_hits = sum(1 for r in comparison if r["comparison_status"] == "matched")
        denominator = len(standard_rows)
        metric = {
            "state": "review", "name": "暂定一致率（待复核；未读/待复核点计为不一致）",
            "numerator": partial_hits, "denominator": denominator,
            "value": partial_hits / denominator if denominator else None,
            "display": ("%d/%d（含未读/待复核点）" % (partial_hits, denominator)
                        if denominator else "待复核（标准数据范围为空）"),
            "note": ("分母为当前标准数据范围内全部数据行；漏读、未匹配、读图待复核或源值待复核的点不计为正确。"
                     "由于结构/单位/范围尚未确认，这只是保守的暂定一致率，不是最终准确率；须按逐项对照完成复核。"
                     "逐点 tolerance 给出实际误差界限。")
        }
    if structural_series_matches and metric["state"] != "complete":
        metric["note"] += (
            " 其中 %d 点按明确单系列结构对齐（不是系列字符串等价），详见 comparison 的 series_match_basis。"
            % structural_series_matches)
    extras = []
    for chart in chart_rows:
        if id(chart) in mapped_chart_ids:
            continue
        # The expected-point table is the main comparison. Unmapped image rows
        # stay visible in the chart CSV and are not silently dropped.
        extras.append({**chart, "comparison_status": "unmatched_chart",
                       "comparison_reason": chart.get("reason") or "图读点未映射到标准数据"})
    comparison.extend(extras)
    if review_reason:
        metric["note"] += " 结构判断提示：" + review_reason
    return comparison, metric


def _linear_axis_estimate(reading):
    """Estimate from labelled geometry; bar tips may extend beyond a linear tick range."""
    chart_type = reading.get("chart_type")
    if chart_type == "pie":
        return None, "饼图没有可用于线性坐标轴换算的数值轴"
    position, axis = reading.get("position"), reading.get("axis")
    if not isinstance(position, dict) or not isinstance(axis, dict):
        return None, "缺少数据点位置或坐标轴刻度几何信息"
    if axis.get("scale") != "linear":
        return None, "坐标轴非线性或刻度类型不确定，无法安全换算"
    value_axis = axis.get("value_axis")
    if value_axis not in {"x", "y"}:
        return None, "数值轴方向未知，无法安全换算"
    if chart_type == "scatter" and value_axis != "y":
        return None, "散点图读值对应 y 轴，拒绝使用 x 轴刻度换算"
    coordinate = position.get(value_axis)
    ticks = axis.get("ticks") or []
    if coordinate is None or len(ticks) < 2:
        return None, "数据点位置或有效刻度不足，无法安全换算"
    points = sorted((float(t["coordinate"]), float(t["value"])) for t in ticks)
    if len({p[0] for p in points}) != len(points):
        return None, "坐标轴刻度位置重复，无法安全换算"
    deltas = [points[i + 1][1] - points[i][1] for i in range(len(points) - 1)]
    if not (all(d > 0 for d in deltas) or all(d < 0 for d in deltas)):
        return None, "坐标轴刻度值不单调，无法安全换算"
    coord = float(coordinate)
    if coord < points[0][0] or coord > points[-1][0]:
        if chart_type in {"bar","grouped_bar"}:
            value=bar_tolerance.extrapolate_ticks(points,coord)
            if value is not None:
                return round(value,6), "刻度外推：按同一线性轴的已标注刻度估算"
        return None, "数据点超出已标定刻度范围，拒绝外推"
    for (c0, v0), (c1, v1) in zip(points, points[1:]):
        if c0 <= coord <= c1:
            value = v0 + (coord - c0) * (v1 - v0) / (c1 - c0)
            return round(value, 6), None
    return None, "数据点无法落入刻度区间"


def _chart_rows_from_vlm(readings):
    rows = []
    for index, reading in enumerate(readings):
        value = reading["value"]
        if value is not None:
            value = float(value)
        value_source = reading["value_source"]
        status = reading["status"]
        reason = reading["review_reason"] or ""
        tick_extrapolated = False
        if value_source == "unknown":
            value, estimate_reason = _linear_axis_estimate(reading)
            if value is not None:
                value_source = "estimated"
                tick_extrapolated = bool(estimate_reason)
                reason = "；".join(part for part in (reason, estimate_reason or "数值由线性坐标几何估算") if part)
            else:
                status = "review"
                value_source = "unknown"
                reason = "；".join(part for part in (reason, estimate_reason) if part)
        rows.append({
            "index": index, "chart_id": reading["chart_id"],
            "chart_title": reading["chart_title"],
            "chart_type": reading["chart_type"],
            "value_axis_title": reading.get("value_axis_title", "未知"),
            "category": reading["category"],
            "series": reading["series"], "model_series": reading["series"],
            "chart_value": value,
            "tick_extrapolated": tick_extrapolated,
            "value_source": value_source,
            "unit": _normalized_chart_unit(reading["unit"], reading.get("value_axis_title", "未知")),
            "image_unit": _normalized_chart_unit(reading["unit"], reading.get("value_axis_title", "未知")),
            "position": reading["position"],
            "axis": reading["axis"], "confidence": reading["confidence"],
            "status": status, "reason": reason,
        })
    return rows


def _image_input_metadata(image_bytes, chart_id):
    from .vlm_chart_reader import _safe_image_png
    png = _safe_image_png(image_bytes)
    with Image.open(io.BytesIO(png)) as image:
        width, height = image.size
    return {
        "chart_id": chart_id,
        "reader_input_sha256": hashlib.sha256(image_bytes).hexdigest(),
        "model_input_sha256": hashlib.sha256(png).hexdigest(),
        "model_input_size": [width, height],
        "model_input_format": "PNG",
        "reader": "vision-model",
    }


def _read_structured_image(image_bytes, chart_id, provider_id, use_cwh, figure_context=None):
    from . import vlm_chart_reader
    model_input = vlm_chart_reader._safe_image_png(image_bytes)
    if use_cwh:
        from .cwh_integration import read_crop
        chart_rows, readings, observation = read_crop(model_input, chart_id, provider_id=provider_id,
            **({"figure_context":figure_context} if figure_context else {}))
    else:
        readings = vlm_chart_reader.read_chart(model_input, chart_id=chart_id, provider_id=provider_id)
        chart_rows = _chart_rows_from_vlm(readings)
        observation = None
    return _package_chart_readings(image_bytes, chart_id, chart_rows, readings, observation)


def _package_chart_readings(image_bytes, chart_id, chart_rows, readings, observation):
    chart_meta = _image_input_metadata(image_bytes, chart_id)
    for row in chart_rows:
        row["image_width"], row["image_height"] = chart_meta["model_input_size"]
        if row.get("chart_type") in {"bar", "grouped_bar"}:
            row["image_unit"] = row["unit"] = _normalized_chart_unit(row.get("unit"), row.get("value_axis_title"))
    chart_info = {
        "method": "vision-model", "chart_id": chart_id,
        "chart_title": next((r["chart_title"] for r in readings
                              if r["chart_title"] != "未知"), "未知"),
        "chart_types": list(dict.fromkeys(r["chart_type"] for r in readings)),
        "value_axis_title": (lambda titles: titles[0] if len(titles) == 1 else titles or "未知")(
            list(dict.fromkeys(r.get("value_axis_title", "未知") for r in readings))),
        "chart_series": list(dict.fromkeys(r["series"] for r in readings
                                           if r["series"] != "未知")),
        "chart_legend_series": list(dict.fromkeys(
            r["series"] for r in readings if r["series"] not in ("未知", "单系列"))),
        "image_unit": next((unit for r in readings if
                            (unit := _normalized_chart_unit(r["unit"], r.get("value_axis_title", "未知")))), ""),
        "image_input": chart_meta,
    }
    if observation is not None:
        chart_info['method'] = 'cwh-vlm-cv'
        chart_info['observation'] = observation

    return chart_info, chart_rows


def _intermediate_json(chart_info, chart_rows, *, candidate=None, options=()):
    return {
        "chart_reading": chart_info.get("observation", {"chart": chart_info, "points": chart_rows}),
        "source_rule": candidate,
        "source_rule_candidates": [option["candidate"] for option in options],
    }


def _snapshot_codec(image_bytes, chart_id, provider_id, use_cwh):
    from itsdangerous import URLSafeSerializer
    from . import providers, security
    provider = providers.get_config(provider_id) or {}
    identity = [hashlib.sha256(image_bytes).hexdigest(), chart_id, use_cwh,
                provider.get("id"), provider.get("model"), provider.get("base_url")]
    return URLSafeSerializer(security._master_key(), salt="chart-snapshot-v1:" + json.dumps(identity))


def _no_auto_source(chart_info, chart_rows, reason):
    return {"status": "source_unresolved", "review_reason": reason, "selection_source": "AI自动匹配",
            "chart": chart_info, "chart_rows": chart_rows, "chart_csv": chart_data_csv(chart_rows),
            "intermediate_json": _intermediate_json(chart_info, chart_rows),
            "standard_rows": [], "standard_csv": None, "candidates": [], "candidate_count": 0,
            "comparison": [], "diagnostics": diagnose(chart_info, chart_rows, []),
            "metric": {"name": "源表自动匹配", "state": "unavailable", "value": None,
                       "numerator": 0, "denominator": 0, "display": "未找到可验证的对应关系", "note": reason}}


def _partial_bar_measure(rule, chart):
    """A partial overlap needs evidence beyond matching category names."""
    from .workbook_candidates import matching_bar_measure
    if (not set(chart.get("chart_types") or []) & {"bar", "grouped_bar", "stacked_bar"}
            or rule.get("mode") or rule.get("groups") or rule.get("value_cols")
            or any(bar_tolerance.label_key(k) != bar_tolerance.label_key(v)
                   for k,v in (rule.get("category_aliases") or {}).items())
            or rule.get("series_aliases") or not rule.get("value_col")):
        return False
    return matching_bar_measure((rule.get("headers") or {}).get("value"), chart.get("value_axis_title"),
                                chart.get("image_unit"), rule.get("unit"))


def _auto_source_rule(candidates, extract, chart, points, review_reason, *, ambiguous=None, partial=None):
    """Choose only among AI proposals, using labels and source structure, never bar heights."""
    axis_title = str(chart.get("value_axis_title") or "")
    chart_terms = {s.casefold() for s in re.findall(r"[^\W_]+", axis_title+" "+str(chart.get("chart_title") or ""))
                   if len(s) >= 3 and not s.isdecimal() and s.casefold() not in {"the", "and", "unknown"}}
    count_axis = bool(re.search(r"\b(number of|count of|gene count)\b|基因数", axis_title, re.I))
    image_unit = chart.get("image_unit")
    eligible = []
    for rule in candidates:
        headers = rule.get("headers") or {}
        if rule.get("mode") == "count_distinct" and not re.search(r"number of genes|gene count|基因数", axis_title, re.I):
            continue
        if count_axis and rule.get("mode") != "count_distinct" and re.search(r"\b(ec\s*(number|no\.?|id)|gene[ _-]*id|accession|identifier)\b",
                                    str(headers.get("value") or ""), re.I):
            continue
        if image_unit and rule.get("unit") and bar_tolerance.unit_key(image_unit) != bar_tolerance.unit_key(rule["unit"]):
            continue
        _, rows, _ = extract(rule)
        if (image_unit == "%" and rule.get("mode") != "response_percent"
                and str(headers.get("value") or "").casefold() == "responses"
                and any(r.get("value_scale") != "excel_percent_x100" for r in rows)):
            continue
        if not rows:
            continue
        has_numeric = any(r.get("numeric_value", r.get("value")) is not None for r in rows)
        partial_measure = partial is not None and _partial_bar_measure(rule, chart)
        if not has_numeric and not (partial_measure and any(_missing_excel_measure(r) for r in rows)):
            continue
        # Clear measurements before testing label alignment. Numeric agreement is
        # never evidence for selecting a sheet, even when several rules use the same keys.
        labels = [dict(r, status="ready", reason="", value=None) for r in rows]
        hints = [dict(p, chart_value=None, status="review") for p in points]
        alignment, _ = _compare_rows(hints, labels, rule, False)
        if rule.get("operation") == "partial_measurement":
            if sum(bool(r.get("series_match_basis")) for r in alignment) != len(rows):
                continue
        elif not has_numeric or not points or len(rows) != len(points) or not all(r.get("series_match_basis") for r in alignment):
            located_cells = {(r.get("source_sheet"), r.get("source_cell")) for r in rows
                             if r.get("status") == "ready" or _missing_excel_measure(r)}
            if partial_measure and any(
                    r.get("series_match_basis") and (r.get("source_sheet"), r.get("source_cell")) in located_cells
                    for r in alignment):
                partial.append(rule)
            continue
        evidence = [rule.get("sheet"), headers.get("value"), *(headers.get("value_columns") or {}).values()]
        evidence.extend(r.get("source_category", r.get("category")) for r in rows)
        terms = set(re.findall(r"[^\W_]+", " ".join(str(x) for x in evidence if x).casefold()))
        eligible.append((rule, chart_terms & terms))
    if partial:
        if len(partial) == 1 and len(candidates) == 1 and not review_reason:
            return partial[0], None
        if ambiguous is not None:
            ambiguous.extend([r for r, _ in eligible] + partial)
        return None, review_reason or "图上度量和部分标签对应到工作表；各候选的覆盖范围不足以唯一确定整图来源。"
    if eligible and all(r.get("mode") == "count_distinct" for r, _ in eligible):
        schemas = {(r["sheet"], r["header_row"], r["category_col"], r["id_col"]) for r, _ in eligible}
        if len(schemas) == 1:
            scope = axis_title + " " + str(chart.get("chart_title") or "")
            if re.search(r"\ball (?:the )?genes\b|全部基因|所有基因", scope, re.I):
                scoped = [r for r, _ in eligible if not r.get("filter_col")]
            else:
                scoped = [r for r, _ in eligible if re.fullmatch(
                    r"(?:with )?experimental evidence|实验证据", r["headers"].get("filter") or "", re.I)]
            if len(scoped) == 1:
                return scoped[0], None
    if len(eligible) == 1 and (not review_reason or len(candidates) > 1):
        return eligible[0][0], None
    if len(eligible)==len(candidates)==1 and axis_title.strip().casefold()=="n":
        rule=eligible[0][0]
        if (rule.get("operation")=="measurement" and rule.get("unit")=="count"
                and str(rule.get("measure","")).strip().casefold()=="n"):
            _, records, complete=extract(rule)
            if complete and all(isinstance(r.get("value"),(int,float)) and r["value"]>=0
                                and float(r["value"]).is_integer() for r in records):
                return rule,None
    if len(eligible) > 1:
        winners = [r for i,(r,terms) in enumerate(eligible) if all(
            j == i or terms > other for j,(_,other) in enumerate(eligible))]
        if len(winners) == 1:
            return winners[0], None
    if count_axis and not eligible:
        return None, "图中纵轴表示计数。未找到与图中各类及统计范围对应的计数表或已验证的计数规则；标识符列不能当作计数。"
    if len(eligible) > 1:
        if ambiguous is not None:
            ambiguous.extend(rule for rule,_ in eligible)
        return None, "多套 AI 候选都覆盖了相同的图标签，标题、单位与源表表头不足以唯一确定数据范围。"
    if len(eligible)==1 and ambiguous is not None and review_reason:
        ambiguous.append(eligible[0][0])
    return None, review_reason or "AI 候选未能按图中的类别、系列和单位建立可验证的一对一对应。"


def analyze_structured(image_bytes, xlsx_bytes, provider_id=None, candidate=None, chart_id=None,
                       source_name=None, use_cwh=False, chart_snapshot=None, auto_source=False, figure_context=None,
                       expected_panel_label=None, selected_sheet=None):
    """Read only the image, then independently extract and compare workbook/CSV values."""
    from itsdangerous import BadData
    from . import workbook_candidates, csv_candidates
    if not isinstance(image_bytes, (bytes, bytearray, memoryview)) or not image_bytes:
        raise ChartUploadError("图像数据为空或格式无效")
    image_bytes = bytes(image_bytes)
    if xlsx_bytes is not None and not xlsx_bytes:
        raise ChartUploadError("源表文件为空，请选择含数据的 XLSX 或 CSV 文件")
    if not chart_id:
        chart_id = "chart-" + hashlib.sha256(image_bytes).hexdigest()[:12]
    expected = _panel_letter(expected_panel_label) if use_cwh else None
    if chart_snapshot is None:
        chart_info, chart_rows = _read_structured_image(image_bytes, chart_id, provider_id, use_cwh,
                                                        *((figure_context,) if use_cwh and figure_context else ()))
        if expected and _panel_letter((chart_info.get("observation") or {}).get("panel_label")) != expected:
            # Discard every point, axis and title from this observation. Read
            # the actual crop in isolation without supplying the expected answer.
            chart_info, chart_rows = _read_structured_image(image_bytes, chart_id, provider_id, use_cwh)
    else:
        attaching_bar_source = use_cwh and auto_source and xlsx_bytes is not None
        if (candidate is None and not attaching_bar_source) or not isinstance(chart_snapshot, str):
            raise ChartUploadError("需要已确认的候选以及先前的读图快照")
        try:
            chart_info, chart_rows = _snapshot_codec(image_bytes, chart_id, provider_id, use_cwh).loads(chart_snapshot)
        except BadData as exc:
            raise ChartUploadError("读图快照与当前子图或模型不匹配，请重新读图") from exc

    if expected:
        observed = _panel_letter((chart_info.get("observation") or {}).get("panel_label"))
        if observed != expected:
            raise ChartUploadError(f"所选子图为 {expected}，读图识别的面板字母为 {observed or '未辨认'}。请核对子图框后重新读取。")
        chart_info["verified_panel_label"] = expected

    if (figure_context and xlsx_bytes is not None and not chart_info.get("facet_sample_labels")
            and not str(source_name or "").lower().endswith(".csv")):
        from .bar_facet_evidence import sample_labels
        facet_labels = sample_labels(*figure_context, chart_info, chart_rows)
        if facet_labels:
            chart_info["facet_sample_labels"] = facet_labels

    def selection_token():
        return _snapshot_codec(image_bytes, chart_id, provider_id, use_cwh).dumps([chart_info, chart_rows])

    def retain_reading_for_source_retry(result):
        if use_cwh and auto_source and (result["status"] == "source_unresolved" or any(
            row.get("comparison_status") in {"unmatched_chart", "missing_survey_source"}
            or row.get("source_options") or _missing_excel_measure(row)
            for row in result.get("comparison", [])
        )):
            result["source_match_incomplete"] = True
            result["chart_snapshot"] = selection_token()
        return result

    source_kind = "csv" if str(source_name or "").lower().endswith(".csv") else "xlsx"
    if xlsx_bytes is None:
        return {"status": "image_only", **({"chart_snapshot": selection_token()} if use_cwh else {}),
                "chart": chart_info, "diagnostics": diagnose(chart_info, chart_rows, []),
                "intermediate_json": _intermediate_json(chart_info, chart_rows),
                "chart_rows": chart_rows, "chart_csv": chart_data_csv(chart_rows),
                "standard_rows": [], "standard_csv": None, "candidates": [],
                "candidate_count": 0, "comparison": [], "selection_source": None,
                "metric": {"state": "unavailable", "name": "无标准数据时不计算准确率",
                           "numerator": 0, "denominator": 0, "value": None,
                           "display": "未上传标准源文件；仅图读结果",
                           "note": "上传可对应的 XLSX/CSV 标准源文件后才能生成有来源标准 CSV 并比较。"},
                "scope_note": "图读模型只接收图像；未上传标准源文件时不读取标准答案、不计算准确率。"}

    review_reason = None
    if source_kind == "csv":
        source_name = source_name or "source.csv"
        if candidate is not None:
            info = csv_candidates.inspect_csv(xlsx_bytes, source_name)
            candidate = csv_candidates.validate_candidate(candidate, info)
            selected_by = "用户确认候选"
        else:
            info, candidates, review_reason = csv_candidates.propose_candidates(
                xlsx_bytes, [r["category"] for r in chart_rows if r["category"] != "未知"],
                chart_info["image_unit"], source_name, provider_id)
            if auto_source:
                candidate, why = _auto_source_rule(candidates, lambda c: csv_candidates.extract_standard_rows(
                    xlsx_bytes, c, source_name, info=info), chart_info, chart_rows, review_reason)
                if candidate is None:
                    return retain_reading_for_source_retry(_no_auto_source(chart_info, chart_rows, why))
                selected_by, review_reason = "AI自动匹配", None
            elif len(candidates) != 1 or review_reason:
                options = []
                for item in candidates:
                    _, preview_rows, complete = csv_candidates.extract_standard_rows(
                        xlsx_bytes, item, source_name, info=info)
                    options.append({"candidate": item, "preview_rows": preview_rows[:8],
                                    "range_complete": complete,
                                    "range_note": "Python 从原 CSV 提取；AI 仅接收数字遮蔽后的结构预览"})
                return {"status": "awaiting_selection", "chart_snapshot": selection_token(), "chart": chart_info, "diagnostics": diagnose(chart_info, chart_rows, []),
                        "intermediate_json": _intermediate_json(chart_info, chart_rows, options=options),
                        "chart_rows": chart_rows, "candidates": options,
                        "candidate_count": len(options), "standard_rows": [],
                        "standard_csv": None, "chart_csv": chart_data_csv(chart_rows),
                        "comparison": [], "metric": {
                            "state": "review", "name": "待复核", "numerator": 0,
                            "denominator": 0, "value": None,
                            "display": ("请选择一个候选区域" if len(options) > 1
                                        else "请确认唯一候选区域"),
                            "note": review_reason or "多个候选结构，未选定前不生成标准结果。"},
                        "selection_source": None}
            else:
                candidate = candidates[0]
                selected_by = "AI唯一候选"
        candidate, standard_rows, range_complete = csv_candidates.extract_standard_rows(
            xlsx_bytes, candidate, source_name)
        for row in standard_rows:
            row["source_location_type"] = "csv_record"
            row["source_record"] = row["source_row"]
            row["source_cell"] = "CSV 记录 %s，第 %s 列（%s）" % (
                row["source_row"], row["source_column"], row["source_column_name"])
        comparison_rows = [dict(row, value=row.get("numeric_value")) for row in standard_rows]
        comparison, metric = _compare_rows(chart_rows, comparison_rows, candidate,
                                           range_complete, review_reason, selected_by)
        return retain_reading_for_source_retry({"status": "ready" if metric["state"] == "complete" else "review", "source_range_complete": range_complete,
                "intermediate_json": _intermediate_json(chart_info, chart_rows, candidate=candidate),
                "chart": chart_info, "chart_rows": chart_rows,
                "candidate": candidate, "candidates": [], "candidate_count": 1,
                "selection_source": selected_by, "standard_rows": standard_rows,
                "standard_csv": csv_candidates.standard_csv(standard_rows),
                "chart_csv": chart_data_csv(chart_rows),
                "comparison": comparison, "metric": metric, "diagnostics": diagnose(chart_info, chart_rows, comparison),
                "scope_note": "视觉模型仅读取图像；CSV AI 仅读取数字遮蔽结构；Python 从原 CSV 提取并比较，来源为 CSV 记录/列。"})

    select = _analyze_workbook if use_cwh else _select_workbook
    result = select(chart_info, chart_rows, xlsx_bytes, provider_id, candidate, selection_token, auto_source, **({'selected_sheet': selected_sheet} if selected_sheet else {}))
    return retain_reading_for_source_retry(result)


def _analyze_workbook(chart_info, chart_rows, xlsx_bytes, provider_id, candidate, selection_token, auto_source=False, selected_sheet=None):
    """Map a workbook after the crop-only observation has been finalized."""
    from . import workbook_candidates
    try:
        return _select_workbook(chart_info, chart_rows, xlsx_bytes, provider_id, candidate, selection_token, auto_source, **({'selected_sheet': selected_sheet} if selected_sheet else {}))
    except workbook_candidates.WorkbookCandidateError as exc:
        if candidate is not None:
            raise
        if auto_source and isinstance(exc, workbook_candidates.WorkbookSizeLimitError):
            result = _no_auto_source(chart_info, chart_rows, str(exc))
            result["metric"]["display"] = "已收到工作簿，超出可检查范围"
            return result
        # Reopen to distinguish malformed uploads from a failed automatic mapping.
        sheets = workbook_candidates.inspect_workbook(xlsx_bytes, bar_labels=set())
        if auto_source:
            reason = str(exc)
            if re.search(r"number of genes|gene count|基因数", str(chart_info.get("value_axis_title")), re.I):
                reason = "未能验证分类基因计数所需的统计范围和来源。"+reason
            result = _no_auto_source(chart_info, chart_rows, reason)
            result["metric"]["display"] = "已收到工作簿，源表值尚未核实"
            return result
        ranges = [{"sheet": sheet["sheet"], "range": address} for sheet in sheets
                  for address in sheet.get("bar_structure", {}).get("numeric_ranges", [])]
        return {"status": "awaiting_selection", "chart_snapshot": selection_token(),
                "intermediate_json": _intermediate_json(chart_info, chart_rows),
                "chart": chart_info, "chart_rows": chart_rows, "chart_csv": chart_data_csv(chart_rows),
                "standard_rows": [], "standard_csv": None, "excel_csv": None,
                "candidates": [], "candidate_count": 0, "candidate_ranges": ranges, "review_reason": str(exc),
                "comparison": [], "diagnostics": diagnose(chart_info, chart_rows, []),
                "metric": {"state": "review", "name": "待复核", "value": None, "numerator": 0, "denominator": 0,
                           "display": "请选择工作表和区间", "note": str(exc)}, "selection_source": None}


def _select_workbook(chart_info, chart_rows, xlsx_bytes, provider_id, candidate, selection_token, auto_source=False, selected_sheet=None):
    from . import workbook_candidates
    review_reason = None
    observed_panel = (chart_info.get("observation") or {}).get("panel_label")
    panel_label = _panel_letter(chart_info.get("verified_panel_label") or observed_panel)
    if candidate is not None:
        bar_chart = bool(set(chart_info.get("chart_types") or []) & {"bar", "grouped_bar", "stacked_bar"})
        if isinstance(candidate, dict) and (bar_chart or auto_source or candidate.get("mode") == "stated_counts"):
            title = chart_info["chart_title"] + (f" (图上面板标识 {panel_label})" if panel_label else "")
            sheets = workbook_candidates.inspect_workbook(xlsx_bytes, bar_labels={s for r in chart_rows for s in (r["category"],r["series"])},
                facet_labels=chart_info.get("facet_sample_labels"), facet_axis=chart_info.get("value_axis_title"),
                bar_keys=[(r["category"],r["series"]) for r in chart_rows], bar_title=title)
        else:
            sheets = workbook_candidates.inspect_workbook(xlsx_bytes)
        candidate = workbook_candidates.validate_candidate(candidate, sheets, allow_internal=True, blob=xlsx_bytes)
        workbook_candidates.validate_figure_panel(xlsx_bytes, candidate, sheets, panel_label)
        selected_by = "用户确认候选"
    else:
        # Python opens the workbook after image reading; AI sees only masked
        # structural previews and cannot return or receive standard values.
        title = chart_info["chart_title"]
        if panel_label:
            title = f"{title} (图上面板标识 {panel_label})"
        sheets, candidates, review_reason = workbook_candidates.propose_candidates(
            xlsx_bytes, [r["category"] for r in chart_rows if r["category"] != "未知"],
            chart_info["image_unit"], provider_id,
            chart_title=title,
            value_axis_title=chart_info["value_axis_title"],
            chart_series=chart_info["chart_legend_series"],
            chart_types=chart_info["chart_types"],
            chart_keys=[(r["category"], r["series"]) for r in chart_rows],
            **({'selected_sheet': selected_sheet} if selected_sheet else {}),
            **({"panel_label": panel_label} if panel_label else {}),
            **({"facet_labels":chart_info["facet_sample_labels"]} if chart_info.get("facet_sample_labels") else {}))
        if auto_source:
            if candidates and all(c.get("operation")=="survey_phase" for c in candidates):
                return _survey_result(chart_info, chart_rows, xlsx_bytes, candidates, sheets)
            if (len(candidates)==1 and
                    (candidates[0].get("mode")=="raw_observations" or candidates[0].get("operation")=="observations")):
                rule, rows, _ = workbook_candidates.extract_standard_rows(xlsx_bytes,candidates[0],sheets)
                comparison, _ = _compare_rows(chart_rows,rows,rule,False)
                if len(comparison)==len(chart_rows) and all(r.get("series_match_basis") for r in comparison):
                    reason="原表中的每个重复观测均有单元格位置，图中未明确柱高的汇总方式。"
                    if all(r.get("source_treatment_mean") is not None for r in rows):
                        reason="原表的组间均值差已逐对验证。表中列出各处理组均值和原始观测，图注未明确柱高的统计量。"
                    for row in comparison:
                        row.update(comparison_status="review",comparison_reason=reason)
                    result=_no_auto_source(chart_info,chart_rows,reason)
                    result.update(status="review",comparison=comparison,standard_rows=rows,
                                  standard_csv=workbook_candidates.standard_csv([{
                                      **r, **cell} for r in rows for cell in r["source_observations"]]),
                                  candidate_count=1,intermediate_json=_intermediate_json(chart_info,chart_rows,candidate=rule),
                                  metric=dict(name="源表位置",state="review",numerator=0,denominator=len(chart_rows),
                                      value=None,display=f"已定位 {len(rows)} 组原始观测",note=reason))
                    return result
            ambiguous, partial = [], []
            candidate, why = _auto_source_rule(candidates, lambda c: workbook_candidates.extract_standard_rows(
                xlsx_bytes, c, sheets), chart_info, chart_rows, review_reason, ambiguous=ambiguous, partial=partial)
            if candidate is None:
                if ambiguous:
                    return _alternative_sources(chart_info, chart_rows, xlsx_bytes, sheets, ambiguous, why)
                return _no_auto_source(chart_info, chart_rows, why)
            if candidate in partial:
                return _complete_workbook(chart_info, chart_rows, xlsx_bytes, candidate, sheets, None,
                                          "AI自动匹配", chart_subset=True)
            summary = _summary_columns(candidate, sheets)
            if summary:
                titles = " ".join(str(chart_info.get(k) or "") for k in ("chart_title", "value_axis_title"))
                explicit = [name for name, pattern in (("mean", r"\bmean\b|均值|平均"),
                                                       ("median", r"\bmedian\b|中位数")) if re.search(pattern, titles, re.I)]
                if not explicit and (chart_info.get("observation") or {}).get("bar_statistic_evidence") == "scatter_mean_and_symmetric_caps":
                    explicit = ["mean"]
                if len(explicit) == 1:
                    candidate = {**candidate, "value_col": summary[explicit[0]],
                                 "headers": {**candidate.get("headers", {}), "value": explicit[0].title()}}
                else:
                    return _summary_comparison(chart_info, chart_rows, xlsx_bytes, candidate, sheets, summary)
            selected_by, review_reason = "AI自动匹配", None
        elif len(candidates) > 1 or review_reason:
            options = [_candidate_preview(xlsx_bytes, c, sheets) for c in candidates]
            ranges = [{"sheet": sheet["sheet"], "range": address} for sheet in sheets
                      for address in sheet.get("bar_structure", {}).get("numeric_ranges", [])] if not options else []
            return {"status": "awaiting_selection", "chart_snapshot": selection_token(), "chart": chart_info, "diagnostics": diagnose(chart_info, chart_rows, []),
                    "intermediate_json": _intermediate_json(chart_info, chart_rows, options=options),
                    "chart_rows": chart_rows, "candidates": options, "review_reason": review_reason,
                    "candidate_ranges": ranges, "candidate_count": len(options), "standard_rows": [],
                    "standard_csv": None, "chart_csv": chart_data_csv(chart_rows),
                    "comparison": [], "metric": {
                        "state": "review", "name": "待复核", "numerator": 0,
                        "denominator": 0, "value": None,
                        "display": ("请选择一个候选区域" if len(options) > 1
                                    else "请确认唯一候选区域" if options else "请核对源表区域与提取规则"),
                        "note": review_reason or "多个候选结构，未选定前不生成标准结果。"},
                    "selection_source": None}
        else:
            candidate = candidates[0]
            selected_by = "AI唯一候选"

    return _complete_workbook(chart_info, chart_rows, xlsx_bytes, candidate, sheets, review_reason, selected_by)


def _panel_letter(label):
    if isinstance(label, str) and re.fullmatch(r"[A-Za-z]", label.strip()):
        return label.strip().upper()
    return None


def _summary_columns(candidate, sheets):
    if (not candidate.get("category_aliases") or candidate.get("series_col")
            or candidate.get("headers", {}).get("category", "").casefold() != "condition"):
        return {}
    sheet = next(s for s in sheets if s["sheet"] == candidate["sheet"])
    headers = next((r["cells"] for r in sheet["preview"] if r["row"] == candidate["header_row"]), [])
    if not any(c["text"].casefold() == "figure" for c in headers):
        return {}
    cols = {}
    for name in ("mean", "median"):
        matches = [c["cell"] for c in headers if c["text"].casefold() == name]
        if len(matches) != 1:
            return {}
        cols[name] = re.sub(r"\d+$", "", matches[0])
    return cols if candidate.get("value_col") in cols.values() else {}


def _survey_result(chart, points, blob, candidates, sheets):
    from . import workbook_candidates as wc
    phases = {}
    standards = []
    for candidate in candidates:
        _, rows, _ = wc.extract_standard_rows(blob, candidate, sheets)
        phase = rows[0]["series"]
        if phase in phases:
            return _no_auto_source(chart, points, f"{phase} 有多个题目符合当前选项，无法唯一确定。")
        phases[phase] = candidate
        standards.extend(rows)
    missing = sorted(set(chart["chart_legend_series"]) - phases.keys())
    reason = ("请补充 " + "、".join(missing) + " 的同题选项人数与合计。") if missing else ""
    rule = candidates[0]
    comparison, metric = _compare_rows(points, standards, rule, not missing, reason)
    for row in comparison:
        if row.get("series") in missing:
            row.update(comparison_status="missing_survey_source", comparison_reason=reason)
    if missing:
        metric.update(name="已提供源表的问卷系列", display=f"{'、'.join(phases)} 已定位 {len(standards)} 项 · {'、'.join(missing)} 缺少源表",
                      state="review", value=None, note=reason)
    result = _no_auto_source(chart,points,reason)
    result.update(status="ready" if metric["state"]=="complete" else "review", comparison=comparison, metric=metric,
                  candidate=rule if len(candidates)==1 else None,candidate_count=len(candidates),
                  standard_rows=standards, standard_csv=wc.standard_csv(standards),excel_csv=wc.standard_csv(standards),
                  source_range_complete=not missing, selection_source="AI自动匹配", review_reason=reason,
                  intermediate_json=_intermediate_json(chart,points,options=[{"candidate":c} for c in candidates]))
    return result


def _alternative_sources(chart, points, blob, sheets, candidates, reason):
    from . import workbook_candidates as wc
    result = _no_auto_source(chart, points, reason)
    by_key = {}
    alternatives = []
    for candidate in candidates:
        rule, rows, _ = wc.extract_standard_rows(blob, candidate, sheets)
        dataset = None
        if rule.get("header_row",0)>1:
            wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
            try:
                captions = [str(next(v for v in cells if v is not None)) for cells in
                            wb[rule["sheet"]].iter_rows(min_row=max(1,rule["header_row"]-3),
                            max_row=rule["header_row"]-1, values_only=True) if sum(v is not None for v in cells)==1]
                dataset = re.search(r"\bfor (?:the )?([\w -]{1,55}?) dataset\b"," ".join(captions),re.I)
            finally:
                wb.close()
        aligned, _ = _compare_rows(points, rows, rule, False)
        for r in aligned:
            if not r.get("series_match_basis") or not r.get("source_cell"):
                continue
            key = (r["chart_category"],r["chart_series_original"])
            if key not in by_key:
                image_fields = {k:v for k,v in r.items() if k.startswith("chart_") or
                                k in ("series_match_basis","series_match_evidence","confidence_level")}
                by_key[key] = {**image_fields, "category":key[0], "series":key[1],
                               "value":None, "source_cell":None, "source_sheet":None,
                               "comparison_status":"review", "comparison_reason":reason, "source_options":[],
                               "relative_error":None,"absolute_error":None}
            by_key[key]["source_options"].append({"source_sheet":r["source_sheet"],"source_cell":r["source_cell"],
                                                "value":r["value"],"unit":r.get("unit"),
                                                **({"dataset":dataset[1]} if dataset else {})})
            alternatives.append(dict(category=key[0],series=key[1],source_sheet=r["source_sheet"],
                                     source_cell=r["source_cell"],value=r["value"],unit=r.get("unit"),
                                     status="review",reason=reason))
    if not by_key:
        return result
    comparison = [by_key.get((p["category"], p["series"])) or {
        **p, "comparison_status": "unmatched_chart", "comparison_reason": "候选区域中未找到此柱唯一对应的源单元格。"
    } for p in points]
    all_covered = len(by_key) == len(points) and all(
        len(r["source_options"]) == len(candidates) for r in by_key.values())
    display = (f"每根柱有 {len(candidates)} 个候选位置" if len(candidates)>1 else f"已定位 {len(points)} 个候选源表值"
               ) if all_covered else f"已找到 {len(by_key)}/{len(points)} 根柱的候选源表位置"
    result.update(status="review", comparison=comparison,
                  standard_rows=alternatives, standard_csv=wc.standard_csv(alternatives),
                  candidate_count=len(candidates), intermediate_json=_intermediate_json(
                      chart,points,options=[{"candidate":c} for c in candidates]),
                  metric=dict(name="源表位置",state="review",
                              display=display,
                              numerator=0,denominator=len(points),value=None,note=reason))
    return result


def _summary_comparison(chart, points, blob, candidate, sheets, columns):
    """Rows are identifiable even when the figure does not identify its statistic."""
    from . import workbook_candidates as wc
    options = {}
    standards, rules = [], []
    for name, col in columns.items():
        rule, rows, _ = wc.extract_standard_rows(blob, {**candidate, "value_col": col}, sheets)
        rules.append(rule)
        for src in rows:
            key = (src["category"], src["series"])
            options.setdefault(key, []).append(dict(statistic=name, value=src["value"],
                                                   source_sheet=src["source_sheet"], source_cell=src["source_cell"]))
            standards.append({**src, "statistic": name})
    result = _no_auto_source(chart, points, "")
    blank = [{**r, "value": None, "source_cell": None} for r in standards if r["statistic"] == "mean"]
    comparison, _ = _compare_rows(points, blank, candidate, False)
    reason = "已按图上标签定位源表行。图中未标明柱高采用均值还是中位数，两列分别列出。"
    by_label = {(p.get("chart_id"), p["category"], p.get("series")): p for p in points}
    mismatch_count = 0
    for row in comparison:
        alternatives = options.get((row["category"], row["series"]), [])
        row.update(source_alternatives=alternatives, comparison_reason=reason, comparison_status="review")
        point = by_label.get((row.get("chart_id"), row.get("chart_category"), row.get("chart_series_original")))
        if not point or row.get("chart_read_status") != "recognized" or row.get("chart_value") is None:
            continue
        if len(alternatives) != 2 or any(a["value"] is None for a in alternatives):
            continue
        try:
            outside = all(not bar_tolerance.within_limit(abs(row["chart_value"] - a["value"]),
                          _reading_tolerance(point, a["value"])["absolute_limit"]) for a in alternatives)
        except (ValueError, TypeError):
            continue
        if outside:
            mismatch_count += 1
            row.update(both_summary_values_differ=True,
                       comparison_reason="按原表数值直接对照，均值和中位数均超出读图容差。请核对原图与工作表的单位或换算说明。")
    summary = f"已定位 {len(options)} 行 · 统计量待证实"
    if mismatch_count:
        summary = f"已定位 {len(options)} 行 · {mismatch_count} 行与两列数值均不符"
        reason += "已按原表数值对照，超出两列容差的行单独标出。"
    result.update(status="review", review_reason=reason, standard_rows=standards,
                  standard_csv=wc.standard_csv(standards), comparison=comparison, candidate_count=len(rules),
                  diagnostics=diagnose(chart, points, []),
                  intermediate_json=_intermediate_json(chart, points, options=[{"candidate": r} for r in rules]),
                  metric=dict(state="review", name="源表行匹配", value=None, numerator=0, denominator=len(points),
                              display=summary, note=reason))
    return result


def _complete_workbook(chart_info, chart_rows, xlsx_bytes, candidate, sheets, review_reason, selected_by,
                       *, chart_subset=False):
    from . import workbook_candidates
    workbook_candidates.validate_group_coverage(candidate, [(r["category"], r["series"]) for r in chart_rows])
    candidate, standard_rows, range_complete = workbook_candidates.extract_standard_rows(
        xlsx_bytes, candidate, sheets)
    if not candidate.get("unit") and chart_info.get("image_unit") == "proportion":
        sheet = next((s for s in sheets if s["sheet"] == candidate.get("sheet")), {})
        header = candidate.get("header_row", 0)
        source_titles = sheet.get("bar_structure",{}).get("sheet_captions",sheet.get("preview",[]))
        captions = [r["cells"][0] for r in source_titles if 0<header-r["row"]<=5
                    and len(r["cells"])==1 and _has_proportion_evidence(r["cells"][0]["text"])
                    and not _has_percent_evidence(r["cells"][0]["text"])]
        axis_words = set(re.findall(r"[a-z]{3,}",str(chart_info.get("value_axis_title","")).lower()))
        topic = axis_words - {"the","and","with","proportion","cells","cell","phenotypic","of"}
        if len(captions)==1 and topic & set(re.findall(r"[a-z]{3,}",captions[0]["text"].lower())):
            candidate = {**candidate,"unit":"proportion","unit_source_cell":captions[0]["cell"]}
            for row in standard_rows:
                if not row.get("unit"):
                    row["unit"] = "proportion"
    if candidate.get("mode") in ("stated_counts","record_count"):
        rank = {r["category"]:i for i,r in enumerate(chart_rows)}
        standard_rows.sort(key=lambda r:rank.get(r["category"],len(rank)))
        candidate = {**candidate, "unit":"genes"}
    if candidate.get("operation")=="color_count":
        candidate = {**candidate,"unit":"colors"}
    if candidate.get("mode")=="located_cells":
        order={r["category"]:i for i,r in enumerate(chart_rows)}
        standard_rows.sort(key=lambda r:order.get(r["category"],len(order)))
    if not candidate.get("unit") and standard_rows and all(r.get("unit") == "%" for r in standard_rows):
        candidate = {**candidate, "unit": "%"}
    if chart_subset:
        aligned, _ = _compare_rows(chart_rows, standard_rows, candidate, False)
        relevant = {(r["source_sheet"], r["source_cell"]) for r in aligned if r.get("series_match_basis")}
        standard_rows = [r for r in standard_rows if (r["source_sheet"], r["source_cell"]) in relevant]
        range_complete = range_complete and len(standard_rows) == len(chart_rows)
    comparison, metric = _compare_rows(chart_rows, standard_rows, candidate,
                                       range_complete, review_reason, selected_by)
    numeric_sources = sum(r["status"] == "ready" and r.get("value") is not None for r in standard_rows)
    if chart_subset and numeric_sources < len(chart_rows):
        for r in comparison:
            if r.get("comparison_status") == "unmatched_chart":
                r["comparison_reason"] = "图中有此柱，候选区域中未找到唯一对应的源单元格。"
        unreadable = len(standard_rows) - numeric_sources
        suffix = f" · 另有 {unreadable} 个源单元格无可读值" if unreadable else ""
        metric.update(state="review", name="逐柱源表定位", value=None,
                      numerator=numeric_sources, denominator=len(chart_rows),
                      display=f"已定位 {numeric_sources}/{len(chart_rows)} 根柱的源表值{suffix}",
                      note="已定位项按单元格逐项比对；缺少唯一来源的柱保留图读值，暂不计算整图一致率。")
    if candidate.get("mode") == "count_distinct":
        # The metric measures agreement with the selected records. Keep the filter
        # in the candidate so readers can inspect exactly which records were counted.
        metric["name"] = "图读与源表计数一致率"
    excel_csv = workbook_candidates.standard_csv(standard_rows)
    return {"status": "ready" if metric["state"] == "complete" else "review", "source_range_complete": range_complete,
            "intermediate_json": _intermediate_json(chart_info, chart_rows, candidate=candidate),
            "chart": chart_info, "chart_rows": chart_rows,
            "candidate": candidate, "candidates": [], "candidate_count": 1,
            "selection_source": selected_by,
            "standard_rows": standard_rows,
            "standard_csv": excel_csv, "excel_csv": excel_csv,
            "chart_csv": chart_data_csv(chart_rows),
            "comparison": comparison, "metric": metric, "diagnostics": diagnose(chart_info, chart_rows, comparison),
            "scope_note": "视觉模型仅读取图像；Python 读取标准值、对齐并计算指标，原图与工作簿不会被修改。"}


def chart_data_csv(rows):
    """Export image-derived rows only; never include answer data or source cells."""
    import csv
    import io as _io
    out = _io.StringIO(newline="")
    writer = csv.writer(out)
    columns = ("index", "chart_id", "chart_title", "chart_type", "category", "series", "chart_value",
               "unit", "value_axis_title", "value_source", "position", "axis", "confidence", "status", "reason",
               "confidence_level", "tick_extrapolated")
    writer.writerow(columns)
    for row in rows:
        values = []
        for key in columns:
            value = row.get(key, "")
            if key == "tick_extrapolated":
                value = "true" if value is True else ""
            values.append(json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                          if isinstance(value, (dict, list)) else ("" if value is None else value))
        writer.writerow(values)
    return out.getvalue()
