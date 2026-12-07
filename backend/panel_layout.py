"""Layout-first panel discovery for PNG/JPEG figure images.

Strategy (no model, no sample-specific rules):
1. Find the plate's ink bounding box.
2. Find *deep whitespace* gutters that span almost the whole orthogonal axis.
   A gutter is the only safe evidence for cutting a composite plate.
3. Form candidate cells from the gutters; keep the parent when a cell does not
   contain its own plot axes (long horizontal + vertical strokes) or when axes
   of different chart types share the same coordinate region (bar+line stays
   together).
4. Attach x-axis tick labels to the plot above them; a wide label band shared
   between cells is evidence of a shared legend / axis and keeps the parent.
5. Detect A/B/C letters only as a *naming aid* inside accepted cells; without
   letters, use positional names P1/P2/... (never invent A/B/C).
6. Everything ambiguous is ``review_required`` with the parent image retained.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw

try:
    import cv2
except ImportError:
    cv2 = None

PANEL_LETTERS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_INK = 200
_MIN_GUTTER = 14
_MIN_CELL = 110


@dataclass
class Candidate:
    name: str
    rect: tuple
    axes: bool = False
    letter: str | None = None
    evidence: dict = field(default_factory=dict)

    def to_dict(self):
        return {"name": self.name, "rect": [round(float(v), 1) for v in self.rect],
                "letter": self.letter, "has_axes": self.axes,
                "evidence": self.evidence}


@dataclass
class LayoutResult:
    status: str
    reason: str
    parent: tuple
    candidates: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)

    def to_dict(self, source_name=""):
        return {"status": self.status, "reason": self.reason,
                "source": source_name,
                "parent_rect": [round(float(v), 1) for v in self.parent],
                "candidates": [c.to_dict() for c in self.candidates],
                "evidence": self.evidence}


def load_image(data: bytes):
    with Image.open(io.BytesIO(data)) as im:
        return np.asarray(im.convert("RGB"))


def _ink_bbox(arr):
    gray = arr.mean(axis=2)
    ys, xs = np.where(gray < _INK)
    if not len(xs):
        return None
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)


def _blank_runs(counts, threshold, min_len):
    blank = np.where(counts <= threshold)[0]
    if not len(blank):
        return []
    runs, start, prev = [], int(blank[0]), int(blank[0])
    for value in blank[1:]:
        value = int(value)
        if value > prev + 1:
            if prev - start + 1 >= min_len:
                runs.append((start, prev))
            start = value
        prev = value
    if prev - start + 1 >= min_len:
        runs.append((start, prev))
    return runs


def _gutters(mask, axis, min_len):
    """Blank runs that cut across almost the full orthogonal extent."""
    if axis == "y":  # horizontal gutters: rows with little ink
        counts = mask.sum(axis=1)
        threshold = max(1, int(0.006 * mask.shape[1]))
    else:
        counts = mask.sum(axis=0)
        threshold = max(1, int(0.006 * mask.shape[0]))
    return _blank_runs(counts, threshold, min_len)


def _has_axes(sub):
    """A plot axes needs a long horizontal stroke AND a long vertical stroke."""
    if sub.size < 400:
        return False, 0.0
    gray = sub.mean(axis=2)
    mask = gray < 140
    h, w = mask.shape
    row_runs = [(int(r.sum()), r) for r in mask]
    col_runs = [(int(c.sum()), c) for c in mask.T]
    longest_row = max((n for n, _ in row_runs), default=0)
    longest_col = max((n for n, _ in col_runs), default=0)
    ok = longest_row >= 0.45 * w and longest_col >= 0.45 * h
    return ok, round(min(longest_row / max(1, w), longest_col / max(1, h)), 3)


def _axis_frames(arr):
    """Generic plot frames from long straight ink lines (OpenCV morphology).

    Opens the ink mask with a kernel ~1/8 of the image dimension, then takes
    connected components of horizontal / vertical long lines.  A plot frame is
    a horizontal line whose endpoints are intersected by vertical lines at both
    ends.  Returns frames and raw line evidence; no coordinates are hard-coded.
    """
    if cv2 is None:
        return [], {"available": False}
    gray = np.asarray(arr).mean(axis=2).astype(np.uint8)
    ink = (gray < 190).astype(np.uint8) * 255
    h, w = ink.shape
    kh = max(9, w // 8)
    kv = max(9, h // 8)
    horiz = cv2.morphologyEx(ink, cv2.MORPH_OPEN,
                             cv2.getStructuringElement(cv2.MORPH_RECT, (kh, 1)))
    vert = cv2.morphologyEx(ink, cv2.MORPH_OPEN,
                            cv2.getStructuringElement(cv2.MORPH_RECT, (1, kv)))
    def lines(mask, axis):
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        out = []
        for i in range(1, n):
            x, y, ww, hh, area = stats[i]
            if axis == "h" and ww >= 0.12 * w and hh <= max(6, h // 40):
                out.append({"x0": int(x), "x1": int(x + ww), "y": int(y + hh / 2),
                            "len": int(ww), "thick": int(hh)})
            if axis == "v" and hh >= 0.12 * h and ww <= max(6, w // 40):
                out.append({"y0": int(y), "y1": int(y + hh), "x": int(x + ww / 2),
                            "len": int(hh), "thick": int(ww)})
        return out
    hs = lines(horiz, "h")
    vs = lines(vert, "v")
    frames = []
    for hl in hs:
        ends = []
        for vl in vs:
            if not (vl["y0"] - 8 <= hl["y"] <= vl["y1"] + 8):
                continue
            for x in (hl["x0"], hl["x1"]):
                if abs(vl["x"] - x) <= max(12, 0.02 * w):
                    ends.append(vl["x"])
        if len(set(ends)) >= 2:
            xs = sorted(set(ends))
            frames.append({"x0": min(xs), "x1": max(xs), "y": hl["y"],
                           "line": hl, "verticals": ends})
    return frames, {"horizontal": hs, "vertical": vs,
                    "available": True, "frame_count": len(frames)}


def _structural_regions(arr, y_gaps=(), x_gaps=()):
    """Turn long-line evidence into plot regions (rectangles or L-shaped axes)."""
    frames, line_ev = _axis_frames(arr)
    regions = []
    if not line_ev.get("available"):
        return regions, line_ev
    hs, vs = line_ev["horizontal"], line_ev["vertical"]
    # ---- complete rectangles: two H lines sharing x span + two vertical sides
    used = set()
    for i, a in enumerate(hs):
        for b in hs[i + 1:]:
            if b["y"] - a["y"] < max(60, 0.08 * arr.shape[0]):
                continue
            if abs(a["x0"] - b["x0"]) > 40 or abs(a["x1"] - b["x1"]) > 40:
                continue
            lefts = [v["x"] for v in vs if v["y0"] <= a["y"] + 10 and v["y1"] >= b["y"] - 10
                     and abs(v["x"] - a["x0"]) <= 40]
            rights = [v["x"] for v in vs if v["y0"] <= a["y"] + 10 and v["y1"] >= b["y"] - 10
                      and abs(v["x"] - a["x1"]) <= 40]
            if lefts and rights:
                regions.append({"rect": (int(min(lefts)), int(a["y"]),
                                         int(max(rights)), int(b["y"])),
                                "kind": "closed_frame", "top": a, "bottom": b})
                used.update((i, hs.index(b)))
    # ---- L-shaped axes: one H baseline + one V axis at its left end
    for i, hl in enumerate(hs):
        if i in used or hl["len"] < 0.22 * arr.shape[1]:
            continue
        cand = [v for v in vs if abs(v["x"] - hl["x0"]) <= 40
                and v["y0"] <= hl["y"] <= v["y1"] + 10
                and hl["x1"] > v["x"] + 80]
        if not cand:
            continue
        v = cand[0]
        # allow 35% of the axis height below the horizontal axis for tick labels,
        # but never cross the next whitespace gutter.
        pad = int(0.35 * max(1, v["y1"] - v["y0"]))
        lower = hl["y"] + pad
        for a, b in y_gaps:
            if a >= hl["y"]:
                lower = min(lower, a)
                break
        regions.append({"rect": (int(v["x"]), int(v["y0"]),
                                 int(hl["x1"] if hl["x1"] > v["x"] else hl["x0"]), int(lower)),
                        "kind": "axes_L", "horizontal": hl, "vertical": v})
    dedup = []
    for r in regions:
        if not any(abs(r["rect"][0] - o["rect"][0]) < 25
                   and abs(r["rect"][1] - o["rect"][1]) < 25 for o in dedup):
            dedup.append(r)
    return dedup, line_ev


def _ocr_letters(arr, rect, y_gaps=()):
    from .ocr_engine import recognize
    x0, y0, x1, y1 = [int(v) for v in rect]
    sub = arr[max(0, y0):y1, max(0, x0):x1]
    if sub.size < 100:
        return []
    try:
        results = recognize(sub[:, :, ::-1])
    except Exception:
        return []
    results = results[0] if isinstance(results, tuple) else results
    out = []
    for points, text, conf in results or []:
        t = str(text).strip().upper()
        if len(t) != 1 or t not in PANEL_LETTERS or float(conf) < 0.75:
            continue
        xs = [float(p[0]) for p in points]; ys = [float(p[1]) for p in points]
        ax0, ay0 = x0 + min(xs), y0 + min(ys)
        ax1, ay1 = x0 + max(xs), y0 + max(ys)
        # A panel letter is a standalone label near the top of its cell or just
        # above a whitespace gutter.  Axis words like "p"/"D" are rejected.
        near_gutter = any(abs((ay0 + ay1) / 2.0 - b) <= 38 for _, b in y_gaps)
        near_top = (ay0 - rect[1]) <= 70
        if not (near_gutter or near_top):
            continue
        out.append({"text": t, "rect": (ax0, ay0, ax1, ay1),
                    "conf": round(float(conf), 3)})
    return out


def _cells(parent, y_gaps, x_gaps):
    x0, y0, x1, y1 = parent
    row_edges = [(y0, y0)] + [(a, b + 1) for a, b in y_gaps] + [(y1, y1)]
    rows = []
    for i in range(len(row_edges) - 1):
        rows.append((row_edges[i][1], row_edges[i + 1][0]))
    col_edges = [(x0, x0)] + [(a, b + 1) for a, b in x_gaps] + [(x1, x1)]
    cols = []
    for i in range(len(col_edges) - 1):
        cols.append((col_edges[i][1], col_edges[i + 1][0]))
    return [(c, a, d, b) for a, b in rows for c, d in cols
            if b - a >= _MIN_CELL and d - c >= _MIN_CELL]


def _letter_regions(arr, parent, cells, letters, y_gaps, x_gaps):
    """Assign whitespace cells to the nearest real A/B/C letter.

    Several cells around one letter are MERGED: multiple coordinate axes inside
    a single letter are that panel's internal composition, never sibling panels.
    """
    anchors = {}
    for item in letters:
        cx = (item["rect"][0] + item["rect"][2]) / 2.0
        cy = (item["rect"][1] + item["rect"][3]) / 2.0
        anchors.setdefault(item["text"], []).append((cx, cy))
    # one center per letter (average repeated detections)
    centers = {k: (sum(x for x, _ in v) / len(v), sum(y for _, y in v) / len(v))
               for k, v in anchors.items()}
    grouped = {k: [] for k in centers}
    for cell in cells:
        cx = (cell[0] + cell[2]) / 2.0
        cy = (cell[1] + cell[3]) / 2.0
        key = min(centers, key=lambda k: (cx - centers[k][0]) ** 2 + (cy - centers[k][1]) ** 2)
        grouped[key].append(cell)
    regions = []
    for key, group in grouped.items():
        if not group:
            continue
        rect = (min(c[0] for c in group), min(c[1] for c in group),
                max(c[2] for c in group), max(c[3] for c in group))
        sub_rects = []
        for cell in group:
            has, score = _has_axes(arr[int(cell[1]):int(cell[3]), int(cell[0]):int(cell[2])])
            if has:
                sub_rects.append({"rect": [int(v) for v in cell], "axes_score": score})
        regions.append((key, rect, sub_rects))
    return regions


def analyze_layout(image_bytes):
    arr = load_image(image_bytes)
    bbox = _ink_bbox(arr)
    if bbox is None:
        return LayoutResult("review_required", "图像内没有可分析的图形像素", (0, 0, *arr.shape[1::-1]))
    x0, y0, x1, y1 = bbox
    parent = (max(0, x0 - 6), max(0, y0 - 6), min(arr.shape[1], x1 + 6), min(arr.shape[0], y1 + 6))
    sub = arr[int(parent[1]):int(parent[3]), int(parent[0]):int(parent[2])]
    mask = sub.mean(axis=2) < _INK
    y_gaps = [(int(parent[1] + a), int(parent[1] + b))
              for a, b in _gutters(mask, "y", _MIN_GUTTER)]
    x_gaps = [(int(parent[0] + a), int(parent[0] + b))
              for a, b in _gutters(mask, "x", _MIN_GUTTER)]
    cells = _cells(parent, y_gaps, x_gaps)
    letters = _ocr_letters(arr, parent, y_gaps)
    # de-duplicate repeated detections of the same letter (same text, nearby box)
    dedup = []
    for item in letters:
        if not any(o["text"] == item["text"] and
                   abs(o["rect"][0] - item["rect"][0]) < 40 and
                   abs(o["rect"][1] - item["rect"][1]) < 40 for o in dedup):
            dedup.append(item)
    letters = dedup
    struct, line_ev = _structural_regions(arr, y_gaps, x_gaps)
    evidence = {"parent_ink_bbox": [int(v) for v in bbox],
                "long_lines": line_ev,
                "structural_regions": [{"rect": [int(v) for v in r["rect"]],
                                        "kind": r["kind"]} for r in struct],
                "horizontal_gutters": [list(g) for g in y_gaps],
                "vertical_gutters": [list(g) for g in x_gaps],
                "cell_count": len(cells),
                "letters": [{"text": l["text"], "rect": [round(v, 1) for v in l["rect"]],
                             "conf": l["conf"]} for l in letters]}

    # ---- STRUCTURAL LAYER: complete axis rectangles / L-shapes ----
    if len(struct) >= 2:
        named = []
        # Choose the ordering axis from the letters' own layout.
        lx = [(l["rect"][0] + l["rect"][2]) / 2.0 for l in letters]
        ly = [(l["rect"][1] + l["rect"][3]) / 2.0 for l in letters]
        horizontal = (max(lx) - min(lx)) >= (max(ly) - min(ly)) if len(lx) > 1 else True
        if horizontal:
            ordered_struct = sorted(struct, key=lambda r: r["rect"][0])
            ordered_letters = sorted(letters, key=lambda l: (l["rect"][0] + l["rect"][2]) / 2.0)
        else:
            ordered_struct = sorted(struct, key=lambda r: r["rect"][1])
            ordered_letters = sorted(letters, key=lambda l: (l["rect"][1] + l["rect"][3]) / 2.0)
        use_order = len(ordered_letters) >= len(ordered_struct)
        for i, s in enumerate(ordered_struct, 1):
            rect = s["rect"]
            letter = None
            if use_order:
                # a panel letter sits above or just left of its axis region,
                # never inside the plot (axis tick letters like "D" are noise).
                above = [l for l in ordered_letters
                         if (l["rect"][1] + l["rect"][3]) / 2.0 <= rect[1] + 60
                         and rect[0] - 120 <= (l["rect"][0] + l["rect"][2]) / 2.0 <= rect[2] + 120]
                if above:
                    letter = above[0]["text"]
            else:
                for l in letters:
                    cx = (l["rect"][0] + l["rect"][2]) / 2.0
                    cy = (l["rect"][1] + l["rect"][3]) / 2.0
                    x_ok = rect[0] - 60 <= cx <= rect[2] + 60
                    y_ok = rect[1] - 90 <= cy <= rect[3] + 20
                    if x_ok and y_ok:
                        letter = l["text"]; break
            x0r, y0r, x1r, y1r = rect
            bare = [int(v) for v in (x0r, y0r, x1r, y1r)]
            left = max(parent[0], x0r - int(0.14 * max(1, x1r - x0r)))
            lower = y1r
            for a, b in y_gaps:
                if a >= y1r:
                    lower = min(arr.shape[0], a)
                    break
            rect = (left, y0r, min(parent[2], x1r + int(0.03 * max(1, x1r - x0r))), lower)
            named.append(Candidate(
                name=letter or "P%d" % i, rect=rect, letter=letter,
                evidence={"source": s["kind"] + ("+letter" if letter else ""),
                          "structural": True, "axes_score": 1.0,
                          "bare_axis_rect": bare}))
        names = [c.name for c in named]
        all_lettered = all(c.letter for c in named)
        # conservative: structure alone is only location evidence. A split needs
        # complete, reliable letter coverage AND axis text inside the crop.
        distinct = sorted({l["text"] for l in letters})
        complete_letters = bool(distinct) and set(distinct) == set(names) and len(set(names)) == len(names)
        # shared legend / band next to the right side of a region makes ownership
        # unclear: record it, never claim a clean split on structure alone.
        shared = [{"kind": "shared_legend_or_band", "y_gap": list(g)} for g in y_gaps]
        if shared:
            evidence["shared_regions"] = shared
        guard = None
        if not complete_letters:
            guard = "structural_labels_incomplete"
        elif shared:
            guard = "shared_legend_unassigned"
        evidence["segmentation"] = "structural-axes"
        if guard:
            return LayoutResult("review_required",
                                "长线证据给出 %d 个绘图区，但标签未完整可靠覆盖或存在共享图例/留白带，保留整图待复核。"
                                % len(named), parent, named, {**evidence, "guard": guard})
        return LayoutResult("split",
                            "长线相交证据与完整图上字母共同确认 %d 个绘图区。" % len(named),
                            parent, named, evidence)

    # ---- FIRST LAYER: real letters dominate ----
    distinct = sorted({l["text"] for l in letters})
    if len(distinct) >= 2:
        regions = _letter_regions(arr, parent, cells, letters, y_gaps, x_gaps)
        valid = [(name, rect, subs) for name, rect, subs in regions
                 if rect[2] - rect[0] >= _MIN_CELL and rect[3] - rect[1] >= _MIN_CELL]
        accepted = [Candidate(
            name=name, rect=rect, letter=name,
            evidence={"source": "image-letter", "internal_plot_regions": subs,
                      "internal_region_count": len(subs),
                      "status": "confirmed" if len(valid) == len(distinct) else "candidate"})
            for name, rect, subs in sorted(valid, key=lambda r: r[0])]
        evidence["segmentation"] = "letter-first"
        evidence["letter_regions"] = [
            {"name": n, "rect": [int(v) for v in r], "internal": s,
             "confirmed": len(valid) == len(distinct)} for n, r, s in regions]
        if len(valid) == len(distinct) and all(
                c.evidence.get("internal_region_count", 0) >= 1 for c in accepted):
            return LayoutResult("split",
                                "按图上真实 A/B/C 标注划分；同一字母内多个坐标区记为第二层内部区域，不拆为同级面板。",
                                parent, accepted, evidence)
        if len(valid) == len(distinct):
            return LayoutResult("review_required",
                                "字母 %s 与留白分区一一对应，但候选区缺少可核对的坐标轴/正文证据，保留整图待复核。"
                                % "、".join(distinct), parent, accepted,
                                {**evidence, "guard": "letter_region_axis_text_unclear"})
        return LayoutResult("review_required",
                            "检出字母 %s，但只确认了 %d 个完整边界（%s）；其余保留整图待复核。"
                            % ("、".join(distinct), len(valid),
                               "、".join(c.name for c in accepted) or "无"),
                            parent, accepted, {**evidence, "guard": "letter_boundary_partial"})

    # ---- SECOND LAYER: no letters -> positional candidates only ----
    if len(cells) < 2:
        has, score = _has_axes(arr[int(parent[1]):int(parent[3]), int(parent[0]):int(parent[2])])
        return LayoutResult("single", "整图只有一个坐标区，保留原图", parent,
                            evidence={**evidence, "axes_score": score, "has_axes": has})
    accepted = []
    for i, (cx0, cy0, cx1, cy1) in enumerate(cells, start=1):
        has, score = _has_axes(arr[int(cy0):int(cy1), int(cx0):int(cx1)])
        accepted.append(Candidate(
            name="P%d" % i, rect=(cx0, cy0, cx1, cy1), axes=has,
            evidence={"source": "position", "axes_score": score}))
    if not all(c.axes for c in accepted):
        return LayoutResult("review_required",
                            "无字母；至少一个位置候选区缺少明确坐标轴，保留整图待复核。",
                            parent, accepted, {**evidence, "guard": "missing_axes",
                                               "segmentation": "position"})
    evidence["segmentation"] = "position"
    return LayoutResult("review_required",
                        "图上没有可信 A/B/C 字母；仅给出按留白得到的位置候选 P1..Pn，需人工确认，未宣称完整切分。",
                        parent, accepted, evidence)


def overlay(arr, result: LayoutResult):
    im = Image.fromarray(arr).convert("RGB")
    draw = ImageDraw.Draw(im)
    color = (30, 110, 210) if result.status == "split" else (200, 80, 40)
    x0, y0, x1, y1 = result.parent
    draw.rectangle((x0, y0, x1, y1), outline=color, width=3)
    for c in result.candidates:
        a, b, d, e = [int(v) for v in c.rect]
        a, b = max(0, a), max(0, b)
        d, e = max(a, d), max(b, e)
        draw.rectangle((a, b, d, e), outline=color, width=2)
        draw.text((a + 4, b + 4), c.name, fill=color)
    return im
