"""Deterministic, conservative CPU enhancement for chart crop evidence.

The input byte string is treated as immutable. Enhanced pixels are derived only
from the source crop using Pillow resize/contrast/unsharp-mask operations; no
content-generative model is used.
"""
from __future__ import annotations

import hashlib
from io import BytesIO

from PIL import Image, ImageEnhance, ImageFilter


SCALE = 2
MAX_UPSCALE_INPUT_PIXELS = 8_000_000
MAX_UPSCALE_SIDE = 4096
CONTRAST_FACTOR = 1.04
UNSHARP_RADIUS = 0.7
UNSHARP_PERCENT = 45
UNSHARP_THRESHOLD = 4


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def enhance_crop_bytes(source_bytes: bytes, enabled: bool = True) -> tuple[bytes, dict]:
    """Return enhanced PNG bytes and reproducible provenance, or original bytes.

    On disabled mode or any decoding/processing/encoding failure, the exact
    original bytes are returned so callers can continue with preserved evidence.
    """
    source = bytes(source_bytes)
    source_sha = _sha256(source)
    try:
        with Image.open(BytesIO(source)) as decoded:
            decoded.load()
            source_format = decoded.format or "unknown"
            source_mode = decoded.mode
            source_size = list(decoded.size)
            if source_format not in {"PNG", "JPEG"}:
                raise ValueError("enhancement supports PNG/JPEG source crops only")
            if not enabled:
                return source, {
                    "enabled": False, "status": "disabled", "reader_input": "original",
                    "source_format": source_format, "source_mode": source_mode,
                    "source_size": source_size, "source_sha256": source_sha,
                    "output_format": source_format, "output_size": source_size,
                    "output_sha256": source_sha, "steps": [], "fallback_reason": None,
                }

            has_alpha = "A" in decoded.getbands()
            if source_mode == "L":
                working = decoded.copy()
                alpha = None
            elif has_alpha:
                rgba = decoded.convert("RGBA")
                alpha = rgba.getchannel("A")
                working = rgba.convert("RGB")
            else:
                working = decoded.convert("RGB")
                alpha = None

        width, height = working.size
        steps = []
        can_double = (width * height <= MAX_UPSCALE_INPUT_PIXELS
                      and max(width * SCALE, height * SCALE) <= MAX_UPSCALE_SIDE)
        scale = SCALE if can_double else 1
        if scale > 1:
            new_size = (width * scale, height * scale)
            working = working.resize(new_size, Image.Resampling.LANCZOS)
            if alpha is not None:
                alpha = alpha.resize(new_size, Image.Resampling.LANCZOS)
            steps.append({"name": "resize_lanczos", "scale": scale,
                          "from": [width, height], "to": list(new_size)})
        else:
            steps.append({"name": "resize_skipped_size_safety_limit",
                          "size": [width, height]})

        working = ImageEnhance.Contrast(working).enhance(CONTRAST_FACTOR)
        steps.append({"name": "mild_contrast", "factor": CONTRAST_FACTOR})
        if min(width, height) >= 3:
            working = working.filter(ImageFilter.UnsharpMask(
                radius=UNSHARP_RADIUS, percent=UNSHARP_PERCENT,
                threshold=UNSHARP_THRESHOLD,
            ))
            steps.append({"name": "mild_unsharp_mask", "radius": UNSHARP_RADIUS,
                          "percent": UNSHARP_PERCENT, "threshold": UNSHARP_THRESHOLD})
        else:
            steps.append({"name": "unsharp_skipped_tiny_image",
                          "size": list(working.size)})

        if alpha is not None:
            working.putalpha(alpha)
        output_buffer = BytesIO()
        working.save(output_buffer, format="PNG", optimize=False, compress_level=6)
        enhanced = output_buffer.getvalue()
        # Validate our own output before advertising it as the reader input.
        with Image.open(BytesIO(enhanced)) as check:
            check.load()
            output_size = list(check.size)
        return enhanced, {
            "enabled": True, "status": "enhanced", "reader_input": "enhanced",
            "source_format": source_format, "source_mode": source_mode,
            "source_size": source_size, "source_sha256": source_sha,
            "output_format": "PNG", "output_size": output_size,
            "output_sha256": _sha256(enhanced), "steps": steps,
            "fallback_reason": None,
        }
    except Exception as exc:
        # Fail closed to evidence: the chart reader can still consume the crop.
        try:
            with Image.open(BytesIO(source)) as check:
                check.load()
                source_size = list(check.size)
                source_format = check.format or "unknown"
                source_mode = check.mode
        except Exception:
            source_size, source_format, source_mode = None, "unknown", "unknown"
        return source, {
            "enabled": bool(enabled), "status": "fallback", "reader_input": "original",
            "source_format": source_format, "source_mode": source_mode,
            "source_size": source_size, "source_sha256": source_sha,
            "output_format": source_format, "output_size": source_size,
            "output_sha256": source_sha, "steps": [],
            "fallback_reason": type(exc).__name__,
        }
