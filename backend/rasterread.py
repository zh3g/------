"""Read vertical bars from a *pure bitmap* chart (no vector geometry).

The existing :mod:`backend.chartread` reads the PDF content stream (filled
rectangles, text spans, tick strokes).  That fails when a PDF has been
flattened to a single image, or when the input is a standalone PNG (the
PlotGround figures are exactly this).  This module deliberately uses **only
pixels**:

1. render/scale the image into a numeric RGB array;
2. find the plot frame / baseline from long dark horizontal and vertical runs;
3. find the y-axis tick rows from short dark strokes on the left of the frame;
4. OCR the tick labels (local RapidOCR, no network) to get their numeric
   values, or accept externally supplied ``tick_values`` (e.g. from a mapping
   profile or a synthetic generator's own annotation) for calibration only;
5. find bar tops by scanning upward from the baseline at each candidate column
   until the pixels stop being the bar fill;
6. convert bar-top rows to values with a least-squares fit over the ticks.

Nothing here consults a source workbook or a gold answer.  The returned
``uncertainty`` is derived from the tick spacing, the bar-top edge sharpness and
the disagreement between a colour scan and a darkness scan, so a caller can
report an honest read interval.

Public API
----------
``read_bars(image, *, tick_values=None, use_ocr=True, max_bars=40)`` -> dict
``read_pdf_page(pdf_path, page, roi=None, ...)`` -> dict (raster-only render)
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import numpy as np

try:  # Pillow is a declared dependency; keep the failure explicit.
    from PIL import Image
except ImportError as exc:  # pragma: no cover
    raise ImportError("rasterread needs Pillow") from exc

import pymupdf

from .util import parse_number


# --------------------------------------------------------------------------- #
# image plumbing
# --------------------------------------------------------------------------- #

def _as_array(image) -> np.ndarray:
    """Accept a path, PIL image, pymupdf Pixmap or ndarray -> float RGB array."""
    if isinstance(image, (str, bytes)) or hasattr(image, "__fspath__"):
        with Image.open(image) as im:
            return np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0
    if isinstance(image, Image.Image):
        return np.asarray(image.convert("RGB"), dtype=np.float32) / 255.0
    if isinstance(image, pymupdf.Pixmap):
        arr = np.frombuffer(image.samples, dtype=np.uint8)
        return arr.reshape(image.height, image.width, image.n)[:, :, :3].astype(np.float32) / 255.0
    arr = np.asarray(image, dtype=np.float32)
    if arr.max() > 1.5:
        arr = arr / 255.0
    return arr[:, :, :3]


def _is_light(rgb, light=0.86, sat=0.09) -> bool:
    return float(rgb.min()) >= light and float(rgb.max() - rgb.min()) <= sat


def _dark_mask(arr: np.ndarray, threshold=0.42) -> np.ndarray:
    """Pixels dark enough to be axis lines / ticks / text."""
    return arr.mean(axis=2) < threshold


def _saturated_mask(arr: np.ndarray, threshold=0.10) -> np.ndarray:
    """Coloured (non-grey) pixels, typical of bar fills."""
    spread = arr.max(axis=2) - arr.min(axis=2)
    return spread > threshold


# --------------------------------------------------------------------------- #
# geometry: frame, baseline, ticks
# --------------------------------------------------------------------------- #

def _long_runs(mask: np.ndarray, axis: int, min_fraction: float, window=None):
    """Rows/columns with a long *consecutive* dark run (>= min_fraction).

    A whole-row count is unreliable on a composite figure: the plot may occupy
    only one of several panels.  A consecutive run of ``window`` pixels is a
    much stronger signal for an axis / baseline / frame stroke.
    """
    length = mask.shape[1] if axis == 1 else mask.shape[0]
    need = max(12, int(min_fraction * length))
    limit = need if window is None else max(need, int(window))
    out = []
    if axis == 1:
        for i in range(mask.shape[0]):
            row = mask[i]
            if _max_run(row) >= limit:
                out.append(int(i))
    else:
        for j in range(mask.shape[1]):
            col = mask[:, j]
            if _max_run(col) >= limit:
                out.append(int(j))
    return out


def _max_run(bits):
    best = cur = 0
    for flag in bits:
        cur = cur + 1 if flag else 0
        if cur > best:
            best = cur
    return best


def _groups(values, tol=3):
    groups = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] <= tol:
            groups[-1].append(value)
        else:
            groups.append([value])
    return groups


def _cluster(values, tol=3):
    return [sum(g) / len(g) for g in _groups(values, tol)]


@dataclass
class Frame:
    left: float
    right: float
    top: float
    bottom: float          # baseline row (y grows downward)

    @property
    def height(self):
        return self.bottom - self.top

    @property
    def width(self):
        return self.right - self.left


def _find_frame(arr: np.ndarray, roi=None) -> Frame | None:
    """Locate the plot frame: the lowest long dark row + a long dark column."""
    if roi is not None:
        x0, y0, x1, y1 = [int(round(v)) for v in roi]
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(arr.shape[1], x1), min(arr.shape[0], y1)
        sub = arr[y0:y1, x0:x1]
        offx, offy = x0, y0
    else:
        sub, offx, offy = arr, 0, 0
    dark = _dark_mask(sub, threshold=0.55)
    h, w = dark.shape
    if h < 40 or w < 40:
        return None

    raw_rows = _long_runs(dark, axis=1, min_fraction=0.22)
    run_lengths = {i: _max_run(dark[i]) for i in range(dark.shape[0])}
    rows = []
    for group in _groups(raw_rows, tol=3):
        best = max(group, key=lambda y: run_lengths.get(y, 0))
        rows.append(float(best))
    # A composite figure's chart occupies one panel, so its frame line is far
    # shorter than the full image width.  Keep the *longest* detected lines and
    # require only that they reach a modest fraction of the image; the tick
    # calibration below (OCR numeric ladder / supplied values) is what proves
    # the chosen frame really is an axis.
    best_run = max(run_lengths.values(), default=0)
    wide = max(0.18 * w, 0.55 * best_run)
    rows = [r for r in rows if run_lengths.get(int(round(r)), 0) >= wide]
    cols = _cluster(_long_runs(dark, axis=0, min_fraction=0.30), tol=3)
    if not rows:
        return None
    # baseline: the lowest wide frame line; ceiling: the highest one with a
    # credible vertical span.  Both were already width-filtered above.
    credible = list(rows)
    baseline = max(credible)
    if baseline > h - 8 and len(rows) >= 2:
        baseline = max(r for r in rows if r <= h - 8)
    ceilings = [r for r in credible if baseline - r >= 0.25 * h]
    top = min(ceilings) if ceilings else (
        min(r for r in rows if r < baseline) if any(r < baseline for r in rows)
        else max(0.0, baseline - 0.80 * h))
    if cols:
        # the y-axis is the leftmost long column inside the plot band
        left_candidates = [c for c in cols if c <= 0.55 * w]
        left = min(left_candidates) if left_candidates else min(cols)
        right = max(cols)
    else:
        left, right = 0.08 * w, 0.95 * w
    if right - left < 0.35 * w:
        right = 0.95 * w
    if baseline - top < 30:
        return None
    return Frame(left + offx, right + offx, top + offy, baseline + offy)


def _tick_rows(arr: np.ndarray, frame: Frame):
    """Short horizontal strokes to the left of / at the y-axis: major tick rows."""
    dark = _dark_mask(arr, threshold=0.55)
    y0, y1 = int(max(0, frame.top - 14)), int(min(arr.shape[0], frame.bottom + 4))
    x_start = int(max(0, frame.left - 34))
    x_end = int(min(arr.shape[1], frame.left + 14))
    # A tick stroke is a short horizontal line: an isolated spike in the dark
    # pixel count per gutter row.  Subtract a wide-window median so the
    # continuous axis line / digit glyphs do not create hundreds of false
    # peaks, then keep local maxima separated by >= 8px.
    profile = dark[y0:y1, x_start:x_end].sum(axis=1).astype(float)
    if profile.size < 8:
        return []
    pad = 12
    padded = np.pad(profile, (pad, pad), mode="edge")
    baseline = np.median(np.lib.stride_tricks.sliding_window_view(
        padded, 2 * pad + 1), axis=1)
    excess = np.maximum(0.0, profile - baseline)
    threshold = max(2.0, 0.10 * float(excess.max()))
    peaks, last = [], -100
    for i, v in enumerate(excess):
        y = y0 + i
        if v < threshold or y - last < 8:
            continue
        # local maximum within +-2 rows; a plateau is accepted at its start
        lo, hi = max(0, i - 2), min(len(excess), i + 3)
        if v < float(excess[lo:hi].max()):
            continue
        if v == float(excess[lo:hi].max()) and i > lo and excess[i - 1] == v:
            continue
        peaks.append(y)
        last = y
    rows = _cluster(peaks, tol=4)
    # The highest/lowest long frame line often IS a tick (0 / vmax).  When the
    # caller supplied tick values, the number of strokes must match them; if a
    # frame edge is missing from the tick-stroke list, add it back.
    return rows


# --------------------------------------------------------------------------- #
# OCR of tick labels (local, optional)
# --------------------------------------------------------------------------- #

_NUM_TEXT = re.compile(r"^\s*[+\-−–]?\s*\d[\d,\s]*\.?\d*\s*[%‰]?\s*$")


def _ocr_tick_values(arr: np.ndarray, frame: Frame):
    """Return [(row, value)] from OCR text left of the y-axis, or [].

    Real composite figures contain several panels, so OCR returns tick labels
    from *different* axes.  Keep the largest coherent arithmetic run (roughly
    constant row spacing + monotonic values) and reject a mixed set.  When the
    tight gutter crop is too small, fall back to a full-image OCR ladder.
    """
    try:
        from .ocr_engine import recognize
    except Exception:
        return []
    h, w = arr.shape[:2]
    y0 = int(max(0, frame.top - 10))
    y1 = int(min(h, frame.bottom + 10))
    x0 = int(max(0, frame.left - 150))
    x1 = int(min(w, frame.left + 2))
    found = []
    if x1 - x0 >= 8 and y1 - y0 >= 8:
        crop = (arr[y0:y1, x0:x1] * 255).astype(np.uint8)
        scale = 2 if (x1 - x0) < 100 else 1
        if scale != 1:
            crop = np.asarray(Image.fromarray(crop).resize(
                ((x1 - x0) * scale, (y1 - y0) * scale), Image.BILINEAR))
        try:
            results, _ = recognize(crop[:, :, ::-1])
        except Exception:
            results = None
        for points, text, confidence in results or []:
            clean = str(text).strip()
            if not _NUM_TEXT.match(clean) or float(confidence) < 0.45:
                continue
            value = parse_number(clean.replace("\u2212", "-").replace("\u2013", "-"))
            if value is None:
                continue
            xs = [p[0] / scale + x0 for p in points]
            ys = [p[1] / scale + y0 for p in points]
            if max(xs) > frame.right - 8:
                continue
            found.append((sum(ys) / len(ys), value))
    found.sort()
    chain = _largest_arithmetic_run(found)
    if len(chain) >= 2:
        return chain
    return _ocr_full_image_ladder(arr, frame)


def _ocr_full_image_ladder(arr: np.ndarray, frame: Frame):
    """OCR the whole figure once; keep the longest numeric value ladder."""
    try:
        from .ocr_engine import recognize
        results, _ = recognize((arr * 255).astype(np.uint8)[:, :, ::-1])
    except Exception:
        return []
    found = []
    for points, text, confidence in results or []:
        clean = str(text).strip()
        if not _NUM_TEXT.match(clean) or float(confidence) < 0.45:
            continue
        value = parse_number(clean.replace("\u2212", "-").replace("\u2013", "-"))
        if value is None:
            continue
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
        cx = (min(xs) + max(xs)) / 2.0
        # keep labels in the left half of the plot (y-axis gutter / panel left)
        if cx > max(0.62 * arr.shape[1], frame.left + 0.6 * frame.width):
            continue
        found.append((sum(ys) / len(ys), value))
    found.sort()
    return _largest_arithmetic_run(found)


def _largest_arithmetic_run(found):
    """Longest subset with roughly constant row spacing and monotonic values."""
    best = []
    n = len(found)
    for start in range(n):
        for sign in (1, -1):
            chain = [found[start]]
            for j in range(start + 1, n):
                last = chain[-1]
                gap = found[j][0] - last[0]
                if gap < 8 or (found[j][1] - last[1]) * sign <= 0:
                    continue
                if len(chain) >= 2:
                    prev = chain[-1][0] - chain[-2][0]
                    if prev > 0 and abs(gap - prev) > 0.55 * prev:
                        continue
                chain.append(found[j])
            if len(chain) > len(best):
                best = chain
    return best if len(best) >= 2 else []


def _calibrate(tick_rows, tick_values, ocr_ticks=None):
    """Least-squares fit value = scale*row + intercept.

    ``tick_values`` are supplied by the caller (profile/synthetic annotation) or
    derived by OCR.  Rows come from pixels.  Returns (scale, intercept,
    residual, tick_pairs).
    """
    pairs = []
    if tick_values:
        # Caller-supplied values (profile / synthetic annotation): pair them
        # with the *detected* tick rows, top -> bottom.
        values = [float(v) for v in tick_values]
        rows = list(tick_rows)
        if len(rows) == len(values) and len(values) >= 2:
            pairs = list(zip(rows, values))
        elif len(rows) > len(values) >= 2:
            idx = [round(i * (len(rows) - 1) / (len(values) - 1)) for i in range(len(values))]
            pairs = [(rows[i], values[j]) for j, i in enumerate(idx)]
    if not pairs and ocr_ticks and len(ocr_ticks) >= 2:
        # OCR gives both the row and the numeric label for each tick; calibrate
        # directly from them (the rows are image evidence, not source data).
        pairs = [(float(r), float(v)) for r, v in ocr_ticks]
    if len(pairs) < 2:
        return None
    n = len(pairs)
    sx = sum(p[0] for p in pairs)
    sy = sum(p[1] for p in pairs)
    sxx = sum(p[0] ** 2 for p in pairs)
    sxy = sum(p[0] * p[1] for p in pairs)
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-9:
        return None
    scale = (n * sxy - sx * sy) / denom
    intercept = (sy - scale * sx) / n
    if not math.isfinite(scale) or abs(scale) < 1e-12:
        return None
    residual = max(abs(scale * r + intercept - v) for r, v in pairs)
    return scale, intercept, residual, pairs


# --------------------------------------------------------------------------- #
# bar detection (pure raster)
# --------------------------------------------------------------------------- #

def _bar_columns(arr: np.ndarray, frame: Frame, min_width=6, max_bars=40,
                 tick_values_supplied=False):
    """Column ranges whose fill differs from background above the baseline."""
    h, w = arr.shape[:2]
    y_probe = int(max(0, min(arr.shape[0] - 1, frame.bottom - max(4.0, 0.03 * frame.height))))
    x0 = int(max(0, min(arr.shape[1] - 1, frame.left + 2)))
    x1 = int(min(arr.shape[1], max(x0 + 1, frame.right - 1)))
    probe_rows = arr[max(0, y_probe - 5): y_probe + 1, x0:x1]
    band = np.asarray(probe_rows, dtype=np.float32).mean(axis=(0, 2))  # (w,)
    # A bar column is a stable dark/coloured vertical run in the probe band.
    band_dark = (probe_rows.mean(axis=2) < 0.82).mean(axis=0)
    sat = np.asarray(_saturated_mask(probe_rows), dtype=bool).mean(axis=0)
    filled = (band_dark > 0.55) | (sat > 0.4)
    runs, start = [], None
    for i, flag in enumerate(filled):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= min_width:
                runs.append((start + x0, i + x0))
            start = None
    if start is not None and len(filled) - start >= min_width:
        runs.append((start + x0, len(filled) + x0))
    # merge neighbours split by a thin anti-aliased seam, then split any run
    # that is much wider than the median bar (adjacent bars touching).
    merged = []
    for a, b in runs:
        if merged and a - merged[-1][1] <= 3:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    merged = [(a, b) for a, b in merged if b - a >= min_width]
    if len(merged) >= 2:
        widths = sorted(b - a for a, b in merged)
        typical = widths[len(widths) // 2]
        split = []
        for a, b in merged:
            w = b - a
            if w > 1.8 * typical:
                n = max(2, int(round(w / typical)))
                step = w / n
                for k in range(n):
                    split.append((a + k * step, a + (k + 1) * step))
            else:
                split.append((a, b))
        merged = split
    if len(merged) <= 1 and runs and tick_values_supplied:
        # A single wide fill (one bar, or several touching bars with the same
        # dark colour).  Split it into equal slots; bar_index selects a target.
        a, b = max(runs, key=lambda r: r[1] - r[0])
        w = b - a
        n = max(1, min(12, int(round(w / max(12.0, 0.08 * frame.width)))))
        step = w / n
        merged = [(a + k * step, a + (k + 1) * step) for k in range(n)]
    merged = [(a, b) for a, b in merged
              if b - a >= min_width and b - a <= 0.42 * frame.width]
    return merged[:max_bars]


def _still_dark_above(arr, row, x, top_cap):
    """Whether the bar fill continues a few rows above a light anomaly."""
    xs = range(max(0, x - 1), min(arr.shape[1], x + 2))
    lo = max(int(top_cap), row - 4)
    band = arr[lo:row, list(xs)].mean(axis=(0, 1))
    return float(np.mean(band)) < 0.75


def _short_dark_streak(arr, row, x, span=9):
    """True when the dark pixels around (row,x) form a short isolated streak."""
    lo, hi = max(0, x - span), min(arr.shape[1], x + span + 1)
    dark = arr[max(0, row - 1):row + 2, lo:hi].mean(axis=2) < 0.45
    return 0 < int(dark.sum()) <= 0.55 * dark.size


def _bar_top(arr: np.ndarray, frame: Frame, x_center: int, dark: bool,
             ref_row: int | None = None):
    """Scan upward from just above the baseline to the first background row."""
    y = int(frame.bottom - 3)
    x = int(round(x_center))
    x = max(0, min(arr.shape[1] - 1, x))

    # sample a 3px horizontal median to survive a 1px error-bar / text overlay
    def colour(row):
        xs = range(max(0, x - 1), min(arr.shape[1], x + 2))
        return np.median(np.stack([arr[row, xi] for xi in xs]), axis=0)

    top_cap = int(max(0, frame.top - 2))
    if ref_row is not None:
        # The probe row is *inside* the bar, so anything above it that turns
        # into background is the bar top.  Never scan past the frame ceiling.
        y = int(min(frame.bottom - 3, max(top_cap + 1, ref_row)))
        top_cap = int(max(0, frame.top - 2))
    ref = colour(y)
    if dark:
        is_bg = lambda c: float(np.mean(c)) > 0.80
    else:
        is_bg = lambda c: _is_light(c) or (float(np.max(c) - np.min(c)) < 0.055
                                           and float(np.mean(c)) > 0.72)
    # A printed value label / axis annotation is a *short* dark streak, not the
    # bar.  Skip it by jumping over the annotation rows instead of ending the
    # scan.  The bar fill colour is the reference from the probe row.
    ref_mean = float(np.mean(ref))
    last = y
    row = y - 1
    while row > top_cap:
        c = colour(row)
        if is_bg(c):
            # A single light row inside an otherwise dark bar is anti-aliasing
            # at a value label / error-bar cap; skip at most 2 such rows before
            # declaring the bar top.
            if row > y - 12 and _still_dark_above(arr, row, int(x), top_cap):
                row -= 1
                continue
            break
        if not dark and float(np.max(c) - np.min(c)) < 0.14:
            if float(np.mean(c)) < 0.42 and _short_dark_streak(arr, row, int(x)):
                row -= 1
                continue
        if not dark and abs(float(np.mean(c) - ref_mean)) > 0.45:
            break
        last = row
        row -= 1
    return float(last)


@dataclass
class BarRead:
    index: int
    x0: float
    x1: float
    top: float
    bottom: float
    value: float | None = None
    alt_value: float | None = None
    edge_sharpness: float = 0.0
    fill_rgb: tuple = (0, 0, 0)

    def to_dict(self):
        return {
            "index": self.index,
            "rect": [round(self.x0, 2), round(self.top, 2),
                     round(self.x1, 2), round(self.bottom, 2)],
            "value": None if self.value is None else round(self.value, 4),
            "alt_value": None if self.alt_value is None else round(self.alt_value, 4),
            "edge_sharpness": round(self.edge_sharpness, 4),
            "fill_rgb": [round(float(c), 3) for c in self.fill_rgb],
        }


def _best_frame_fit(arr, ocr_ticks):
    """Try alternative frame hypotheses and keep the best OCR-ladder fit.

    Returns (scale, intercept, residual, frame, rows) or None.  Each hypothesis
    pairs the OCR value ladder with an evenly spaced row ladder inside a
    candidate vertical band; the band with the smallest fit residual wins.
    Both the values (OCR) and the rows (pixel geometry) remain image evidence.
    """
    if not ocr_ticks or len(ocr_ticks) < 2:
        return None
    h, w = arr.shape[:2]
    dark = _dark_mask(arr, threshold=0.55)
    raw = _long_runs(dark, axis=1, min_fraction=0.22)
    runs = {i: _max_run(dark[i]) for i in range(dark.shape[0])}
    edges = []
    for g in _groups(raw, tol=3):
        rep = max(g, key=lambda y: runs.get(y, 0))
        if runs.get(rep, 0) >= 0.18 * w:
            edges.append(float(rep))
    if len(edges) < 2:
        return None
    best = None
    for i, top in enumerate(edges):
        for bottom in edges[i + 1:]:
            if bottom - top < 0.18 * h:
                continue
            n = len(ocr_ticks)
            rows = [top + (bottom - top) * k / (n - 1) for k in range(n)]
            fit = _calibrate(rows, None, ocr_ticks)
            if fit is None:
                continue
            if best is None or fit[2] < best[2]:
                frame = Frame(float(_find_frame(arr).left) if _find_frame(arr) else 0.0,
                              float(w), top, bottom)
                best = (fit[0], fit[1], fit[2], frame, rows)
    return best


# --------------------------------------------------------------------------- #
# public entry
# --------------------------------------------------------------------------- #

def read_bars(image, *, tick_values=None, use_ocr=True, roi=None,
              max_bars=40, min_ticks=2) -> dict:
    """Read every bar from a bitmap chart.  Never raises on a non-chart image.

    Returns a dict with ``ok``, ``reason``, ``frame``, ``bars``, ``axis`` and
    ``uncertainty`` (an absolute value in *data units*, derived from pixels).
    """
    arr = _as_array(image)
    if arr.ndim != 3 or arr.shape[0] < 40 or arr.shape[1] < 40:
        return {"ok": False, "reason": "image_too_small", "bars": []}
    frame = _find_frame(arr, roi)
    if frame is None:
        return {"ok": False, "reason": "no_plot_frame", "bars": []}
    rows = _tick_rows(arr, frame)
    ocr = _ocr_tick_values(arr, frame) if (use_ocr and not tick_values) else []
    estimated = False
    if tick_values:
        # The frame's long top/bottom lines are the extreme tick rows.  Match
        # the detected short-stroke rows to the caller's values by *position*:
        # use the two nearest strokes to the frame edges plus evenly spaced
        # interior rows.  A frame edge that has no nearby stroke is still a
        # legitimate tick row (the baseline/ceiling are drawn as long lines).
        n = len(tick_values)
        edges = [float(frame.top), float(frame.bottom)]
        inner = [r for r in rows if all(abs(r - e) > 8 for e in edges)]
        if n == 2:
            rows = [edges[0], edges[1]]
        elif n >= 3:
            # Prefer *detected* interior strokes, but only when their spacing
            # is consistent with an evenly spaced value ladder.  A composite
            # figure's stray label strokes would otherwise shift the middle
            # tick and invalidate the axis fit.
            good = []
            for r in sorted(inner):
                expected = edges[0] + (edges[1] - edges[0]) * (len(good) + 1) / (n - 1)
                if abs(r - expected) <= 0.20 * (edges[1] - edges[0]) / (n - 1):
                    good.append(r)
                if len(good) >= n - 2:
                    break
            if len(good) == n - 2:
                rows = [edges[0]] + good + [edges[1]]
            else:
                rows = [edges[0] + (edges[1] - edges[0]) * i / (n - 1)
                        for i in range(n)]
                estimated = True
        if len(rows) != n:
            rows = [frame.top + (frame.bottom - frame.top) * i / (n - 1)
                    for i in range(n)]
            estimated = True
    fit = _calibrate(rows, tick_values, ocr)
    # When the OCR ladder comes from a full-image scan it may belong to a
    # *different panel* than the located frame.  Before giving up, try each
    # candidate frame independently and keep the one whose (row,value) ladder
    # has the smallest fit residual.  That is a general multi-panel strategy:
    # pick the panel whose own axis is internally consistent.
    if fit is not None and not tick_values:
        _, _, residual0, _ = fit
        span0 = abs(max(v for _, v in ocr) - min(v for _, v in ocr)) if ocr else 0.0
        if span0 > 0 and residual0 > 0.06 * span0:
            better = _best_frame_fit(arr, ocr)
            if better is not None and better[2] < residual0:
                frame = better[3]
                rows = better[4]
                fit = _calibrate(rows, None, ocr)
    if fit is None:
        return {"ok": False, "reason": "axis_not_calibrated",
                "frame": _frame_dict(frame), "tick_rows": rows,
                "ocr_ticks": ocr, "bars": []}
    scale, intercept, residual, pairs = fit
    # A large fit residual means the detected tick rows do not describe an
    # evenly spaced linear axis (mixed panels / a mislocated frame).  Refuse to
    # emit a number rather than reporting a falsely precise reading.
    span = abs(max(float(v) for _, v in pairs) - min(float(v) for _, v in pairs))
    if span > 0 and residual > 0.06 * span:
        return {"ok": False, "reason": "axis_fit_residual_too_large",
                "frame": _frame_dict(frame), "tick_rows": rows,
                "axis": _axis_dict(scale, intercept, residual, pairs),
                "residual": round(residual, 4), "span": round(span, 4),
                "bars": []}

    # Work inside the *axis*, not the outer figure frame.  On composite
    # figures the frame may enclose several panels / a caption / a legend; the
    # tick rows themselves define the baseline (lowest-value row) and ceiling
    # (highest-value row).  Both come from image evidence (OCR labels or
    # caller-supplied tick values paired with detected pixel rows).
    v_by_row = sorted(pairs, key=lambda p: p[0])
    top_row = min(r for r, _ in v_by_row)
    bottom_row = max(r for r, _ in v_by_row)
    if bottom_row - top_row < 12:
        return {"ok": False, "reason": "axis_too_short",
                "frame": _frame_dict(frame), "bars": []}
    axis_frame = Frame(float(frame.left), float(frame.right), float(top_row),
                       float(bottom_row))

    columns = _bar_columns(arr, axis_frame, max_bars=max_bars,
                           tick_values_supplied=bool(tick_values))
    if not columns:
        return {"ok": False, "reason": "no_bars", "frame": _frame_dict(frame),
                "axis": _axis_dict(scale, intercept, residual, pairs), "bars": []}
    bars = []
    for a, b in columns:
        cx = (a + b) / 2.0
        top_colour = _bar_top(arr, axis_frame, cx, dark=False)
        top_dark = _bar_top(arr, axis_frame, cx, dark=True)
        tops = [t for t in (top_colour, top_dark) if t is not None]
        if not tops:
            continue
        top = min(tops)
        value = scale * top + intercept
        alt = scale * (top_dark if top_dark is not None else top) + intercept
        probe = int(max(0, min(arr.shape[0] - 1, axis_frame.bottom - 5)))
        rgb = arr[probe, int(round(cx))]
        bars.append(BarRead(len(bars), float(a), float(b), top,
                            float(axis_frame.bottom), value, alt,
                            abs(top_colour - top_dark) if top_dark is not None else 0.0,
                            tuple(rgb)))
    if not bars:
        return {"ok": False, "reason": "no_bars", "frame": _frame_dict(frame),
                "axis": _axis_dict(scale, intercept, residual, pairs), "bars": []}
    # uncertainty: half a pixel of bar-top ambiguity + fit residual +
    # colour/dark edge disagreement.  A whole tick gap is NOT used: the bar top
    # is localised to ~1px and the scale is fitted over all ticks.
    if len(pairs) >= 2:
        gaps = [abs(pairs[i + 1][0] - pairs[i][0]) for i in range(len(pairs) - 1)]
        tick_gap = min(g for g in gaps if g > 1) if any(g > 1 for g in gaps) else 0.0
    else:
        tick_gap = 0.0
    edge = max((b.edge_sharpness for b in bars), default=0.0)
    uncertainty = abs(scale) * (0.5 + 0.02 * tick_gap + 0.25 * edge) + residual
    return {
        "ok": True,
        "reason": "ok",
        "frame": _frame_dict(frame),
        "axis": _axis_dict(scale, intercept, residual, pairs),
        "tick_rows": [round(r, 2) for r in rows],
        "bars": [b.to_dict() for b in bars],
        "uncertainty": round(float(uncertainty), 4),
        "method": "raster-only",
        "ocr_used": bool(ocr and not tick_values),
        "tick_rows_estimated": estimated,
    }


def _frame_dict(f: Frame):
    return {"left": round(f.left, 2), "right": round(f.right, 2),
            "top": round(f.top, 2), "bottom": round(f.bottom, 2),
            "width": round(f.width, 2), "height": round(f.height, 2)}


def _axis_dict(scale, intercept, residual, pairs):
    return {"scale": round(scale, 6), "intercept": round(intercept, 4),
            "residual": round(residual, 5),
            "ticks": [{"row": round(r, 2), "value": round(v, 4)} for r, v in pairs],
            "tick_values": [round(v, 4) for _, v in pairs]}


def read_pdf_page(pdf_path, page_number, roi=None, *, tick_values=None,
                  use_ocr=True, zoom=3.0, max_bars=40) -> dict:
    """Raster-only read of one PDF page (or a normalised ROI on it).

    ``roi`` may be given in page points ``(x0,y0,x1,y1)`` or as normalised
    0..1 coordinates.  The page is rendered at ``zoom`` and the resulting
    bitmap is the *only* evidence consulted -- this is the strategy for PDFs
    that were flattened to a pure image, where ``chartread.read_region_bar``
    (which needs vector strokes) returns ``None``.  When a definite axis cannot
    be found at the requested zoom, the render is retried at lower and higher
    zooms (a thin axis stroke can vanish under downsampling).
    """
    zooms = [zoom, max(1.0, zoom / 2.0), zoom * 1.5, zoom * 2.0]
    best = None
    for z in zooms:
        doc = pymupdf.open(pdf_path)
        try:
            page = doc.load_page(int(page_number) - 1)
            clip = None
            if roi is not None:
                vals = [float(v) for v in roi]
                if all(0.0 <= v <= 1.0 for v in vals):
                    vals = [vals[0] * page.rect.width, vals[1] * page.rect.height,
                            vals[2] * page.rect.width, vals[3] * page.rect.height]
                clip = pymupdf.Rect(*vals) & page.rect
            pix = page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip,
                                  colorspace=pymupdf.csRGB, alpha=False)
        finally:
            doc.close()
        result = read_bars(pix, tick_values=tick_values, use_ocr=use_ocr,
                           max_bars=max_bars)
        result["page"] = int(page_number)
        result["zoom"] = z
        result["clip"] = [round(v, 2) for v in clip] if clip is not None else None
        if result.get("ok"):
            return result
        if best is None or _failure_rank(result) < _failure_rank(best):
            best = result
    return best or {"ok": False, "reason": "no_render", "page": int(page_number)}


def _failure_rank(result):
    # A confidently-calibrated axis that is rejected for a large residual is a
    # more informative (and more trustworthy) outcome than a frame that was
    # never found at all; prefer keeping it for the report.
    order = {"ok": 0, "no_bars": 1, "axis_too_short": 2,
             "axis_fit_residual_too_large": 2.5, "axis_not_calibrated": 3,
             "no_plot_frame": 4, "image_too_small": 5}
    return order.get(result.get("reason"), 6)
