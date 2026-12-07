"""Locked single-sample chart-reading demo (s0338).

This demo is deliberately *not* a generic file interface.  One dataset sample
is hard-locked: ``数据集/figures/671404v1_fig1.png`` plus its original workbook
``数据集/source/671404_file02.xlsx``.  The sample was manually inspected: the
question targets panel H, the red "Up" bar of the "Alpha" group.  The old bench
prediction (value 102.18, rect y=1279..1425) did **not** cover the real bar top,
so it is *not* used here.  A human limited the search to the panel-H lower-right
window; the program then measures the bar and the axis entirely from pixels.

Isolation contract
------------------
* Prediction sees ONLY the image and a Chinese question.  It never reads the
  gold JSON, the recipe, the source workbook, or any scored benchmark output.
* Scoring reads the original workbook, recomputes the target value from an
  explicit, human-verified cell range/rule (count non-empty gene names), and
  cross-checks that count against the annotation.  The number is *not* written
  into the code as a constant.
* The only metric shown is the ±5% hit for this ONE annotated target: 0% or
  100% (near-zero absolute rule follows chartaudit.bench: ABS5=0.05).

No network, no keys, no new dependencies (Pillow / numpy / openpyxl / RapidOCR
are already used by the project).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image
from openpyxl import load_workbook

from . import config

# --------------------------------------------------------------------------- #
# Locked sample (no public path parameters anywhere)
# --------------------------------------------------------------------------- #

SAMPLE_ID = "s0338"
PAPER_ID = "d9ec203d-72ec-1014-a5c6-cc1819ab92d5"
FIGURE_REL = "figures/671404v1_fig1.png"
SOURCE_REL = "source/671404_file02.xlsx"
SHEET = "S1D"
# Verified from the workbook: row 1 = section header, row 2 = group header,
# column A = Shared Upregulated Genes / Alpha.  Value = count of non-empty
# gene-name cells below the header.  Column E is the down-regulated Alpha group
# and must NOT be used for this target.
RULE_RANGE = "A3:A108"
RULE_COLUMN = 1
RULE_FIRST_ROW = 3

QUESTION_ZH = (
    "图 1 面板 H 中，Alpha 组的 “Up”（红色）柱子数值是多少？"
    "（纵轴：Shared DEGs）"
)

# Human-limited demonstration ROI.  This is the ONLY manual restriction:
# panel H lower-right, covering the Alpha red bar and its y-axis tick labels.
# All bar-top and tick positions inside it are found programmatically from
# pixels.  Coordinates are in the original 1442x1600 image.
ROI = {
    "bar_x0": 1147, "bar_x1": 1231,
    "bar_y0": 1100, "bar_y1": 1450,
    "axis_x0": 1080, "axis_x1": 1136,
    "tick_y0": 1160, "tick_y1": 1410,
}

# Keep the tolerance rule aligned with chartaudit.bench (方案 §4).
REL5 = 0.05
NEAR_ZERO = 1.0
ABS5 = 0.05


class DemoUnavailable(RuntimeError):
    """Locked dataset assets missing or unreadable."""


def _paths():
    root = config.REPO_ROOT / "数据集"
    fig = root / FIGURE_REL
    src = root / SOURCE_REL
    if not fig.is_file() or not src.is_file():
        raise DemoUnavailable("锁定的本地样例文件不存在：%s / %s" % (fig.name, src.name))
    return fig, src


# --------------------------------------------------------------------------- #
# Prediction: IMAGE + QUESTION ONLY (no gold, no recipe, no workbook)
# --------------------------------------------------------------------------- #

def _red_bar_top(arr: np.ndarray) -> dict:
    """Find the red bar column and its top row inside the locked ROI.

    Uses only colour pixels.  A second red band near the bottom of the image
    (legend / axis text) is excluded by the ROI's lower bound.
    """
    x0, x1 = ROI["bar_x0"], ROI["bar_x1"]
    y0, y1 = ROI["bar_y0"], ROI["bar_y1"]
    sub = arr[y0:y1, x0:x1]
    r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
    red = (r > 140) & (g < 90) & (b < 90)
    counts = red.sum(axis=1)
    rows = np.where(counts > max(12, 0.25 * (x1 - x0)))[0]
    if len(rows) == 0:
        raise DemoUnavailable("在限定窗口内未找到红色目标柱")
    # contiguous band with the largest number of red pixels
    bands = []
    start = prev = int(rows[0])
    for ry in rows[1:]:
        ry = int(ry)
        if ry > prev + 1:
            bands.append((start, prev))
            start = ry
        prev = ry
    bands.append((start, prev))
    band = max(bands, key=lambda t: int(counts[t[0]:t[1] + 1].sum()))
    top = y0 + band[0]
    bottom = y0 + band[1]
    xs = np.where(red[band[0]:band[1] + 1].any(axis=0))[0]
    return {
        "top_y": int(top),
        "baseline_y": int(bottom),
        "x0": int(x0 + xs.min()),
        "x1": int(x0 + xs.max()),
        "band_height_px": int(band[1] - band[0] + 1),
    }


def _tick_label_centers(arr: np.ndarray) -> list[dict]:
    """OCR the panel-H y-axis labels from the image, then compute row centers.

    RapidOCR is local and already a project dependency (via backend.ocr_engine).
    If OCR is unavailable the demo fails closed rather than guessing a value.
    """
    from backend.ocr_engine import recognize

    results = recognize(arr[:, :, ::-1])
    results = results[0] if isinstance(results, tuple) else results
    ticks = []
    x0, x1 = ROI["axis_x0"], ROI["axis_x1"]
    y0, y1 = ROI["tick_y0"], ROI["tick_y1"]
    for points, text, conf in results or []:
        label = str(text).strip()
        if not label.lstrip("-").isdigit():
            continue
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
        # axis label band only; exclude panel letters / other numbers
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            continue
        if float(conf) < 0.5:
            continue
        ticks.append({"label": int(label), "y": round(cy, 2),
                      "conf": round(float(conf), 3),
                      "box": [round(min(xs)), round(min(ys)),
                              round(max(xs)), round(max(ys))]})
    # de-duplicate by label, keep the highest-confidence box
    best = {}
    for t in ticks:
        if t["label"] not in best or t["conf"] > best[t["label"]]["conf"]:
            best[t["label"]] = t
    ordered = sorted(best.values(), key=lambda t: t["label"])
    if len(ordered) < 2:
        raise DemoUnavailable("限定窗口内 OCR 未读到足够的纵轴刻度")
    return ordered


def predict() -> dict:
    """Return the image-only reading. Gold/workbook are not touched here."""
    fig, _ = _paths()
    with Image.open(fig) as im:
        arr = np.asarray(im.convert("RGB"))
    bar = _red_bar_top(arr)
    ticks = _tick_label_centers(arr)
    # Least-squares calibration of tick row -> value.
    ys = np.array([t["y"] for t in ticks], dtype=float)
    vs = np.array([t["label"] for t in ticks], dtype=float)
    slope, intercept = np.polyfit(ys, vs, 1)
    value = float(slope * bar["top_y"] + intercept)
    # Conservative pixel uncertainty: half a tick interval + one row.
    spacing = float(np.median(np.diff(np.sort(ys)))) if len(ys) > 1 else 1.0
    value_step = abs(slope) * spacing
    uncertainty = round(value_step / 2.0 + abs(slope), 4)
    return {
        "status": "read",
        "method": "locked-roi-pixel-read",
        "value": round(value, 4),
        "uncertainty": uncertainty,
        "interval": [round(value - uncertainty, 4), round(value + uncertainty, 4)],
        "bar": bar,
        "ticks": ticks,
        "calibration": {"slope": round(float(slope), 6),
                        "intercept": round(float(intercept), 4),
                        "formula": "value = slope * y_top + intercept"},
        "image_size": {"width": int(arr.shape[1]), "height": int(arr.shape[0])},
        "selection_note": (
            "演示选样：人工只限定面板 H 右下目标窗口；"
            "柱顶、纵轴刻度与读数均由程序在该窗口内从像素自动测定，"
            "不使用旧 bench 输出（旧框未覆盖真实柱顶）。"
        ),
    }


# --------------------------------------------------------------------------- #
# Scoring: recompute from the ORIGINAL workbook (no gold JSON value)
# --------------------------------------------------------------------------- #

def score_from_source(prediction: dict) -> dict:
    """Derive the reference value from the original workbook, then compare."""
    _, src = _paths()
    wb = load_workbook(src, read_only=True, data_only=True)
    try:
        if SHEET not in wb.sheetnames:
            raise DemoUnavailable("源表缺少工作表 %s" % SHEET)
        ws = wb[SHEET]
        header = ws.cell(2, RULE_COLUMN).value
        if str(header).strip() != "Alpha":
            raise DemoUnavailable("S1D!A2 不是 Alpha 列头，拒绝取值")
        section = ws.cell(1, RULE_COLUMN).value
        if "Shared Upregulated" not in str(section or ""):
            raise DemoUnavailable("S1D!A1 不是 Shared Upregulated 分区，拒绝取值")
        values = [row[0] for row in ws.iter_rows(
            min_row=RULE_FIRST_ROW, max_row=108, min_col=RULE_COLUMN,
            max_col=RULE_COLUMN, values_only=True)]
        names = [str(v).strip() for v in values if v is not None and str(v).strip()]
        count = len(names)
    finally:
        wb.close()

    # Cross-check the annotation's structure without using its numeric value.
    # The annotation lives in outputs/cli-bench-dev/gold.json; we only verify
    # that recipe's sheet/column/aggregate match our verified rule, never read
    # ``value`` or ``computed_value`` for the displayed reference number.
    gold_path = config.REPO_ROOT / "outputs" / "cli-bench-dev" / "gold.json"
    annotation_check = "not_found"
    if gold_path.is_file():
        import json
        gold = json.loads(gold_path.read_text(encoding="utf-8")).get(SAMPLE_ID) or {}
        recipe = gold.get("recipe") or {}
        annotation_check = (
            "consistent" if (recipe.get("sheet") == SHEET
                             and recipe.get("column") == "Alpha"
                             and recipe.get("aggregate") == "count")
            else "mismatch"
        )

    pred = prediction["value"]
    abs_err = abs(pred - count) if pred is not None else None
    gold_abs = abs(count)
    rel_err = abs_err / gold_abs if abs_err is not None and gold_abs else None
    within5 = abs_err is not None and (
        abs_err <= ABS5 if gold_abs < NEAR_ZERO else rel_err <= REL5
    )

    return {
        "source_value": count,
        "source_unit": "Shared DEGs (非空基因名计数)",
        "source_evidence": {
            "file": SOURCE_REL,
            "sheet": SHEET,
            "range": RULE_RANGE,
            "rule": "统计 A3:A108 中非空基因名单元格数（不做任何硬编码读数）",
            "header": "S1D!A1 = Shared Upregulated Genes；S1D!A2 = Alpha",
            "sample_names": names[:3] + ["…"] + names[-2:],
        },
        "annotation_cross_check": annotation_check,
        "absolute_error": None if abs_err is None else round(abs_err, 4),
        "relative_error": None if rel_err is None else round(rel_err, 6),
        "within_5_percent": bool(within5),
        "metric": {
            "name": "该图已标注目标读数的 ±5% 达标率",
            "sample_count": 1,
            "target_count": 1,
            "value": 100.0 if within5 else 0.0,
            "display": "100% (1/1)" if within5 else "0% (0/1)",
            "note": "单点指标：命中即 100%，未命中或无法读出记 0%；"
                    "近零值按 bench 绝对误差阈值 ABS5=0.05。",
        },
    }


def build_payload() -> dict:
    """Full JSON payload for the locked demo page."""
    _paths()
    try:
        pred = predict()
    except DemoUnavailable as exc:
        pred = {"status": "miss", "value": None, "reason": str(exc)}
    scored = score_from_source(pred)
    return {
        "sample_id": SAMPLE_ID,
        "paper_id": PAPER_ID,
        "question": QUESTION_ZH,
        "question_original": (
            "In panel H, what is the value of the 'Up' (red) bar for 'Alpha'? "
            "(y-axis: 'Shared DEGs')"
        ),
        "figure_file": FIGURE_REL,
        "image_url": "/api/reading-demo/image",
        "prediction": pred,
        "reference": scored,
        "disclaimer": (
            "演示选样：从 cli-bench-dev 已有结果中挑选 s0338；"
            "人工核图确认旧预测框未对准红柱，故重新限定目标窗口并由程序实测。"
            "仅测这一个已标注目标，不代表整体准确率。"
        ),
    }
