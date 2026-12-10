"""Step 4: Lightweight CPU image enhancement for cropped chart panels.

Enhancement is strictly non-generative: it improves legibility of existing
text, ticks, and bar/line edges while keeping bar/legend colors faithful
and always retaining an untouched copy of the original image.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Iterable

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"}
VALID_PRESETS = ("auto", "bar", "mild", "upscale_only")
DISCLAIMER = (
    "轻量增强仅用于提升现有文字、刻度和图形边界的清晰度，"
    "不会补回原图中不存在的数字或修改原始文件；原始裁剪图已同步保留。"
)


def _imread_unicode(path: Path) -> np.ndarray:
    """Read an image on Windows safely even when the path contains non-ASCII characters."""
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")
    # Transparent chart exports often store black RGB for both background and ink.
    try:
        with Image.open(path) as source:
            if "A" in source.getbands() or "transparency" in source.info:
                rgba = ImageOps.exif_transpose(source).convert("RGBA")
                paper = Image.new("RGB", rgba.size, "white")
                paper.paste(rgba, mask=rgba.getchannel("A"))
                return cv2.cvtColor(np.asarray(paper), cv2.COLOR_RGB2BGR)
    except UnidentifiedImageError:
        pass  # Let OpenCV try its own image codecs.
    buf = np.fromfile(str(path), dtype=np.uint8)
    if buf.size == 0:
        raise ValueError(f"Image file is empty: {path}")
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Failed to decode image: {path}")
    return img


def _imwrite_unicode(path: Path, img: np.ndarray) -> None:
    """Write a PNG image safely even when the path contains non-ASCII characters."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", img)
    if not ok:
        raise RuntimeError(f"Failed to encode PNG for: {path}")
    encoded.tofile(str(path))


def _compute_upscale_factor(
    width: int,
    height: int,
    *,
    min_short_edge: int,
    max_scale: float,
    max_long_edge: int,
) -> float:
    short_edge = min(width, height)
    long_edge = max(width, height)
    if short_edge <= 0 or long_edge <= 0:
        return 1.0
    if short_edge >= min_short_edge:
        return 1.0
    scale = min(float(max_scale), float(min_short_edge) / float(short_edge))
    if long_edge * scale > max_long_edge:
        scale = float(max_long_edge) / float(long_edge)
    return max(1.0, scale)


