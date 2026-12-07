"""Local OCR for PDF pages whose searchable text is missing."""

from __future__ import annotations

from functools import lru_cache
import threading

import numpy as np
import pymupdf

_lock = threading.Lock()


@lru_cache(maxsize=1)
def _engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def recognize(bgr):
    with _lock:
        return _engine()(np.ascontiguousarray(bgr))


def lines_from_page(page, clip=None, max_scale=2.4):
    """Return (text, page rectangle, confidence) in PDF coordinates."""
    region = pymupdf.Rect(clip) & page.rect if clip is not None else page.rect
    if region.is_empty or region.is_infinite:
        return []
    scale = min(float(max_scale), 1600 / max(region.width, region.height))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=region,
                            colorspace=pymupdf.csRGB, alpha=False)
    rgb = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, 3)
    results, _ = recognize(rgb[:, :, ::-1])
    lines = []
    for points, text, confidence in results or []:
        clean = str(text).strip()
        if clean and float(confidence) >= 0.55:
            x, y = zip(*points)
            # Pixmap origins are in scaled page coordinates, including clip offsets.
            rect = ((min(x) + pixmap.x) / scale, (min(y) + pixmap.y) / scale,
                    (max(x) + pixmap.x) / scale, (max(y) + pixmap.y) / scale)
            lines.append((clean, rect, float(confidence)))
    return lines
