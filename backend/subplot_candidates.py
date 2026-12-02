"""Conservative, CPU-only subplot candidate generation for raster images and PDFs.

The detector proposes regions; it does not decide that a split is correct. It
uses long, intersecting chart-axis strokes (OpenCV when available), never white
blank runs as a standalone segmentation rule. A whole-image/page candidate is
always retained when the layout is ambiguous or no split evidence is found.

Public API:
    find_subplot_candidates(path_or_image, *, dpi=150) -> dict
    find_image_candidates(image, *, source_name=None) -> dict
    find_pdf_candidates(pdf_path, *, dpi=150) -> dict

Coordinates use normalized [x0, y0, x1, y1] in the source page/image, bounded
nominally to [0, 1]. PDF page numbers are one-based.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _review_candidate(name, box, *, source, page, confidence="low", flags=None):
    return {
        "id": name,
        "box": [round(float(v), 6) for v in box],
        "source": source,
        "page": page,
        "confidence": confidence,
        "review_required": True,
        "review_flags": list(flags or []),
    }


def _intersection_over_smaller(a, b):
    iw = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = iw * ih
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(1e-12, min(area_a, area_b))


def validate_candidates(candidates, image_size, *, min_fraction=0.015,
                        severe_overlap=0.70):
    """Return candidate copies with conservative geometry/content review flags.

    image_size is (width, height). Out-of-bounds input is not silently accepted;
    the returned box is clipped for safe display and carries an explicit flag.
    """
    width, height = image_size
    if width <= 0 or height <= 0:
        raise ValueError("image_size must contain positive width and height")
    result = []
    boxes = []
    for candidate in candidates:
        item = dict(candidate)
        item["review_flags"] = list(item.get("review_flags", []))
        box = [float(v) for v in item["box"]]
        if len(box) != 4:
            raise ValueError("candidate box must be [x0, y0, x1, y1]")
        if any(v < 0.0 or v > 1.0 for v in box):
            item["review_flags"].append("out_of_bounds")
            box = [min(1.0, max(0.0, v)) for v in box]
        if box[2] <= box[0] or box[3] <= box[1]:
            item["review_flags"].append("invalid_or_empty_box")
        if (box[2] - box[0]) * (box[3] - box[1]) < min_fraction:
            item["review_flags"].append("candidate_too_small")
        item["box"] = [round(v, 6) for v in box]
        item["review_flags"] = sorted(set(item["review_flags"]))
        item["review_required"] = bool(item["review_required"] or item["review_flags"])
        result.append(item)
        boxes.append(box)
    for i, item in enumerate(result):
        for j in range(i):
            if _intersection_over_smaller(boxes[i], boxes[j]) >= severe_overlap:
                item["review_flags"] = sorted(set(item["review_flags"] + ["severe_overlap"]))
                result[j]["review_flags"] = sorted(set(result[j]["review_flags"] + ["severe_overlap"]))
                item["review_required"] = result[j]["review_required"] = True
    return result


def _to_rgb_array(image):
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("图片处理依赖缺失：需要安装 Pillow 和 NumPy") from exc
    if isinstance(image, (str, Path)):
        with Image.open(image) as opened:
            return np.asarray(opened.convert("RGB"))
    if isinstance(image, Image.Image):
        return np.asarray(image.convert("RGB"))
    arr = np.asarray(image)
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    if arr.ndim != 3 or arr.shape[2] < 3:
        raise ValueError("image must be a path, PIL image, or RGB-like array")
    if arr.shape[2] > 3:
        arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return arr


def _raster_axis_regions(rgb):
    """Find generic L-shaped chart-axis regions; no image-specific templates."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return [], "opencv_unavailable"
    gray = cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_RGB2GRAY)
    h, w = gray.shape
    if min(h, w) < 24:
        return [], "image_too_small_for_axis_analysis"
    ink = (gray < 175).astype(np.uint8) * 255
    # Kernels scale with image dimensions, not fixed source-image coordinates.
    hk = max(12, int(w * 0.18))
    vk = max(12, int(h * 0.18))
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN,
                                  cv2.getStructuringElement(cv2.MORPH_RECT, (hk, 1)))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN,
                                cv2.getStructuringElement(cv2.MORPH_RECT, (1, vk)))
    n_h, _, stats_h, _ = cv2.connectedComponentsWithStats(horizontal, 8)
    n_v, _, stats_v, _ = cv2.connectedComponentsWithStats(vertical, 8)
    hs = []
    for k in range(1, n_h):
        x, y, ww, hh, _ = [int(v) for v in stats_h[k]]
        if ww >= max(20, 0.18 * w) and hh <= max(8, 0.035 * h):
            hs.append((x, y + hh // 2, x + ww, hh))
    vs = []
    for k in range(1, n_v):
        x, y, ww, hh, _ = [int(v) for v in stats_v[k]]
        if hh >= max(20, 0.18 * h) and ww <= max(8, 0.035 * w):
            vs.append((x + ww // 2, y, y + hh, ww))
    regions = []
    # A panel is evidenced by a horizontal baseline meeting a vertical axis
    # near its top/left endpoint. Extend only modestly around the observed axes
    # to retain labels while avoiding a whitespace-based partition assumption.
    for vx, vy0, vy1, _ in vs:
        matches = []
        for hx0, hy, hx1, _ in hs:
            if abs(hy - vy1) <= max(5, int(0.025 * h)) and hx0 - max(5, int(0.02 * w)) <= vx <= hx1:
                matches.append((hx0, hy, hx1))
        if not matches:
            continue
        hx0, hy, hx1 = max(matches, key=lambda x: x[2] - x[0])
        axis_w = max(1, hx1 - vx)
        axis_h = max(1, vy1 - vy0)
        x0 = max(0, int(vx - 0.16 * axis_w))
        x1 = min(w, int(max(hx1, vx + 0.72 * axis_w)))
        y0 = max(0, int(vy0 - 0.12 * axis_h))
        y1 = min(h, int(hy + 0.24 * axis_h))
        if x1 - x0 >= 0.18 * w and y1 - y0 >= 0.18 * h:
            regions.append((x0, y0, x1, y1))
    # Duplicate axes within a same plot often produce nested boxes (e.g. a full
    # frame plus a baseline). Merge highly overlapping regions; don't split a
    # chart merely because it has multiple line/bar elements.
    merged = []
    for box in sorted(regions, key=lambda b: (b[1], b[0], b[2], b[3])):
        match = next((i for i, old in enumerate(merged)
                      if _intersection_over_smaller(box, old) >= 0.72), None)
        if match is None:
            merged.append(box)
        else:
            old = merged[match]
            merged[match] = (min(old[0], box[0]), min(old[1], box[1]),
                             max(old[2], box[2]), max(old[3], box[3]))
    return merged, None


def find_image_candidates(image, *, source_name=None):
    """Generate normalized candidate boxes for one raster image."""
    rgb = _to_rgb_array(image)
    h, w = rgb.shape[:2]
    if not w or not h:
        raise ValueError("image dimensions must be non-zero")
    regions, detector_note = _raster_axis_regions(rgb)
    candidates = []
    if len(regions) >= 2:
        for i, (x0, y0, x1, y1) in enumerate(regions, 1):
            candidates.append(_review_candidate(
                "P%d" % i, (x0 / w, y0 / h, x1 / w, y1 / h),
                source="raster_axis_geometry", page=None, confidence="candidate"))
        status = "candidates_review_required"
        reason = "检测到多个相交坐标轴区域；仅提供子图候选，须人工核对边界与是否共轴。"
    else:
        flags = []
        if detector_note:
            flags.append(detector_note)
        # Even a blank/featureless raster gets a whole-image candidate, flagged
        # for review rather than being mistaken for a valid chart.
        try:
            import numpy as np
            content_ratio = float(np.mean(np.asarray(rgb).mean(axis=2) < 245))
            if content_ratio < 0.002:
                flags.append("low_visual_content")
        except Exception:
            pass
        candidates.append(_review_candidate("whole", (0, 0, 1, 1),
                                           source="whole_image", page=None,
                                           confidence="fallback", flags=flags))
        status = "single_or_ambiguous_review_required"
        reason = ("未能从可靠的多坐标轴结构证据确认拆分；保留整图候选，需人工复核。"
                  if not detector_note else
                  "缺少可用的轴结构检测依赖；保留整图候选，需人工复核。")
    candidates = validate_candidates(candidates, (w, h))
    return {"status": status, "source": source_name, "image_size": [w, h],
            "coordinates": "normalized_xyxy_0_1", "reason": reason,
            "candidates": candidates}


def find_pdf_candidates(pdf_path, *, dpi=150, max_pages=None, source_name=None):
    """Render PDF pages and detect candidate subplot regions on CPU.

    ``pdf_path`` may be a filesystem path or uploaded PDF bytes. ``max_pages``
    bounds interactive upload work while the result reports any unprocessed tail.
    """
    source_label = source_name or ("uploaded.pdf" if isinstance(pdf_path, (bytes, bytearray))
                                  else str(pdf_path))
    try:
        import pymupdf
    except ImportError:
        return {"status": "dependency_unavailable", "source": source_label,
                "coordinates": "normalized_xyxy_0_1",
                "reason": "PDF 渲染不可用：缺少 PyMuPDF（pymupdf）；请安装 backend/requirements.txt 中依赖。",
                "pages": []}
    try:
        import numpy as np
    except ImportError:
        return {"status": "dependency_unavailable", "source": source_label,
                "coordinates": "normalized_xyxy_0_1",
                "reason": "PDF 栅格图像处理不可用：缺少 NumPy。", "pages": []}
    pages = []
    page_count = 0
    try:
        opener = (pymupdf.open(stream=bytes(pdf_path), filetype="pdf")
                  if isinstance(pdf_path, (bytes, bytearray)) else pymupdf.open(pdf_path))
        with opener as document:
            page_count = len(document)
            limit = min(page_count, max_pages) if max_pages is not None else page_count
            for page_index in range(limit):
                page = document[page_index]
                scale = float(dpi) / 72.0
                pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                                      colorspace=pymupdf.csRGB, alpha=False)
                rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
                result = find_image_candidates(rgb, source_name=source_label)
                for candidate in result["candidates"]:
                    candidate["page"] = page_index + 1
                    candidate["source_page"] = page_index + 1
                pages.append({"page": page_index + 1, "image_size": result["image_size"],
                              "status": result["status"], "reason": result["reason"],
                              "candidates": result["candidates"]})
    except (OSError, ValueError, RuntimeError) as exc:
        return {"status": "input_error", "source": source_label,
                "coordinates": "normalized_xyxy_0_1",
                "reason": "PDF 无法打开或渲染：%s" % exc, "pages": pages}
    return {"status": "ok" if pages else "empty_document", "source": source_label,
            "coordinates": "normalized_xyxy_0_1", "render_dpi": float(dpi),
            "page_count": page_count, "processed_page_count": len(pages),
            "truncated": len(pages) < page_count, "pages": pages}


def find_subplot_candidates(source: Any, *, dpi=150):
    """Convenience entry point: path PDFs are rendered, other paths are images."""
    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.suffix.lower() == ".pdf":
            return find_pdf_candidates(path, dpi=dpi)
        return find_image_candidates(path, source_name=str(path))
    return find_image_candidates(source)