def _apply_lab_clahe(img: np.ndarray, *, clip_limit: float = 1.8) -> np.ndarray:
    """Enhance luminance contrast only in LAB L-channel so legend/bar colors stay faithful."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=(8, 8))
    l_enhanced = clahe.apply(l_chan)
    merged = cv2.merge((l_enhanced, a_chan, b_chan))
    return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)


def _apply_mild_unsharp(img: np.ndarray) -> np.ndarray:
    blurred = cv2.GaussianBlur(img, (0, 0), sigmaX=1.0, sigmaY=1.0)
    return cv2.addWeighted(img, 1.25, blurred, -0.25, 0)


def _restore_faded_paper(img: np.ndarray) -> tuple[np.ndarray, str | None]:
    """Restore faded ink on light paper before enlargement. Never change geometry.

    Estimate levels on a bounded sample. A uniform field, dark background or
    already well-separated palette must retain the existing reading pipeline.
    Use one affine LUT for all channels, to preserve hue before clipping.
    """
    stride = max(1, int(np.ceil(np.sqrt(img.shape[0] * img.shape[1] / 350_000))))

    def levels(frame):
        sample = np.ascontiguousarray(frame[::stride, ::stride])
        return np.percentile(cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY), [.5, 50, 90, 99.5])

    ink, paper, bright, high = levels(img)
    span = high - ink
    if (ink < 48 or high < 175 or not 30 <= span <= 165
            or paper < high - .3 * span):
        return img, None
    # A faded grayscale image can still contain saturated series colors. Don't
    # stretch a crop in which any color channel already has substantial dark ink.
    sample = img[::stride, ::stride]
    if np.percentile(sample.min(axis=2), .5) < 35:
        return img, None
    # Variation in the bright paper estimates scan/compression grain. Remove it
    # at native resolution before amplifying contrast or interpolating pixels.
    sigma = 16 if bright - paper >= 2 else 8
    smooth = cv2.bilateralFilter(img, d=5, sigmaColor=sigma, sigmaSpace=3)
    ink, paper, _, _ = levels(smooth)
    if paper - ink < 24:
        return img, None
    gain = min(4., 255. / (paper - ink))
    lut = np.clip(np.rint((np.arange(256) - paper) * gain + 255.), 0, 255).astype(np.uint8)
    return cv2.LUT(smooth, lut), f"paper_contrast(ink={ink:.1f},paper={paper:.1f},gain={gain:.2f},denoise={sigma})"


def enhance_image(
    input_path: str | Path,
    out_dir: str | Path,
    *,
    preset: str = "auto",
    min_short_edge: int = 900,
    max_scale: float = 2.0,
    max_long_edge: int = 3200,
    source_pdf: str | Path | bytes | None = None,
    pdf_page: int | None = None,
    pdf_box: Iterable[float] | None = None,
) -> dict[str, Any]:
    """Enhance a single cropped chart image on CPU and save both original and enhanced copies.

    Args:
        input_path: Path to the input chart image.
        out_dir: Output directory where ``original.<ext>``, ``enhanced.png``, and
            ``enhance_meta.json`` will be written.
        preset: One of ``"auto"``, ``"bar"``, ``"mild"``, or ``"upscale_only"``.
        min_short_edge: Upscale images whose shorter side is below this pixel count.
        max_scale: Maximum upscale ratio.
        max_long_edge: Hard cap on the longer side after upscaling.

    Returns:
        Metadata dictionary describing original size, enhanced size, applied steps,
        and output file paths.
    """
    norm_preset = (preset or "auto").strip().lower()
    if norm_preset not in VALID_PRESETS:
        raise ValueError(f"Unsupported preset {preset!r}. Expected one of {VALID_PRESETS}.")

    src = Path(input_path).resolve()
    dest_dir = Path(out_dir).resolve()
    if src in {dest_dir / "enhanced.png", dest_dir / "pdf_crop.png"}:
        raise ValueError("输入图片与输出路径重合，请选用另一输出目录")
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Each processing stage returns a new array. Keep a single working buffer;
    # the original on disk is already immutable evidence.
    work = _imread_unicode(src)
    orig_h, orig_w = work.shape[:2]

    suffix = src.suffix.lower() if src.suffix else ".png"
    saved_original = dest_dir / f"original{suffix}"
    if src != saved_original:
        shutil.copy2(src, saved_original)

    steps_applied: list[str] = []
    pdf_source = None
    if any(v is not None for v in (source_pdf, pdf_page, pdf_box)):
        if source_pdf is None or pdf_page is None or pdf_box is None:
            raise ValueError("PDF 重导出需要同时指定源 PDF、页码和子图在页面中的矩形框")
        try:
            import pymupdf
        except ImportError as exc:
            raise ValueError("PDF 高清重导出需要 PyMuPDF，请在当前 Python 环境安装 PyMuPDF") from exc

        left, top, right, bottom = pdf_box
        if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            raise ValueError("PDF 框须按左、上、右、下提供 0 到 1 的页面坐标")
        pdf_bytes = isinstance(source_pdf, bytes)
        document = (pymupdf.open(stream=source_pdf, filetype="pdf")
                    if pdf_bytes else pymupdf.open(source_pdf))
        with document as doc:
            if not 1 <= pdf_page <= len(doc):
                raise ValueError("PDF 页码超出范围（从 1 开始）")
            page = doc[pdf_page - 1]
            width, height = page.rect.width, page.rect.height
            clip = pymupdf.Rect(left * width, top * height, right * width, bottom * height)
            zoom = min(300 / 72, max_long_edge / max(clip.width, clip.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, colorspace=pymupdf.csRGB, alpha=False)
            pdf_source = {"page": pdf_page, "box": [left, top, right, bottom],
                          "dpi": round(72 * zoom, 2)}
            if not pdf_bytes:
                pdf_source["path"] = str(Path(source_pdf).resolve())
            if pix.width >= orig_w and pix.height >= orig_h:
                rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
                work = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                steps_applied.append("pdf_render")
                _imwrite_unicode(dest_dir / "pdf_crop.png", work)

    source_h, source_w = work.shape[:2]
    if norm_preset == "bar":
        work, contrast_step = _restore_faded_paper(work)
        if contrast_step:
            steps_applied.append(contrast_step)
    scale = _compute_upscale_factor(
        source_w,
        source_h,
        min_short_edge=min_short_edge,
        max_scale=max_scale,
        max_long_edge=max_long_edge,
    )
    if scale > 1.001:
        new_w = max(1, int(round(source_w * scale)))
        new_h = max(1, int(round(source_h * scale)))
        work = cv2.resize(work, (new_w, new_h), interpolation=cv2.INTER_CUBIC)
        steps_applied.append(f"bicubic_upscale({scale:.3f}x)")

    if norm_preset in ("auto", "bar", "mild"):
        work = cv2.bilateralFilter(work, d=5, sigmaColor=20, sigmaSpace=20)
        steps_applied.append("bilateral_denoise(d=5,sc=20,ss=20)")

    if norm_preset in ("auto", "bar"):
        work = _apply_lab_clahe(work, clip_limit=1.8)
        steps_applied.append("lab_l_clahe(clip=1.8,grid=8x8)")

    if norm_preset in ("auto", "bar", "mild"):
        work = _apply_mild_unsharp(work)
        steps_applied.append("unsharp_mask(sigma=1.0,w=1.25/-0.25)")

    enhanced_path = dest_dir / "enhanced.png"
    _imwrite_unicode(enhanced_path, work)
    enh_h, enh_w = work.shape[:2]

    meta: dict[str, Any] = {
        "input_path": str(src),
        "saved_original_path": str(saved_original),
        "enhanced_path": str(enhanced_path),
        "orig_size": {"width": orig_w, "height": orig_h},
        "enhanced_size": {"width": enh_w, "height": enh_h},
        "scale_x": round(enh_w / float(orig_w), 6),
        "scale_y": round(enh_h / float(orig_h), 6),
        "preset": norm_preset,
        "pdf_source": pdf_source,
        "steps_applied": steps_applied,
        "disclaimer": DISCLAIMER,
    }
    meta_path = dest_dir / "enhance_meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    meta["meta_path"] = str(meta_path)
    return meta


def enhance_batch(
    input_dir_or_paths: str | Path | Iterable[str | Path],
    out_dir: str | Path,
    *,
    preset: str = "auto",
    min_short_edge: int = 900,
    max_scale: float = 2.0,
    max_long_edge: int = 3200,
) -> dict[str, Any]:
    """Enhance a directory of images or an explicit iterable of image paths."""
    if isinstance(input_dir_or_paths, (str, Path)):
        base = Path(input_dir_or_paths)
        if base.is_dir():
            paths = sorted(
                p for p in base.iterdir()
                if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
            )
        elif base.is_file():
            paths = [base]
        else:
            raise FileNotFoundError(f"Input path not found: {base}")
    else:
        paths = [Path(p) for p in input_dir_or_paths]

    if not paths:
        raise ValueError("No input images found to enhance.")

    root_out = Path(out_dir).resolve()
    root_out.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    used_names: set[str] = set()

    for idx, img_path in enumerate(paths):
        stem = img_path.stem or f"panel_{idx + 1}"
        sub_name = stem
        count = 1
        while sub_name.casefold() in used_names:
            count += 1
            sub_name = f"{stem}_{count}"
        used_names.add(sub_name.casefold())
        sub_dir = root_out / sub_name
        meta = enhance_image(
            img_path,
            sub_dir,
            preset=preset,
            min_short_edge=min_short_edge,
            max_scale=max_scale,
            max_long_edge=max_long_edge,
        )
        items.append({"panel_id": sub_name, **meta})

    manifest = {
        "count": len(items),
        "preset": (preset or "auto").strip().lower(),
        "items": items,
    }
    manifest_path = root_out / "enhance_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest
