"""Flask application: the HTTP contract of ChartAudit.

Routes
------
GET    /api/health
GET    /api/providers
POST   /api/providers
DELETE /api/providers/<id>
POST   /api/audits                   multipart: pdf, source?, provider_id?, mode?
GET    /api/audits/<id>
GET    /api/audits/<id>/pdf
GET    /api/audits/<id>/source
POST   /api/audits/<id>/resolve
GET    /*                            frontend/dist with SPA fallback
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file

from . import config, db, demo_scope, pipeline, profiles, providers, read_demo, report_bundle, security
from .util import to_jsonable, utc_now

AUDIT_STATUSES = {"queued", "running", "awaiting_review", "completed", "failed"}
RESOLVE_ACTIONS = {"ai", "human"}

# Step 3 crop policy. Padding is a fraction of each candidate dimension, with a
# small pixel floor so labels/axis text near the VLM box are not cut off.
REGION_CROP_MARGIN_RATIO = 0.05
REGION_CROP_MIN_MARGIN_PX = 8
REGION_CROP_MIN_CANDIDATE_SIZE_PX = 16
REGION_CROP_OVERLAP_MIN_AREA_RATIO = 0.15
REGION_CROP_OCR_MIN_CANDIDATE_OVERLAP_RATIO = 0.25


def main():
    """python -m backend.app"""
    application = create_app()
    print("ChartAudit backend")
    print("  data dir : %s" % config.DATA_DIR)
    print("  frontend : %s" % config.FRONTEND_DIST)
    print("  listening: http://%s:%d" % (config.HOST, config.PORT), flush=True)
    application.run(host=config.HOST, port=config.PORT, threaded=True,
                    debug=False, use_reloader=False)


def create_app():
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_BYTES
    app.config["JSON_AS_ASCII"] = False
    config.ensure_dirs()
    db.init_db()
    db.mark_stale_audits()
    pipeline.start_worker()
    from .chart_result_cache import blueprint as chart_result_cache_blueprint
    app.register_blueprint(chart_result_cache_blueprint)
    from .persistence import blueprint as persistence_blueprint
    app.register_blueprint(persistence_blueprint)
    _register_routes(app)
    _register_errors(app)
    return app


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _error(message, status=400):
    return jsonify({"error": str(message)}), status


def _public_finding(finding, resolutions):
    data = dict(finding)
    resolution = resolutions.get(finding.get("id"))
    if resolution:
        data["resolution"] = {
            "action": resolution.get("action"),
            "choice": resolution.get("choice"),
            "at": resolution.get("created_at"),
        }
    return data


def _audit_payload(audit):
    findings = db.get_findings(audit["id"])
    resolutions = db.get_resolutions(audit["id"])
    events = db.list_events(audit["id"])
    return to_jsonable({
        "id": audit["id"],
        "status": audit["status"],
        "error": audit.get("error"),
        "pdf_name": audit.get("pdf_name"),
        "source_name": audit.get("source_name"),
        "mode": audit.get("mode"),
        "view_state": (audit.get("options") or {}).get("view_state"),
        "demo": (audit.get("options") or {}).get("demo"),
        "demo_scope": (audit.get("options") or {}).get("demo_scope"),
        "created_at": audit.get("created_at"),
        "updated_at": audit.get("updated_at"),
        "findings": [_public_finding(f, resolutions) for f in findings],
        "events": [{
            "id": e["id"], "actor": e["actor"], "state": e["state"],
            "title": e["title"], "detail": e.get("detail"),
            "finding_id": e.get("finding_id"), "at": e.get("created_at"),
        } for e in events],
    })


def _demo_files():
    """Locate the open-access demo pair without hard-coding absolute paths."""
    paper_env = os.environ.get("CHARTAUDIT_DEMO_PDF")
    source_env = os.environ.get("CHARTAUDIT_DEMO_SOURCE")
    if paper_env:
        paper = Path(paper_env)
        source = Path(source_env) if source_env else None
        return paper, source
    folder = config.REPO_ROOT / "论文"
    paper = folder / "Rudgalvyte-et-al-eLife-103497.pdf"
    source = folder / "elife-103497-fig2-data1.xlsx"
    if not paper.is_file():
        return None, None
    return paper, source


def _create_scoped_demo(case):
    """Copy one packaged demo pair into a normal audit, scope recorded in options."""
    try:
        assets = demo_scope.case_assets(case)
    except demo_scope.DemoAssetsError as exc:
        return _error(str(exc), 503)
    audit_id = uuid.uuid4().hex
    workdir = config.audit_dir(audit_id)
    (workdir / "paper.pdf").write_bytes(assets["pdf"].read_bytes())
    (workdir / "source.bin").write_bytes(assets["source"].read_bytes())
    db.create_audit(audit_id, assets["pdf_name"], assets["source_name"], "manual",
                    None, {"uploaded_at": utc_now(), "demo": case,
                           "demo_scope": {"page": demo_scope.SCOPE_PAGE,
                                          "figure": demo_scope.SCOPE_NUMBER}})
    db.add_event(audit_id, "human", "done", "载入内置演示材料",
                 "PDF：%s；源表：%s" % (assets["pdf_name"], assets["source_name"]))
    # The pipeline records the scope event once it knows how many figures were
    # narrowed, so this path must not queue a duplicate.
    pipeline.enqueue(audit_id)
    return jsonify({"id": audit_id, "status": "queued", "case": case,
                    "scoped": True}), 202


def _demo_mismatch_source(data):
    from io import BytesIO
    from openpyxl import load_workbook

    with BytesIO(data) as original, BytesIO() as changed:
        workbook = load_workbook(original)
        try:
            sheet = workbook["Figure 2a"]
            for row in range(4, 110):
                cell = sheet.cell(row, 16)
                if isinstance(cell.value, (int, float)):
                    cell.value = cell.value * 0.8
            workbook.save(changed)
            return changed.getvalue()
        finally:
            workbook.close()


def _safe_name(filename, fallback):
    if not filename:
        return fallback
    base = os.path.basename(str(filename)).replace("\\", "/").split("/")[-1]
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '<>:"|?*')
    base = base.strip(". ")
    return base[:160] or fallback


def _prepare_chart_image(raw_bytes, filename):
    """Validate and persist a chart image through the image-assets API."""
    from .chart_image_assets import prepare_image_asset

    return prepare_image_asset(raw_bytes, filename,
                               storage_root=config.DATA_DIR / "chart_image_assets")


def _asset_metadata(asset):
    metadata = asset.metadata
    required = ("asset_id", "safe_filename", "width", "height", "byte_size", "sha256", "format")
    if not isinstance(metadata, dict) or any(key not in metadata for key in required):
        raise ValueError("图像资产元数据不完整")
    return metadata


def _normalized_pixel_box(box, image_size):
    """Convert a normalized VLM [x0,y0,x1,y1] box to covering source pixels."""
    import math

    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError("候选坐标必须是 [x0, y0, x1, y1]")
    try:
        values = [float(value) for value in box]
    except (TypeError, ValueError) as exc:
        raise ValueError("候选坐标必须是数值") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError("候选坐标包含无效数值")
    if any(value < 0 or value > 1 for value in values):
        raise ValueError("候选坐标越界：归一化坐标必须在 0 到 1 之间")
    x0n, y0n, x1n, y1n = values
    if x1n <= x0n or y1n <= y0n:
        raise ValueError("候选裁剪框为空或宽高无效")
    width, height = image_size
    pixel_box = (int(math.floor(x0n * width)), int(math.floor(y0n * height)),
                 int(math.ceil(x1n * width)), int(math.ceil(y1n * height)))
    if pixel_box[2] <= pixel_box[0] or pixel_box[3] <= pixel_box[1]:
        raise ValueError("候选裁剪框对应的像素区域为空")
    return values, pixel_box


def _padded_crop_geometry(image_size, box):
    """Return candidate pixels, padded/clamped crop pixels, and review flags."""
    import math

    width, height = image_size
    normalized, (x0, y0, x1, y1) = _normalized_pixel_box(box, image_size)
    candidate_width, candidate_height = x1 - x0, y1 - y0
    margin_x = max(REGION_CROP_MIN_MARGIN_PX,
                   int(math.ceil(candidate_width * REGION_CROP_MARGIN_RATIO)))
    margin_y = max(REGION_CROP_MIN_MARGIN_PX,
                   int(math.ceil(candidate_height * REGION_CROP_MARGIN_RATIO)))
    requested = (x0 - margin_x, y0 - margin_y, x1 + margin_x, y1 + margin_y)
    crop_box = (max(0, requested[0]), max(0, requested[1]),
                min(width, requested[2]), min(height, requested[3]))
    if crop_box[2] <= crop_box[0] or crop_box[3] <= crop_box[1]:
        raise ValueError("留边后的候选裁剪框对应像素区域为空")

    flags = []
    if candidate_width < REGION_CROP_MIN_CANDIDATE_SIZE_PX or candidate_height < REGION_CROP_MIN_CANDIDATE_SIZE_PX:
        flags.append("candidate_too_small_review")
    margin_clamped = requested != crop_box
    # Clamping only removes added padding; it is informational, not evidence
    # that the AI candidate itself cuts off chart content. Keep the actual crop
    # bounds and margin_clamped bit for UI evidence without requiring review.
    return {
        "normalized_box": normalized,
        "original_pixel_box": [x0, y0, x1, y1],
        "crop_pixel_box": list(crop_box),
        "candidate_size": [candidate_width, candidate_height],
        "crop_size": [crop_box[2] - crop_box[0], crop_box[3] - crop_box[1]],
        "margin_px": [margin_x, margin_y],
        "margin_clamped": margin_clamped,
        "review_flags": flags,
    }


def _obvious_box_overlap(box, sibling_boxes, image_size, candidate_id=None):
    normalized, _ = _normalized_pixel_box(box, image_size)
    ax0, ay0, ax1, ay1 = normalized
    area_a = max(1e-12, (ax1 - ax0) * (ay1 - ay0))
    for sibling in sibling_boxes:
        if not isinstance(sibling, dict) or sibling.get("id") == candidate_id:
            continue
        other, _ = _normalized_pixel_box(sibling.get("box"), image_size)
        bx0, by0, bx1, by1 = other
        intersection = max(0.0, min(ax1, bx1) - max(ax0, bx0)) * max(0.0, min(ay1, by1) - max(ay0, by0))
        area_b = max(1e-12, (bx1 - bx0) * (by1 - by0))
        if intersection / min(area_a, area_b) > REGION_CROP_OVERLAP_MIN_AREA_RATIO:
            return True
    return False


def _crop_review_flag_requires_confirmation(flag):
    if not isinstance(flag, str):
        return False
    normalized = flag.casefold()
    return any(term in normalized for term in (
        "边界", "截断", "重叠", "候选框", "不确定", "待复核",
        "boundary", "truncated", "overlap", "candidate box", "uncertain", "review",
    ))


def _crop_region_image(image, box):
    geometry = _padded_crop_geometry(image.size, box)
    crop = image.crop(tuple(geometry["crop_pixel_box"])).convert("RGB")
    return crop, geometry


def _preview_data_url_for_crop(crop, max_side=720):
    import base64
    from io import BytesIO
    from PIL import Image

    preview = crop.copy()
    preview.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    preview.save(buffer, format="JPEG", quality=82, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii"), buffer.getvalue()


def _region_preview_data_url(image, box, max_side=720):
    """Encode the padded and edge-clamped candidate crop for human review."""
    crop, _ = _crop_region_image(image, box)
    return _preview_data_url_for_crop(crop, max_side)[0]


def _save_optional_crop_artifact(crop_artifact, filename, content):
    """Save a distinct derived artifact without overwriting crop evidence."""
    directory = config.DATA_DIR / Path(crop_artifact["crop_path"]).parent
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError("增强文件标识冲突，拒绝覆盖已有结果")
    else:
        path.write_bytes(content)
    return str(path.relative_to(config.DATA_DIR)).replace("\\", "/")


def _enhance_crop_artifacts(crop_png, crop_artifact, *, source_pdf=None,
                            pdf_page=None, crop_box=None, page_image_size=None, bar=False, chart_kind=None):
    """Apply CWH's automatic enhancement and keep the raw crop as evidence."""
    import hashlib
    from io import BytesIO
    from tempfile import TemporaryDirectory
    from PIL import Image

    enabled = config.CHART_CROP_ENHANCEMENT_ENABLED
    enhanced_png = crop_png
    enhancement = {
        "enabled": enabled, "status": "disabled", "reader_input": "original",
        "steps": [], "fallback_reason": None, "source_format": "PNG",
        "output_format": "PNG", "source_sha256": crop_artifact.get("crop_sha256"),
        "output_sha256": crop_artifact.get("crop_sha256"),
        "source_size": None, "output_size": None,
        "method": ("cwh-bar-paper-v2" if bar or chart_kind == "bar" else
                   "cwh-chart-paper-v2" if chart_kind else "cwh-auto"),
    }
    try:
        with Image.open(BytesIO(crop_png)) as source_image:
            enhancement["source_size"] = list(source_image.size)
        enhancement["output_size"] = enhancement["source_size"]
        if enabled:
            from .cwh_reader.enhance import enhance_image
            from .vlm_chart_reader import _MAX_INPUT_BYTES, _MAX_DIMENSION, _MAX_PIXELS

            pdf_options = {}
            if source_pdf is not None:
                width, height = page_image_size
                left, top, right, bottom = crop_box
                pdf_options = {"source_pdf": source_pdf, "pdf_page": pdf_page,
                               "pdf_box": (left / width, top / height,
                                           right / width, bottom / height)}
            with TemporaryDirectory(prefix="chartaudit-enhance-") as temporary:
                directory = Path(temporary)
                original = directory / "original.png"
                original.write_bytes(crop_png)
                meta = enhance_image(original, directory, preset="bar" if bar or chart_kind else "auto",
                                     **({"max_scale": 1.0} if chart_kind == "line" else {}), **pdf_options)
                processed = Path(meta["enhanced_path"]).read_bytes()
            size = meta["enhanced_size"]
            dimensions = [size["width"], size["height"]]
            # Preserve the line detector's calibrated marker radii, including for PDF rerenders.
            if chart_kind == "line" and dimensions != enhancement["source_size"]:
                with Image.open(BytesIO(processed)) as hires:
                    out = BytesIO()
                    hires.resize(tuple(enhancement["source_size"]), Image.Resampling.LANCZOS).save(out, "PNG")
                    processed = out.getvalue()
                dimensions = enhancement["source_size"]
                meta["steps_applied"].append("preserve_line_pixel_grid")
            if (len(processed) > _MAX_INPUT_BYTES or max(dimensions) > _MAX_DIMENSION
                    or dimensions[0] * dimensions[1] > _MAX_PIXELS):
                raise ValueError("增强图超过读图输入限制")
            enhanced_png = processed
            enhancement.update({
                "status": "enhanced", "reader_input": "enhanced",
                "steps": [{"name": step.split("(", 1)[0], "detail": step}
                          for step in meta["steps_applied"]],
                "output_size": dimensions,
                "output_sha256": hashlib.sha256(enhanced_png).hexdigest(),
                "pdf_source": meta.get("pdf_source"),
            })
    except Exception as exc:
        enhanced_png = crop_png
        enhancement.update(status="fallback", fallback_reason=type(exc).__name__)
    source_path = crop_artifact["crop_path"]
    enhancement["source_crop_path"] = source_path
    enhancement["source_crop_sha256"] = crop_artifact.get("crop_sha256")
    enhanced_preview_data_url = None
    if enhancement.get("status") == "enhanced":
        try:
            with Image.open(BytesIO(enhanced_png)) as decoded:
                decoded.load()
                enhanced_preview_data_url, enhanced_preview_jpeg = _preview_data_url_for_crop(decoded)
            enhanced_id = enhancement["output_sha256"][:24]
            enhancement["output_path"] = _save_optional_crop_artifact(
                crop_artifact, f"enhanced-cwh-{enhanced_id}.png", enhanced_png)
            enhancement["preview_path"] = _save_optional_crop_artifact(
                crop_artifact, f"enhanced-cwh-{enhanced_id}-preview.jpg", enhanced_preview_jpeg)
        except Exception as exc:
            # Storage/preview errors are enhancement failures too. The raw crop
            # remains the exact reader input and is never replaced.
            enhanced_png = crop_png
            enhanced_preview_data_url = None
            enhancement.update({
                "status": "fallback", "reader_input": "original", "steps": [],
                "fallback_reason": type(exc).__name__,
                "output_format": "PNG", "output_size": enhancement.get("source_size"),
                "output_sha256": crop_artifact.get("crop_sha256"),
                "output_path": None, "preview_path": None, "pdf_source": None,
            })
    else:
        enhancement["output_path"] = None
        enhancement["preview_path"] = None
    enhancement["reader_input_path"] = (
        enhancement["output_path"] if enhancement.get("status") == "enhanced" else source_path
    )
    enhancement["reader_input_size"] = (
        enhancement.get("output_size") if enhancement.get("status") == "enhanced"
        else enhancement.get("source_size")
    )
    return enhanced_png, enhancement, enhanced_preview_data_url


def _source_image_ocr_boxes(image):
    """Return OCR word boxes in source-image pixels, or None if OCR is unavailable."""
    try:
        import numpy as np
        from .chart_upload import _ocr_boxes
        return _ocr_boxes(np.asarray(image.convert("RGB")))
    except Exception:
        # Cropping must remain available, but uncertainty must be explicit.
        return None


def _box_near_crop_sides(box, crop_box, tolerance):
    """Return crop sides crossed/touched by an OCR word box."""
    x0, y0, x1, y1 = crop_box
    bx0, by0, bx1, by1 = (float(box[k]) for k in ("x0", "y0", "x1", "y1"))
    sides = []
    if by1 > y0 and by0 < y1:
        if bx0 <= x0 + tolerance and bx1 >= x0:
            sides.append("left")
        if bx0 < x1 and bx1 >= x1 - tolerance:
            sides.append("right")
    if bx1 > x0 and bx0 < x1:
        if by0 <= y0 + tolerance and by1 >= y0:
            sides.append("top")
        if by0 < y1 and by1 >= y1 - tolerance:
            sides.append("bottom")
    return sides


def _ocr_candidate_overlap_ratio(word, candidate_box):
    """Fraction of an OCR word box supported by the model's raw candidate."""
    bx0, by0, bx1, by1 = (float(word[key]) for key in ("x0", "y0", "x1", "y1"))
    x0, y0, x1, y1 = candidate_box
    word_area = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    if word_area <= 0:
        return 0.0
    intersection = max(0.0, min(bx1, x1) - max(bx0, x0)) * max(
        0.0, min(by1, y1) - max(by0, y0))
    return intersection / word_area


def _graphics_continuing_at_crop_edges(image, crop_box):
    """Find aligned foreground pixels continuing across a crop edge.

    The mask is relative to the median crop-corner color, so it works for both
    light and dark chart backgrounds without relying on a chart-specific color.
    A few isolated pixels are ignored; a short continuous stroke is retained.
    """
    try:
        import numpy as np
        x0, y0, x1, y1 = crop_box
        h, w = y1-y0, x1-x0
        if h <= 0 or w <= 0:
            return []
        patch = max(2, min(8, h // 10, w // 10))
        pw, ph = min(patch,w), min(patch,h)
        def pixels(box):
            return np.asarray(image.crop(box).convert("RGB"))
        corners = np.concatenate([pixels((x,y,x+pw,y+ph)).reshape(-1,3)
                                  for x in (x0,x1-pw) for y in (y0,y1-ph)], axis=0)
        background = np.median(corners, axis=0)
        # Each boundary test uses just two thin strips. Building a float64
        # distance image for the entire paper can exhaust a small ECS host.
        def foreground(box, axis):
            return (np.sum((pixels(box) - background) ** 2, axis=2) >= 48**2).any(axis=axis)
        inner = max(2, min(6, min(h, w) // 20))
        outer = max(2, min(12, min(h, w) // 12))
        sides = []
        checks = {
            "left": (foreground((x0,y0,min(x1,x0+inner),y1),1),
                     foreground((max(0,x0-outer),y0,x0,y1),1)),
            "right": (foreground((max(x0,x1-inner),y0,x1,y1),1),
                      foreground((x1,y0,min(image.width,x1+outer),y1),1)),
            "top": (foreground((x0,y0,x1,min(y1,y0+inner)),0),
                    foreground((x0,max(0,y0-outer),x1,y0),0)),
            "bottom": (foreground((x0,max(y0,y1-inner),x1,y1),0),
                       foreground((x0,y1,x1,min(image.height,y1+outer)),0)),
        }
        for side, (inside, outside) in checks.items():
            n = min(len(inside), len(outside))
            if n == 0:
                continue
            aligned = inside[:n] & outside[:n]
            threshold = max(3, int(np.ceil(0.005 * n)))
            if int(aligned.sum()) >= threshold:
                sides.append(side)
        return sides
    except Exception:
        return []


def _pixel_box_overlaps_sibling(crop_box, sibling_boxes, image_size, candidate_id=None):
    """Whether an expanded crop would materially consume a neighboring panel."""
    x0, y0, x1, y1 = crop_box
    crop_area = max(1, (x1 - x0) * (y1 - y0))
    for sibling in sibling_boxes or []:
        if not isinstance(sibling, dict) or sibling.get("id") == candidate_id:
            continue
        try:
            _, (sx0, sy0, sx1, sy1) = _normalized_pixel_box(sibling.get("box"), image_size)
        except (TypeError, ValueError):
            continue
        intersection = max(0, min(x1, sx1) - max(x0, sx0)) * max(0, min(y1, sy1) - max(y0, sy0))
        sibling_area = max(1, (sx1 - sx0) * (sy1 - sy0))
        if intersection / min(crop_area, sibling_area) > REGION_CROP_OVERLAP_MIN_AREA_RATIO:
            return True
    return False


def _bar_label_bounds(image, raw, bounds, siblings, *, title_neighbors=None):
    """Use plotted frames and whitespace to keep angled labels with their panel."""
    import numpy as np
    from .cwh_reader.chart_reader import _bar_axes
    from .panel_layout import _blank_runs

    x0, y0, x1, y1 = raw
    left, top, right, bottom = bounds
    width, height = x1 - x0, y1 - y0
    previous = [s for s in siblings if s[0] < x0 and s[2] >= left - width // 3
                and s[2] < (x0 + x1) / 2
                and min(s[3], y1) - max(s[1], y0) > height * .55]
    neighbor = max(previous, key=lambda s: s[2], default=None)
    origin = min(left, neighbor[0]) if neighbor else left
    gray = np.asarray(image.crop((origin, top, right, bottom)).convert("L"))
    axes = _bar_axes(gray)
    active = [a for a in axes if x0 <= origin + a["x_spine"] < x1
              and len(a["tick_ys"]) >= 3]
    if len(active) != 1:
        return bounds
    axis = active[0]
    spine, end = (origin + x for x in axis["x_plot_span"])
    foot = top + int(round(axis["tick_ys"][-1]))
    # A separate plot with its own calibrated spine must own the ink to the
    # left. Cut in a blank gutter beyond its last bar, ignoring its axis stroke.
    for prior in axes:
        px, pr = (origin + x for x in prior["x_plot_span"])
        if not (neighbor and neighbor[0] <= px < min(neighbor[2], x0)
                and x0 < pr < spine and abs(prior["y_baseline"] + top - foot) < .1 * height):
            continue
        band_end = int(prior["y_baseline_top"])
        depth = max(3, int(height * .025))
        if band_end <= depth:
            continue
        body = gray[band_end-depth:band_end, x0-origin:pr-origin] < 192
        walls = np.flatnonzero(body.mean(axis=0) >= .8)
        if not walls.size:
            continue
        first = x0 + int(walls[-1]) + 1
        if not first < pr:
            continue
        ink = gray[:, first-origin:pr-origin] < 205
        ink[band_end:min(len(ink), int(prior["y_baseline"]) + depth), :] = False
        gaps = _blank_runs(ink.sum(axis=0), 0, 3)
        if gaps and gaps[0][0] <= depth:
            a, b = gaps[0]
            left = first + (a+b)//2

    # A tight candidate can start inside the *current* rotated y-axis title.
    # Recover the clipped stroke up to the nearest clear gutter between panels.
    span = end - spine
    if neighbor and 0 < spine-left < .55*span:
        y_top = top + int(axis["y_top_spine"])
        a, b = y_top + (foot-y_top)//10, foot - (foot-y_top)//6
        scan = max(0, left - max(8, int(span*.16)))
        if scan < left and a < b:
            band = np.asarray(image.crop((scan, a, left+2, b)).convert("L")) < 200
            if band[:, -3:].mean() > .06:
                gutters = _blank_runs(band.sum(axis=0), 0, max(4, int(span*.02)))
                if gutters:
                    start, stop = gutters[-1]
                    left = scan + (start+stop)//2
                    # A coarse neighboring box may include this title. Allow
                    # the gutter only if the neighbor has its own spine and no
                    # bar body extends as far as the proposed cut.
                    if title_neighbors is not None:
                        for prior in axes:
                            px, pr = (origin + v for v in prior["x_plot_span"])
                            if not (neighbor[0] <= px < left and px < neighbor[2]
                                    and abs(top + prior["y_baseline"] - foot) < height*.1):
                                continue
                            end_y = prior["y_baseline_top"]
                            depth = max(3, height//40)
                            body = gray[max(0,end_y-depth):end_y, left-origin:pr-origin+1]
                            if pr < left or (body.size and np.all((body < 192).mean(axis=0) < .8)):
                                title_neighbors.add(tuple(neighbor))

    # Follow the label band below the last tick only while it crosses the raw
    # lower edge. Stop at the first clear gutter or the next panel.
    row_below = [sy0 for sx0, sy0, sx1, sy1 in siblings if sy0 > foot
                 and min(end, sx1) - max(spine, sx0) > (end-spine)*.4]
    if row_below and min(row_below) < bottom:
        # The model included the beginning of the next row. Keep the whole
        # band of tilted labels, ending at a deep gutter before that panel.
        start = foot + max(8, height//30)
        limit = min(bottom, min(row_below) + height//10)
        if start < limit:
            ink = np.asarray(image.crop((left, start, end+1, limit)).convert("L")) < 200
            gaps = _blank_runs(ink.sum(axis=1), 0, max(8, height//50))
            gutters = [(a,b) for a,b in gaps if ink[:a].any()]
            if gutters:
                a, b = min(gutters, key=lambda gap: abs(start + gap[1] - min(row_below)))
                bottom = start + (a+b)//2

    next_col = [sx0 for sx0, sy0, sx1, sy1 in siblings if sx0 > spine
                and sx1 > right and sy0 < foot < sy1]
    if next_col and end+1 < right and min(next_col) < right:
        band = np.asarray(image.crop((end+1, max(top, y0), right, bottom)).convert("L")) < 200
        gaps = _blank_runs(band.sum(axis=0), 0, max(6, width//80))
        if gaps:
            a,b = min(gaps, key=lambda gap: abs(end+1+(gap[0]+gap[1])//2-min(next_col)))
            cut = end+1+(a+b)//2
            if abs(cut-min(next_col)) < width*.15 and band[:, b+1:].any():
                right = cut

    if bottom >= y1 and foot < y1 and y1 - foot < height * .48:
        scan_left = max(left, spine - (end - spine)//3)
        stop = min(image.height, bottom + max(12, height//3))
        for sx0, sy0, sx1, _ in siblings:
            if sy0 >= y1 and min(end, sx1) > max(scan_left, sx0):
                stop = min(stop, sy0)
        if stop > bottom and scan_left < end:
            band = np.asarray(image.crop((scan_left, y1-2, end+1, stop)).convert("L")) < 198
            occupied = band.sum(axis=1)
            gaps = _blank_runs(occupied, 0, max(4, height//65))
            if occupied[:4].any() and gaps:
                label_end = y1 - 2 + gaps[0][0]
                if label_end >= bottom - 2:
                    bottom = min(stop, label_end + 3)
    return (left, top, right, bottom)


def _paired_bar_axis_titles(words, bounds):
    """Include the two plot titles immediately below two separate runs of tick labels."""
    import re
    x0,y0,x1,y1 = bounds
    width, height = x1-x0, y1-y0
    ticks, names = [], []
    for word in words or ():
        try:
            x = (float(word["x0"])+float(word["x1"]))/2
            y = (float(word["y0"])+float(word["y1"]))/2
            text = word["text"].strip()
            if not x0<x<x1 or float(word["conf"])<.80:
                continue
            if re.fullmatch(r"\d+(?:\.\d+)?",text) and y1-.14*height<y<y1+.02*height:
                ticks.append((x,y,float(text)))
            if (re.fullmatch(r"[A-Z][A-Z0-9-]{1,12}",text) and y1-.02*height<y<y1+.13*height):
                names.append((x,y,float(word["y1"]),text))
        except (TypeError, ValueError, KeyError):
            continue
    if len(names)!=2 or names[0][3]==names[1][3]:
        return bounds
    left,right = sorted(names)
    if not .28*width<right[0]-left[0]<.70*width or abs(left[1]-right[1])>.025*height:
        return bounds
    split = (left[0]+right[0])/2
    for title, band in ((left, [t for t in ticks if t[0]<split]),(right,[t for t in ticks if t[0]>split])):
        band = sorted(t for t in band if 0<title[1]-t[1]<.14*height)
        if (len(band)<3 or any(b[2]<=a[2] for a,b in zip(band,band[1:])) or
                not band[0][0]<title[0]<band[-1][0]):
            return bounds
    return x0,y0,x1,max(y1, int(max(left[2],right[2]))+3)


_OCR_NOT_RUN = object()


def _boundary_aware_crop(image, box, sibling_boxes=None, candidate_id=None, chart_types=(), *,
                         ocr_boxes=_OCR_NOT_RUN):
    """Pad a candidate, recover edge-crossing text/strokes when safe, and report evidence."""
    import math

    geometry = _padded_crop_geometry(image.size, box)
    initial = tuple(geometry["crop_pixel_box"])
    candidate_px = tuple(geometry["original_pixel_box"])
    source_w, source_h = image.size
    full_image = candidate_px == (0, 0, source_w, source_h)
    if full_image:
        geometry["boundary_check"] = {
            "status": "not_needed", "before_pixel_box": list(initial),
            "after_pixel_box": list(initial), "text_contacts": [],
            "graphic_contacts": [], "reasons": ["候选框覆盖整张原图，无额外裁剪边界需扩展"],
        }
        return image.crop(initial).convert("RGB"), geometry

    tolerance = max(2, int(math.ceil(min(geometry["candidate_size"]) * 0.005)))
    guard = max(3, min(8, int(math.ceil(min(geometry["candidate_size"]) * 0.005))))
    if ocr_boxes is _OCR_NOT_RUN:
        ocr_boxes = _source_image_ocr_boxes(image)
    target = list(initial)
    text_contacts = []
    accepted_text_sides = set()
    rejected_text_sides = set()
    graphic_contacts = []
    graphic_expansion_sides = []
    graphic_filter_reasons = []
    reasons = []
    flags = list(geometry["review_flags"])
    unresolved = False
    side_names = {"left": "左", "right": "右", "top": "上", "bottom": "下"}
    describe_sides = lambda sides: "、".join(side_names.get(side, side) for side in sides)

    if ocr_boxes is None:
        unresolved = True
        flags.append("crop_boundary_ocr_unavailable_review")
        reasons.append("原图文字边界检测不可用；未据此扩大裁剪框，需人工确认")
    else:
        for word in ocr_boxes:
            try:
                sides = _box_near_crop_sides(word, initial, tolerance)
                if not sides:
                    continue
                confidence = float(word.get("conf", 0))
                overlap_ratio = _ocr_candidate_overlap_ratio(word, candidate_px)
                pixel_box = [
                    int(math.floor(word["x0"])), int(math.floor(word["y0"])),
                    int(math.ceil(word["x1"])), int(math.ceil(word["y1"])),
                ]
                accepted = (confidence >= 0.45 and
                            overlap_ratio >= REGION_CROP_OCR_MIN_CANDIDATE_OVERLAP_RATIO)
                if accepted:
                    filter_reason = "OCR 框与原始候选框交叠比例达到阈值，可作为本子图扩框证据"
                    accepted_text_sides.update(sides)
                elif confidence < 0.45:
                    filter_reason = "OCR 置信度低于阈值，不用于扩框"
                    rejected_text_sides.update(sides)
                else:
                    filter_reason = "与原始候选框交叠不足，可能仅位于留白区/相邻子图，不扩入"
                    rejected_text_sides.update(sides)
                text_contacts.append({
                    "text": str(word.get("text", "")),
                    "pixel_box": pixel_box,
                    "sides": sides,
                    "confidence": round(confidence, 4),
                    "candidate_overlap_ratio": round(overlap_ratio, 4),
                    "accepted": accepted,
                    "filter_reason": filter_reason,
                })
                if not accepted:
                    continue
                for side in sides:
                    if side == "left":
                        target[0] = min(target[0], pixel_box[0] - guard)
                    elif side == "top":
                        target[1] = min(target[1], pixel_box[1] - guard)
                    elif side == "right":
                        target[2] = max(target[2], pixel_box[2] + guard)
                    elif side == "bottom":
                        target[3] = max(target[3], pixel_box[3] + guard)
            except (TypeError, ValueError, KeyError):
                continue
        if accepted_text_sides:
            reasons.append("原图 OCR 文字框与原始候选框交叠充分，按证据扩框（%s）" %
                           describe_sides(sorted(accepted_text_sides)))
        if rejected_text_sides:
            unresolved = True
            flags.append("crop_boundary_margin_text_source_uncertain_review")
            reasons.append("留白边界存在 OCR 命中，但与原始候选框交叠不足；不作为扩框证据并待确认（%s）" %
                           describe_sides(sorted(rejected_text_sides)))

    # A graphic hit in padding alone may belong to a neighboring panel. Require
    # corroboration at the model's raw candidate edge before extending that side.
    initial_graphic_sides = _graphics_continuing_at_crop_edges(image, initial)
    candidate_graphic_sides = set(_graphics_continuing_at_crop_edges(image, candidate_px))
    graphic_contacts.extend(initial_graphic_sides)
    graphic_expansion_sides = [side for side in initial_graphic_sides
                               if side in candidate_graphic_sides]
    rejected_graphic_sides = [side for side in initial_graphic_sides
                              if side not in candidate_graphic_sides]
    if rejected_graphic_sides:
        unresolved = True
        flags.append("crop_boundary_margin_graphic_source_uncertain_review")
        graphic_filter_reasons.append(
            "候选框留白处虽有连续笔画，但原始候选边界无对应连续证据，不向该方向扩框：%s" %
            describe_sides(rejected_graphic_sides))
        reasons.extend(graphic_filter_reasons)

    # If an untrusted margin-only word is the sole reason to use a side, trim
    # that padding back enough to exclude the word, but never trim inside the
    # model candidate. Trusted text/graphics on the same side retain priority.
    tightened_sides = set()
    for contact in text_contacts:
        if contact["accepted"]:
            continue
        for side in contact["sides"]:
            if side in accepted_text_sides or side in graphic_expansion_sides:
                continue
            bx0, by0, bx1, by1 = contact["pixel_box"]
            if side == "left" and target[0] < bx1 + guard:
                target[0] = min(candidate_px[0], max(target[0], bx1 + guard))
            elif side == "top" and target[1] < by1 + guard:
                target[1] = min(candidate_px[1], max(target[1], by1 + guard))
            elif side == "right" and target[2] > bx0 - guard:
                target[2] = max(candidate_px[2], min(target[2], bx0 - guard))
            elif side == "bottom" and target[3] > by0 - guard:
                target[3] = max(candidate_px[3], min(target[3], by0 - guard))
            tightened_sides.add(side)
    if tightened_sides:
        reasons.append("为排除来源不确定的留白 OCR 内容，将裁剪边界收至候选框内侧安全边缘（%s）" %
                       describe_sides(sorted(tightened_sides)))

    if graphic_expansion_sides:
        step_x = max(8, min(32, int(math.ceil(geometry["candidate_size"][0] * 0.02))))
        step_y = max(8, min(32, int(math.ceil(geometry["candidate_size"][1] * 0.02))))
        max_growth = max(32, min(96, int(math.ceil(max(geometry["candidate_size"]) * 0.08))))
        growth = {"left": 0, "right": 0, "top": 0, "bottom": 0}
        # Existing OCR-driven extension is included in target. Iterate only on
        # sides corroborated at the raw candidate edge; never expand padding-only hits.
        for _ in range(12):
            current = (max(0, target[0]), max(0, target[1]),
                       min(source_w, target[2]), min(source_h, target[3]))
            still = [side for side in _graphics_continuing_at_crop_edges(image, current)
                     if side in graphic_expansion_sides]
            changed = False
            for side in still:
                step = step_x if side in ("left", "right") else step_y
                if growth[side] >= max_growth:
                    unresolved = True
                    continue
                amount = min(step, max_growth - growth[side])
                if side == "left" and current[0] > 0:
                    target[0] = max(0, target[0] - amount)
                elif side == "right" and current[2] < source_w:
                    target[2] = min(source_w, target[2] + amount)
                elif side == "top" and current[1] > 0:
                    target[1] = max(0, target[1] - amount)
                elif side == "bottom" and current[3] < source_h:
                    target[3] = min(source_h, target[3] + amount)
                else:
                    unresolved = True
                    continue
                growth[side] += amount
                changed = True
            if not changed:
                break
        reasons.append("图形笔画在原始候选框边界和裁剪边界均连续越界（%s），作为扩框证据" %
                       describe_sides(graphic_expansion_sides))

    bounded = (max(0, target[0]), max(0, target[1]),
               min(source_w, target[2]), min(source_h, target[3]))
    changed = bounded != initial
    collision = changed and _pixel_box_overlaps_sibling(
        bounded, sibling_boxes, image.size, candidate_id)
    if collision:
        bounded = initial
        unresolved = True
        flags.append("crop_boundary_expansion_neighbor_overlap_review")
        reasons.append("拟扩框会与相邻子图候选明显重叠；保留原框并待人工确认")
    elif changed:
        reasons.append("裁剪框已按原图像素坐标安全扩展并复裁")

    if isinstance(chart_types, (tuple, list)) and any(t in ("bar", "grouped_bar") for t in chart_types) and sibling_boxes:
        siblings = [_normalized_pixel_box(s["box"], image.size)[1] for s in sibling_boxes
                    if isinstance(s, dict) and s.get("id") != candidate_id and s.get("box")]
        title_neighbors = set()
        repaired = _bar_label_bounds(image, candidate_px, bounded, siblings, title_neighbors=title_neighbors)
        repaired = _paired_bar_axis_titles(ocr_boxes, repaired)
        repaired = (*repaired[:3], min(source_h, repaired[3]))
        if repaired != bounded and not _pixel_box_overlaps_sibling(repaired, sibling_boxes, image.size, candidate_id):
            bounded, changed = repaired, True
            reasons.append("根据独立纵轴、相邻柱体和空白间隔校正边界，保留横轴标签")
        elif title_neighbors and repaired[0] < bounded[0]:
            left_only = (repaired[0], *bounded[1:])
            others = [s for s in sibling_boxes if isinstance(s, dict) and s.get("box")
                      and tuple(_normalized_pixel_box(s["box"], image.size)[1]) not in title_neighbors]
            if not _pixel_box_overlaps_sibling(left_only, others, image.size, candidate_id):
                bounded, changed = left_only, True
                reasons.append("相邻子图各有独立纵轴，按两图间空白处补全截断的纵轴标题")

    remaining_text = []
    if ocr_boxes is not None:
        for word in ocr_boxes:
            try:
                if float(word.get("conf", 0)) >= 0.45:
                    remaining_text.extend(_box_near_crop_sides(word, bounded, 0))
            except (TypeError, ValueError, KeyError):
                continue
    remaining_graphics = _graphics_continuing_at_crop_edges(image, bounded)
    if remaining_text:
        unresolved = True
        flags.append("crop_boundary_text_still_touches_review")
        reasons.append("扩框后仍有文字框接触裁剪边界（%s）；无法确认字形完整" % describe_sides(sorted(set(remaining_text))))
    if remaining_graphics:
        unresolved = True
        flags.append("crop_boundary_graphics_still_continue_review")
        reasons.append("扩框后图形笔画仍穿越裁剪边界（%s）；无法确认图形完整" % describe_sides(remaining_graphics))

    geometry["initial_crop_pixel_box"] = list(initial)
    geometry["crop_pixel_box"] = list(bounded)
    geometry["crop_size"] = [bounded[2] - bounded[0], bounded[3] - bounded[1]]
    geometry["review_flags"] = list(dict.fromkeys(flags))
    geometry["boundary_check"] = {
        "status": "review_required" if unresolved else ("auto_expanded" if changed else "clear"),
        "before_pixel_box": list(initial), "after_pixel_box": list(bounded),
        "text_contacts": text_contacts,
        "graphic_contacts": graphic_contacts,
        "graphic_expansion_sides": graphic_expansion_sides,
        "graphic_filter_reasons": graphic_filter_reasons,
        "reasons": reasons or ["未检测到文字框或图形笔画接触裁剪边界"],
    }
    return image.crop(bounded).convert("RGB"), geometry


def _enhancement_kind(types):
    types = set(types or ())
    if types.intersection({"bar", "grouped_bar", "stacked_bar"}):
        return "bar"
    return next((kind for kind in ("line", "scatter", "pie") if kind in types), None)


def _reader_crop(blob, filename, candidate, kind, *, image_rule=None):
    """Bind pixel rules and displayed evidence to the same reader input."""
    crop, info = _crop_chart_candidate(blob, filename, candidate)
    evidence = {key: info[key] for key in ("crop_size", "crop_artifact", "crop_preview_data_url", "crop_pixel_box")}
    if image_rule is not None and not image_rule.get("reader_input_sha256"):
        # Legacy pixel rules were drawn on the original crop.
        evidence["enhancement"] = {"status": "legacy_rule", "reader_input": "original",
                                   "source_size": info["crop_size"]}
        return crop, evidence
    image, meta, preview = _enhance_crop_artifacts(
        crop, info["crop_artifact"], chart_kind=kind, source_pdf=blob if info["pdf_page"] is not None else None,
        pdf_page=info["pdf_page"], crop_box=info["crop_pixel_box"], page_image_size=info["original_size"])
    if image_rule is not None and image_rule["reader_input_sha256"] != meta["output_sha256"]:
        raise ValueError("子图或增强设置已变化，请重新生成图片规则")
    evidence.update(crop_size=meta["reader_input_size"], enhancement=meta, enhanced_preview_data_url=preview)
    return image, evidence


def _render_candidate_crop_artifacts(image, box, source_bytes, candidate_id,
                                     sibling_boxes=None, *, pdf_page=None, chart_types=(),
                                     ocr_boxes=_OCR_NOT_RUN):
    """Render one boundary-checked crop and its conservative enhanced evidence."""
    from io import BytesIO

    crop, geometry = _boundary_aware_crop(
        image, box, sibling_boxes=sibling_boxes, candidate_id=candidate_id, chart_types=chart_types,
        ocr_boxes=ocr_boxes)
    output = BytesIO()
    crop.save(output, format="PNG")
    crop_png = output.getvalue()
    preview_data_url, preview_jpeg = _preview_data_url_for_crop(crop)
    artifacts = _save_region_artifacts(source_bytes, candidate_id, crop_png, preview_jpeg)
    _, enhancement, enhanced_preview = _enhance_crop_artifacts(
        crop_png, artifacts, source_pdf=source_bytes if pdf_page is not None else None,
        pdf_page=pdf_page, crop_box=geometry["crop_pixel_box"], page_image_size=image.size,
        chart_kind=_enhancement_kind(chart_types))
    return crop, geometry, preview_data_url, artifacts, enhancement, enhanced_preview


def _save_region_artifacts(source_bytes, candidate_id, crop_png, preview_jpeg):
    """Persist immutable crop/preview artifacts under source+content-derived IDs."""
    import hashlib

    source_sha = hashlib.sha256(bytes(source_bytes)).hexdigest()
    crop_sha = hashlib.sha256(crop_png).hexdigest()
    preview_sha = hashlib.sha256(preview_jpeg).hexdigest()
    candidate_key = hashlib.sha256(str(candidate_id).encode("utf-8")).hexdigest()[:16]
    artifact_key = hashlib.sha256((source_sha + candidate_key + crop_sha).encode()).hexdigest()[:24]
    relative_dir = Path("chart_region_crops") / source_sha[:24] / candidate_key / artifact_key
    directory = config.DATA_DIR / relative_dir
    directory.mkdir(parents=True, exist_ok=True)
    crop_path = directory / "crop.png"
    preview_path = directory / "preview.jpg"
    # Artifacts are deterministic for these immutable inputs; never mutate the
    # uploaded source, and never replace a non-identical existing artifact.
    for path, content in ((crop_path, crop_png), (preview_path, preview_jpeg)):
        if path.exists():
            if path.read_bytes() != content:
                raise ValueError("裁剪文件标识冲突，拒绝覆盖已有结果")
        else:
            path.write_bytes(content)
    return {
        "artifact_id": artifact_key,
        "crop_path": str(relative_dir / "crop.png").replace("\\", "/"),
        "crop_absolute_path": str(crop_path.resolve()),
        "preview_path": str(relative_dir / "preview.jpg").replace("\\", "/"),
        "crop_sha256": crop_sha,
        "preview_sha256": preview_sha,
    }


def _render_pdf_candidate_page(page):
    """Use the same pixel coordinate system for detection, previews and crops."""
    import pymupdf

    scale = min(150 / 72, 2048 / max(1.0, page.rect.width, page.rect.height))
    return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)


def _crop_chart_candidate(blob, filename, candidate):
    """Validate VLM geometry, pad/clamp a working copy, and return crop evidence."""
    import hashlib
    from io import BytesIO
    from PIL import Image, UnidentifiedImageError

    if not isinstance(candidate, dict):
        raise ValueError("candidate 必须是对象")
    candidate_id = candidate.get("id")
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ValueError("candidate 缺少有效候选 ID")
    box = candidate.get("box")
    suffix = Path(filename).suffix.lower()
    pdf_page = None
    if suffix == ".pdf":
        page_value = candidate.get("page")
        if isinstance(page_value, bool) or not isinstance(page_value, int) or page_value < 1:
            raise ValueError("PDF 候选缺少有效页码（页码从 1 开始）")
        try:
            import pymupdf
        except ImportError as exc:
            raise ValueError("PDF 裁剪不可用：缺少 PyMuPDF") from exc
        try:
            document = pymupdf.open(stream=bytes(blob), filetype="pdf")
            with document:
                if page_value > len(document):
                    raise ValueError("PDF 页码超出范围：文档共 %d 页，请重新生成候选" % len(document))
                page = document[page_value - 1]
                pix = _render_pdf_candidate_page(page)
                image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("无效 PDF 或无法渲染指定页面") from exc
        pdf_page = page_value
    elif suffix in {".png", ".jpg", ".jpeg"}:
        try:
            with Image.open(BytesIO(blob)) as decoded:
                if decoded.format not in {"PNG", "JPEG"}:
                    raise ValueError("上传内容与文件扩展名不符：仅支持 PNG/JPEG")
                decoded.load()
                image = decoded.convert("RGB").copy()
        except (UnidentifiedImageError, OSError, SyntaxError) as exc:
            raise ValueError("图片文件损坏或格式无效，请上传有效 PNG/JPEG") from exc
        page_value = candidate.get("page")
        if page_value not in (None, 1):
            raise ValueError("图片候选页码无效：图片仅有第 1 页")
    else:
        raise ValueError("子图读取仅支持 PDF、PNG、JPEG")

    normalized, pixel_box = _normalized_pixel_box(box, image.size)
    crop, geometry = _boundary_aware_crop(
        image, normalized, sibling_boxes=candidate.get("sibling_boxes", []),
        candidate_id=candidate_id, chart_types=candidate.get("chart_types", []))
    flags = list(geometry["review_flags"])
    # Geometric sibling checks only add a review flag; they never change the
    # model's panel count or split a candidate.
    sibling_boxes = candidate.get("sibling_boxes", [])
    if not isinstance(sibling_boxes, list):
        raise ValueError("sibling_boxes 必须是数组")
    if _obvious_box_overlap(normalized, sibling_boxes, image.size, candidate_id):
        flags.append("overlapping_candidate_boxes_review")
    for flag in candidate.get("review_flags", []):
        if isinstance(flag, str) and flag not in flags:
            flags.append(flag)
    output = BytesIO()
    crop.save(output, format="PNG")
    crop_png = output.getvalue()
    preview_data_url, preview_jpeg = _preview_data_url_for_crop(crop)
    artifacts = _save_region_artifacts(blob, candidate_id, crop_png, preview_jpeg)
    review_required = bool(candidate.get("review_required")) or any(
        _crop_review_flag_requires_confirmation(flag) for flag in flags
    )
    return crop_png, {
        "source_filename": Path(filename).name,
        "pdf_page": pdf_page,
        "candidate_id": candidate_id,
        "candidate_label": candidate.get("label") if isinstance(candidate.get("label"), str) else None,
        "original_box": [round(v, 8) for v in normalized],
        "original_pixel_box": pixel_box,
        "initial_crop_pixel_box": geometry.get("initial_crop_pixel_box", geometry["crop_pixel_box"]),
        "crop_pixel_box": geometry["crop_pixel_box"],
        "crop_boundary_check": geometry.get("boundary_check"),
        "original_size": list(image.size),
        "candidate_size": geometry["candidate_size"],
        "crop_size": geometry["crop_size"],
        "margin_px": geometry["margin_px"],
        "margin_clamped": geometry["margin_clamped"],
        "coordinates": "normalized_xyxy_0_1",
        "review_flags": flags,
        "review_required": review_required,
        "crop_preview_data_url": preview_data_url,
        "crop_artifact": artifacts,
        "source_sha256": hashlib.sha256(bytes(blob)).hexdigest(),
    }


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

def _register_routes(app):
    @app.get("/api/reading-demo")
    def reading_demo():
        """Locked single-sample chart reading demo (s0338). No path params."""
        from .read_demo import DemoUnavailable
        try:
            return jsonify(read_demo.build_payload())
        except DemoUnavailable as exc:
            return _error(str(exc), 503)
        except Exception as exc:  # defensive: fail closed, never guess a value
            app.logger.exception("reading demo failed")
            return _error("单图读数演示暂不可用：%s" % type(exc).__name__, 503)

    @app.get("/api/reading-demo/image")
    def reading_demo_image():
        """The actual locked dataset image (no arbitrary file access)."""
        from .read_demo import DemoUnavailable, _paths
        try:
            fig, _ = _paths()
            return send_file(str(fig), mimetype="image/png", as_attachment=False)
        except DemoUnavailable as exc:
            return _error(str(exc), 503)

    def _detect_pdf_candidate_pages(blob, filename, provider_id):
        """Ask the configured VLM to interpret each complete rendered PDF page."""
        from io import BytesIO
        import pymupdf
        from PIL import Image
        from . import vlm_subplot_detector

        with pymupdf.open(stream=blob, filetype="pdf") as document:
            page_count = len(document)
            if page_count < 1:
                raise ValueError("PDF 中没有可读取页面")
            pages = []
            all_candidates = []
            any_composite = False
            for page_index in range(min(page_count, 12)):
                page = document[page_index]
                pix = _render_pdf_candidate_page(page)
                preview = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                image_buffer = BytesIO()
                preview.save(image_buffer, format="PNG", optimize=True)
                detection = vlm_subplot_detector.detect_subplots(
                    image_buffer.getvalue(), provider_id=provider_id)
                any_composite = any_composite or detection["is_composite"]
                candidates = []
                for panel in detection["panels"]:
                    full_page = (not detection["is_composite"] and
                                 panel["normalized_box"] == [0.0, 0.0, 1.0, 1.0])
                    flags = list(panel["review_flags"])
                    candidate = {
                        "id": panel["id"], "label": panel["label"],
                        "box": panel["normalized_box"],
                        "shared_axes_group": panel["shared_axes_group"],
                        "chart_types": panel["chart_types"],
                        "confidence": panel["confidence"], "review_flags": flags,
                        "review_required": False if full_page else any(
                            any(term in flag.casefold() for term in
                                ("边界", "候选框", "重叠", "截断", "boundary", "box", "overlap"))
                            for flag in flags),
                        "source": "PDF页面视觉大模型候选", "page": page_index + 1,
                    }
                    candidates.append(candidate)
                pages.append({"page": page_index + 1,
                              "image_size": [pix.width, pix.height],
                              "status": "ok", "reason": "视觉大模型整页判断与候选框",
                              "candidates": candidates})
                all_candidates.extend(candidates)
        processed = len(pages)
        return {
            "status": "ok", "kind": "pdf", "detection_method": "vlm",
            "is_composite": any_composite,
            "reason": "视觉大模型逐页查看完整 PDF 页面并提出候选框；请选择目标子图后继续读图。",
            "coordinates": "normalized_xyxy_0_1", "page_count": page_count,
            "processed_page_count": processed, "truncated": page_count > processed,
            "pages": pages, "candidates": all_candidates, "source_filename": filename,
        }

    @app.post("/api/chart-upload/regions")
    def chart_upload_regions():
        """Propose reviewable crop regions from one raster or a bounded PDF prefix."""
        from io import BytesIO
        from PIL import Image
        from . import vlm_subplot_detector

        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return _error("请上传 PNG/JPEG 图片或 PDF")
        filename = _safe_name(uploaded.filename, "figure")
        suffix = Path(filename).suffix.lower()
        if suffix not in {".pdf", ".png", ".jpg", ".jpeg"}:
            return _error("候选区域仅支持 PDF、PNG、JPEG")
        blob = uploaded.read()
        if not blob:
            return _error("上传文件为空")
        image_asset = None
        try:
            if suffix == ".pdf":
                if not blob.startswith(b"%PDF-"):
                    return _error("上传内容不是有效 PDF")
                import pymupdf
                payload = _detect_pdf_candidate_pages(
                    blob, filename, request.form.get("provider_id") or None)
                with pymupdf.open(stream=blob, filetype="pdf") as document:
                    for page_data in payload["pages"]:
                        page = document[page_data["page"] - 1]
                        pix = _render_pdf_candidate_page(page)
                        preview = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                        siblings = [{"id": item["id"], "box": item["box"]}
                                    for item in page_data["candidates"]]
                        for candidate in page_data["candidates"]:
                            (_, geometry, candidate["preview_data_url"], candidate["crop_artifact"],
                             candidate["enhancement"], candidate["enhanced_preview_data_url"]) = _render_candidate_crop_artifacts(
                                preview, candidate["box"], blob, candidate["id"], siblings,
                                pdf_page=page_data["page"], chart_types=candidate.get("chart_types", []))
                            if _obvious_box_overlap(candidate["box"], siblings, preview.size, candidate["id"]):
                                geometry["review_flags"].append("overlapping_candidate_boxes_review")
                            candidate["initial_crop_pixel_box"] = geometry.get("initial_crop_pixel_box", geometry["crop_pixel_box"])
                            candidate["crop_pixel_box"] = geometry["crop_pixel_box"]
                            candidate["crop_boundary_check"] = geometry.get("boundary_check")
                            candidate["crop_margin_clamped"] = geometry["margin_clamped"]
                            candidate["crop_review_flags"] = geometry["review_flags"]
                            candidate["review_required"] = bool(candidate.get("review_required")) or bool(geometry["review_flags"])
            else:
                image_asset = _prepare_chart_image(blob, filename)
                image_meta = _asset_metadata(image_asset)
                # The VLM sees the complete immutable original. Python uses only
                # a separate working copy for the requested candidate previews.
                detection = vlm_subplot_detector.detect_subplots(
                    image_asset.original_bytes,
                    provider_id=request.form.get("provider_id") or None,
                )
                image = image_asset.open_working_copy().convert("RGB")
                candidates = []
                detection_siblings = [{"id": panel["id"], "box": panel["normalized_box"]}
                                      for panel in detection["panels"]]
                # All crop boundaries use word boxes in the same source-image coordinates.
                ocr_boxes = _OCR_NOT_RUN
                if len(detection_siblings) > 1 and any(
                        {"bar", "grouped_bar", "stacked_bar"} & set(p["chart_types"])
                        for p in detection["panels"]):
                    ocr_boxes = _source_image_ocr_boxes(image)
                for panel in detection["panels"]:
                    is_single_full_image = (
                        not detection["is_composite"]
                        and panel["normalized_box"] == [0.0, 0.0, 1.0, 1.0]
                    )
                    candidate = {
                        "id": panel["id"],
                        "label": panel["label"],
                        "box": panel["normalized_box"],
                        "shared_axes_group": panel["shared_axes_group"],
                        "chart_types": panel["chart_types"],
                        "confidence": panel["confidence"],
                        "review_flags": panel["review_flags"],
                        "review_required": False if is_single_full_image else any(
                            any(term in flag.casefold() for term in
                                ("边界", "候选框", "重叠", "截断", "boundary", "box", "overlap"))
                            for flag in panel["review_flags"]
                        ),
                        "source": "视觉大模型候选",
                        "page": 1,
                    }
                    (_, geometry, candidate["preview_data_url"], candidate["crop_artifact"],
                     candidate["enhancement"], candidate["enhanced_preview_data_url"]) = _render_candidate_crop_artifacts(
                        image, candidate["box"], image_asset.original_bytes, candidate["id"], detection_siblings,
                        chart_types=candidate["chart_types"], ocr_boxes=ocr_boxes)
                    if _obvious_box_overlap(candidate["box"], detection_siblings, image.size, candidate["id"]):
                        geometry["review_flags"].append("overlapping_candidate_boxes_review")
                    candidate["initial_crop_pixel_box"] = geometry.get("initial_crop_pixel_box", geometry["crop_pixel_box"])
                    candidate["crop_pixel_box"] = geometry["crop_pixel_box"]
                    candidate["crop_boundary_check"] = geometry.get("boundary_check")
                    candidate["crop_margin_clamped"] = geometry["margin_clamped"]
                    candidate["crop_review_flags"] = geometry["review_flags"]
                    candidate["review_required"] = candidate["review_required"] or bool(geometry["review_flags"])
                    candidates.append(candidate)
                image_size = [image.width, image.height]
                payload = {
                    "status": "ok", "kind": "image", "detection_method": "vlm",
                    "is_composite": detection["is_composite"],
                    "reason": (
                        "视觉大模型判定为单图，完整图像框将直接进入裁剪与轻量增强流程，结果供后续读图。"
                        if not detection["is_composite"]
                        else "视觉大模型根据整图提出复合图子图候选框；预览供用户选取。"
                    ),
                    "coordinates": "normalized_xyxy_0_1",
                    "image_size": image_size, "page_count": 1,
                    "processed_page_count": 1, "truncated": False,
                    "pages": [{"page": 1, "image_size": image_size,
                               "status": "ok", "reason": "视觉大模型候选",
                               "candidates": candidates}],
                    "candidates": candidates,
                    "image_asset": image_meta,
                }
                source = request.files.get('source')
                if source and source.filename and source.filename.lower().endswith(('.xlsx', '.xlsm')):
                    from .scatter_coverage import recommend_panel
                    try:
                        payload['source_recommendation'] = recommend_panel(image_asset.original_bytes, source.read(), candidates, provider_id=request.form.get('provider_id'))
                    except Exception:
                        app.logger.warning('Unable to recommend a source-linked panel', exc_info=True)
                        payload['source_recommendation'] = {'panel_id': None, 'reason': 'AI 推荐暂时失败，可点击重新推荐或手动选择子图。', 'status': 'error'}
                return jsonify(payload)
            payload["kind"] = "pdf"
            return jsonify(payload)
        except vlm_subplot_detector.VLMSubplotDetectorError as exc:
            status = 503 if exc.code in {
                "missing_api_key", "quota_exceeded", "model_unavailable", "provider_unavailable"
            } else 422
            return jsonify({"error": str(exc), "code": exc.code}), status
        except Exception as exc:
            app.logger.exception("chart region candidate generation failed")
            if suffix != ".pdf":
                return _error("图像校验/保存或候选区域生成失败：%s" % type(exc).__name__, 422)
            return _error("候选区域生成失败：%s" % type(exc).__name__, 422)

    @app.post("/api/chart-upload/general/read")
    def chart_general_read():
        from .general_chart_reader import read_chart_direct, chart_points_csv
        from .vlm_chart_reader import VLMChartReaderError
        try:
            uploaded = request.files.get('file')
            if not uploaded or not uploaded.filename:
                return _error('请上传图表图片', 400)
            candidate = json.loads(request.form.get('candidate') or 'null')
            source_bytes = uploaded.read()
            enhanced, evidence = _reader_crop(source_bytes, _safe_name(uploaded.filename, 'figure.png'), candidate, _enhancement_kind((candidate or {}).get('chart_types')))
            data = read_chart_direct(enhanced, chart_id=str(candidate.get('id', 'chart')), provider_id=request.form.get('provider_id'))
            return jsonify({'chart': data, 'chart_csv': chart_points_csv(data), **evidence, 'crop_size': evidence['enhancement']['source_size']})
        except VLMChartReaderError as exc:
            return jsonify({'error': str(exc), 'code': exc.code}), 422
        except (ValueError, TypeError, KeyError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('general chart reading failed')
            return _error('图表读取失败，请检查图片和模型配置', 422)

    @app.post("/api/chart-upload/general/pie-read")
    def chart_general_pie_read():
        from .general_chart_reader import read_pie_chart, chart_points_csv
        from .vlm_chart_reader import VLMChartReaderError
        try:
            uploaded = request.files.get('file')
            if not uploaded or not uploaded.filename:
                return _error('请上传图表图片', 400)
            candidate = json.loads(request.form.get('candidate') or 'null')
            source_bytes = uploaded.read()
            enhanced, evidence = _reader_crop(source_bytes, _safe_name(uploaded.filename, 'figure.png'), candidate, 'pie')
            data = read_pie_chart(enhanced, chart_id=str(candidate.get('id', 'chart')),
                                  provider_id=request.form.get('provider_id'))
            import base64
            return jsonify({'chart': data, 'chart_csv': chart_points_csv(data), **evidence,
                            'reader_image_data_url': "data:image/png;base64," + base64.b64encode(enhanced).decode("ascii")})
        except VLMChartReaderError as exc:
            return jsonify({'error': str(exc), 'code': exc.code}), 422
        except (ValueError, TypeError, KeyError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('pie chart reading failed')
            return _error('饼图读取失败，请检查图片和模型配置', 422)

    @app.post("/api/chart-upload/general/source-proposal")
    def chart_general_source_proposal():
        from .general_chart_workflow import propose_source_mapping
        try:
            source = request.files.get('source')
            if not source:
                return _error('请上传 XLSX 源表', 400)
            chart = json.loads(request.form.get('chart') or '{}')
            return jsonify(propose_source_mapping(source.read(), chart, provider_id=request.form.get('provider_id')))
        except (ValueError, TypeError, KeyError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('general source recommendation failed')
            return _error('源表推荐失败，请检查工作簿和模型配置', 422)

    @app.post("/api/chart-upload/general/compare")
    def chart_general_compare():
        import csv
        import io
        from .general_chart_workflow import extract_source_rows, score_expected_categories
        try:
            source = request.files.get('source')
            if not source:
                return _error('请上传 XLSX 源表', 400)
            chart = json.loads(request.form.get('chart') or '{}')
            points = chart.get('points')
            if not isinstance(points, list) or len(points) > 5000:
                raise ValueError('图读数据无效')
            sheet = request.form.get('sheet', '').strip()
            header = int(request.form.get('header_row', '1'))
            cat_col = request.form.get('category_column', '').strip()
            val_col = request.form.get('value_column', '').strip()
            series_col = request.form.get('series_column', '').strip()
            tolerance = float(request.form.get('tolerance', '0.1'))
            if not 0 <= tolerance <= 1e9:
                raise ValueError('误差范围无效')
            source_rows_text = request.form.get('source_rows')
            source_rows = None
            if source_rows_text:
                try:
                    source_rows = json.loads(source_rows_text)
                except (ValueError, TypeError):
                    raise ValueError('指定源数据行必须是 JSON 整数数组') from None
            rows = extract_source_rows(source.read(), sheet, header, cat_col, val_col,
                                       series_col or None, source_rows=source_rows)
            lookup = {}
            for row in rows:
                key = (row['category'].strip().casefold(), row.get('series', '').strip().casefold())
                lookup.setdefault(key, []).append(row)
            results = []
            chart_counts = {}
            for point in points:
                if not isinstance(point, dict):
                    raise ValueError('图读数据点格式无效')
                key = (str(point.get('category', '')).strip().casefold(), str(point.get('series', '')).strip().casefold())
                if key:
                    chart_counts[key] = chart_counts.get(key, 0) + 1
            for point in points:
                key = (str(point.get('category', '')).strip().casefold(), str(point.get('series', '')).strip().casefold())
                choices = lookup.get(key, [])
                value = point.get('value')
                valid = (bool(key[0]) and chart_counts.get(key) == 1 and (not key[1] or bool(series_col))
                    and len(choices) == 1 and choices[0]['status'] == 'ready'
                    and (point.get('status') in (None, 'recognized'))
                    and choices[0]['value'] is not None
                    and isinstance(value, (int, float)) and not isinstance(value, bool)
                    and __import__('math').isfinite(value))
                delta = value - choices[0]['value'] if valid else None
                chosen = choices[0] if len(choices) == 1 else None
                results.append({'category': point.get('category', ''), 'series': point.get('series', ''), 'image_value': value,
                    'source_value': chosen['value'] if chosen else None,
                    'source_sheet': chosen['sheet'] if chosen else None,
                    'category_cell': chosen['category_cell'] if chosen else None,
                    'series_cell': chosen.get('series_cell') if chosen else None,
                    'source_cell': chosen['value_cell'] if chosen else None,
                    'difference': delta, 'status': ('符合' if abs(delta) <= tolerance else '差异') if valid else '待确认'})
            output = io.StringIO(newline='')
            fields = ['category', 'value', 'sheet', 'category_cell', 'value_cell', 'status'] + (['series', 'series_cell'] if series_col else [])
            writer = csv.DictWriter(output, fieldnames=fields, lineterminator='\n')
            writer.writeheader(); writer.writerows(rows)
            comparison_output = io.StringIO(newline='')
            comparison_fields = ['category', 'series', 'image_value', 'source_value', 'source_sheet',
                                 'category_cell', 'series_cell', 'source_cell', 'difference', 'status']
            comparison_writer = csv.DictWriter(comparison_output, fieldnames=comparison_fields,
                                               lineterminator='\n')
            comparison_writer.writeheader()
            comparison_writer.writerows(results)
            expected_text = request.form.get('expected_categories', '').strip()
            score = None
            if expected_text:
                if request.form.get('confirm_single_series_units') != '1':
                    raise ValueError('计算准确率前请确认清单完整、系列和单位一致')
                if not series_col and any(str(p.get('series', '')).strip() for p in points):
                    raise ValueError('多系列图表必须指定源表系列列')
                score = score_expected_categories(results, expected_text.splitlines(), rows, multi_series=bool(series_col))
            return jsonify({'source_csv': output.getvalue(), 'comparison_csv': comparison_output.getvalue(),
                'rows': results, 'sheet': sheet, 'tolerance': tolerance,
                'score': score, 'message': '逐项结果按类别及系列比较数值，单位须人工核对；完整准确率须提供人工核对的全部预期类别。'})
        except (ValueError, TypeError, KeyError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('general source comparison failed')
            return _error('源表比较失败，请检查工作表和列', 422)

    @app.post("/api/chart-upload/general/pie-proposal")
    def chart_general_pie_proposal():
        from .pie_aggregation import propose_aggregation_rule
        try:
            source = request.files.get('source')
            if not source:
                return _error('请上传 XLSX 源表', 400)
            chart = json.loads(request.form.get('chart') or '{}')
            return jsonify(propose_aggregation_rule(source.read(), chart, selected_sheet=request.form.get('sheet') or None))
        except (ValueError, TypeError, KeyError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('pie aggregation proposal failed')
            return _error('聚合规则推荐失败，请检查工作簿和模型配置', 422)

    @app.post("/api/chart-upload/general/pie-compare")
    def chart_general_pie_compare():
        from .pie_aggregation import (aggregate_pie_source, comparison_csv,
                                      compare_pie, source_rows_csv)
        try:
            source = request.files.get('source')
            if not source:
                return _error('请上传 XLSX 源表', 400)
            chart = json.loads(request.form.get('chart') or '{}')
            rule = json.loads(request.form.get('rule') or '{}')
            tolerance = float(request.form.get('tolerance', '1.0'))
            rows = aggregate_pie_source(source.read(), rule)
            comparison = compare_pie(chart, rows, tolerance)
            return jsonify({
                'source_csv': source_rows_csv(rows),
                'comparison_csv': comparison_csv(comparison),
                'rows': comparison['rows'],
                'total_groups': rows[0]['total_groups'] if rows else None,
                'tolerance': comparison['tolerance'],
                'score': {
                    'accuracy': comparison['accuracy'], 'correct': comparison['correct'],
                    'total': comparison['total'], 'missing': comparison['missing'],
                    'extra_count': comparison['extra'], 'note': comparison['note'],
                },
                'message': '按聚合规则分组分桶后与图读扇区比较，单位和分桶口径须人工核对。',
            })
        except (ValueError, TypeError, KeyError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('pie aggregation compare failed')
            return _error('聚合比较失败，请检查规则和工作表', 422)

    @app.post("/api/chart-upload/recommendations")
    def chart_source_recommendations():
        from .scatter_coverage import recommend_panel
        try:
            image, source = request.files.get('file'), request.files.get('source')
            if not image or not source or not source.filename.lower().endswith(('.xlsx', '.xlsm')):
                return _error('请提供图片和 XLSX 源表', 400)
            image_bytes = image.read(config.MAX_UPLOAD_BYTES + 1)
            source_bytes = source.read(config.MAX_SOURCE_BYTES + 1)
            if len(image_bytes) > config.MAX_UPLOAD_BYTES or len(source_bytes) > config.MAX_SOURCE_BYTES:
                return _error('输入文件过大', 413)
            candidates = json.loads(request.form.get('candidates') or '[]')
            if not isinstance(candidates, list) or not candidates or len(candidates) > 100:
                return _error('子图候选无效，请重新定位', 400)
            return jsonify(recommend_panel(image_bytes, source_bytes, candidates, provider_id=request.form.get('provider_id')))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return _error('AI 推荐失败：' + str(exc)[:200], 422)
        except Exception:
            app.logger.exception('Source recommendation failed')
            return _error('AI 推荐失败，请检查模型配置后重试', 422)

    @app.post("/api/chart-upload/line/sheets")
    def chart_line_sheets():
        from io import BytesIO
        from openpyxl import load_workbook
        try:
            source = request.files.get('source')
            if not source or not source.filename.lower().endswith(('.xlsx', '.xlsm')):
                return _error('请选择 XLSX 源表', 400)
            data = source.read(config.MAX_SOURCE_BYTES + 1)
            if len(data) > config.MAX_SOURCE_BYTES:
                return _error('源表文件过大', 413)
            book = load_workbook(BytesIO(data), read_only=True, data_only=False)
            try:
                return jsonify({'sheets':book.sheetnames[:100]})
            finally:
                book.close()
        except Exception:
            app.logger.exception('line workbook listing failed')
            return _error('无法读取 XLSX 工作表', 422)

    @app.post("/api/chart-upload/line/rules")
    def chart_line_rules():
        from . import line_chart
        try:
            uploaded, source = request.files.get('file'), request.files.get('source')
            if not uploaded or not source:
                return _error('请上传图片及 XLSX 源表', 400)
            candidate = json.loads(request.form.get('candidate') or 'null')
            image = uploaded.read(config.MAX_UPLOAD_BYTES + 1)
            workbook = source.read(config.MAX_SOURCE_BYTES + 1)
            if len(image) > config.MAX_UPLOAD_BYTES or len(workbook) > config.MAX_SOURCE_BYTES:
                return _error('输入文件过大', 413)
            crop, evidence = _reader_crop(image, _safe_name(uploaded.filename, 'figure.png'), candidate, 'line')
            image_rule = line_chart.image_rules(crop)
            label = candidate.get('label') or candidate.get('id', '')
            figure_match = re.search(r'fig(?:ure)?[\s_.-]*(\d+)', uploaded.filename or '', re.I)
            figure_number = figure_match.group(1) if figure_match else ''
            source_rule = line_chart.source_rules(workbook, image_rule, (request.form.get('sheet') or '').strip(), label, figure_number)
            image_rule = {**image_rule, 'reader_input_sha256': evidence['enhancement']['output_sha256']}
            return jsonify({'image_rule': image_rule, 'source_rule': source_rule, **evidence})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return _error('折线图规则生成失败：' + str(exc), 422)
        except Exception:
            app.logger.exception('line rules failed')
            return _error('折线图规则生成失败，请检查图片、源表及模型配置', 422)

    @app.post("/api/chart-upload/line/compare")
    def chart_line_compare():
        from . import line_chart
        try:
            uploaded, source = request.files.get('file'), request.files.get('source')
            if not uploaded or not source:
                return _error('请上传图片及 XLSX 源表', 400)
            candidate = json.loads(request.form.get('candidate') or 'null')
            image = uploaded.read(config.MAX_UPLOAD_BYTES + 1)
            workbook = source.read(config.MAX_SOURCE_BYTES + 1)
            if len(image) > config.MAX_UPLOAD_BYTES or len(workbook) > config.MAX_SOURCE_BYTES:
                return _error('输入文件过大', 413)
            image_rule = json.loads(request.form.get('image_rule') or '{}')
            crop, evidence = _reader_crop(image, _safe_name(uploaded.filename, 'figure.png'), candidate, 'line', image_rule=image_rule)
            source_rule = json.loads(request.form.get('source_rule') or '{}')
            figure_match = re.search(r'fig(?:ure)?[\s_.-]*(\d+)', uploaded.filename or '', re.I)
            line_chart.validate_source_alignment(workbook, image_rule, source_rule,
                candidate.get('label') or candidate.get('id', ''), figure_match.group(1) if figure_match else '')
            result = line_chart.run(crop, workbook, image_rule, source_rule, candidate['id'], json.loads(request.form.get('shared_confirmations') or '[]'))
            result.update(evidence)
            return jsonify(result)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return _error('折线图核验失败：' + str(exc), 422)
        except Exception:
            app.logger.exception('line comparison failed')
            return _error('折线图核验失败，请检查图片和规则', 422)

    @app.post("/api/chart-upload/line/run")
    def chart_line_run():
        from . import line_chart
        try:
            uploaded, source = request.files.get('file'), request.files.get('source')
            if not uploaded or not source or not source.filename.lower().endswith(('.xlsx','.xlsm')):
                return _error('请上传图片及对应的 XLSX 源表', 400)
            image_bytes=uploaded.read(config.MAX_UPLOAD_BYTES+1)
            source_bytes=source.read(config.MAX_SOURCE_BYTES+1)
            if len(image_bytes)>config.MAX_UPLOAD_BYTES or len(source_bytes)>config.MAX_SOURCE_BYTES:
                return _error('输入文件过大', 413)
            candidate=json.loads(request.form.get('candidate') or 'null')
            crop, evidence = _reader_crop(image_bytes, _safe_name(uploaded.filename, 'figure.png'), candidate, 'line')
            # Image inference is completed before workbook structure is inspected.
            image_rule=line_chart.image_rules(crop)
            selected_sheet=(request.form.get('sheet') or '').strip()
            label=candidate.get('label') or candidate.get('id','')
            figure_match=re.search(r'fig(?:ure)?[\s_.-]*(\d+)', uploaded.filename or '', re.I)
            table_rule=line_chart.source_rules(source_bytes,image_rule,selected_sheet,label,figure_match.group(1) if figure_match else '')
            result=line_chart.run(crop,source_bytes,image_rule,table_rule,candidate['id'])
            result.update(evidence)
            return jsonify(result)
        except (ValueError,KeyError,TypeError,json.JSONDecodeError) as exc:
            return _error('折线图核验失败：'+str(exc),422)
        except Exception:
            app.logger.exception('line chart analysis failed')
            return _error('折线图核验失败，请检查图片、源表及模型配置',422)

    @app.post("/api/chart-upload/scatter/rules")
    def chart_scatter_rules():
        from .scatter_coverage import propose_image_rules, propose_source_rules
        try:
            uploaded, source = request.files.get('file'), request.files.get('source')
            if not uploaded or not source or not source.filename.lower().endswith(('.xlsx', '.xlsm')):
                return _error('请上传图片和对应的 XLSX 源表', 400)
            candidate = json.loads(request.form.get('candidate') or 'null')
            crop, evidence = _reader_crop(uploaded.read(), _safe_name(uploaded.filename, 'figure.png'), candidate, 'scatter')
            image_rule = propose_image_rules(crop, provider_id=request.form.get('provider_id'))
            source_rule = propose_source_rules(source.read(), image_rule, provider_id=request.form.get('provider_id'), selected_sheet=request.form.get('sheet') or None)
            image_rule = {**image_rule, 'reader_input_sha256': evidence['enhancement']['output_sha256']}
            return jsonify({'image_rule': image_rule, 'source_rule': source_rule,
                            **evidence})
        except (ValueError, KeyError, TypeError) as exc:
            return _error(str(exc), 422)
        except Exception:
            app.logger.exception('scatter rule proposal failed')
            return _error('散点图规则生成失败，请检查模型及输入文件', 422)

    @app.post("/api/chart-upload/scatter/compare")
    def chart_scatter_compare():
        from .scatter_coverage import as_csv, compare_regions, extract_regions, extract_source, weighted_rates
        import cv2
        import numpy as np
        try:
            uploaded, source = request.files.get('file'), request.files.get('source')
            if not uploaded or not source or not source.filename.lower().endswith(('.xlsx', '.xlsm')):
                return _error('请上传图片和对应的 XLSX 源表', 400)
            candidate = json.loads(request.form.get('candidate') or 'null')
            image_rule = json.loads(request.form.get('image_rule') or '{}')
            source_rule = json.loads(request.form.get('source_rule') or '{}')
            crop, evidence = _reader_crop(uploaded.read(), _safe_name(uploaded.filename, 'figure.png'), candidate, 'scatter', image_rule=image_rule)
            image = cv2.imdecode(np.frombuffer(crop, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None or image_rule.get('scale') != 'linear':
                raise ValueError('图片或线性坐标轴规则无效')
            box = image_rule['plot_box']
            short_side = min(int(box[2]) - int(box[0]), int(box[3]) - int(box[1]))
            if short_side <= 0:
                raise ValueError('绘图区无效')
            axes = (image_rule['x_ticks'], image_rule['y_ticks'])
            sources = extract_source(source.read(), source_rule)
            try:
                from .chart_upload import _ocr_boxes
                text_boxes = _ocr_boxes(image)
            except Exception:
                app.logger.warning('散点图文字检测失败，未排除文字', exc_info=True)
                text_boxes = []
            sizes = [max(1, round(short_side * n / 304)) for n in (6, 4, 2)]
            runs = []
            for size in sizes:
                regions, slopes = extract_regions(image, box, axes, size, text_boxes=text_boxes)
                if not regions:
                    raise ValueError('绘图区未找到可读的红色或蓝色色块，请检查裁剪、规则和图中颜色')
                report = compare_regions(regions, sources, slopes[0] + 0.0000005, 4 * slopes[1] + 0.0000005)
                csv_rows = []
                region_boxes = []
                regions_by_id = {}
                source_region_ids = [[] for _ in range(report['source_count'])]
                for region in report.pop('regions'):
                    regions_by_id[str(region['id'])] = region
                    region_boxes.append({key: region[key] for key in ('id', 'color', 'pixel_box', 'candidate_count')})
                    for source_index in region.pop('source_indices'):
                        source_region_ids[source_index].append(str(region['id']))
                    csv_rows.append({**region, 'pixel_box': json.dumps(region['pixel_box']),
                                     'status': '存在位置候选' if region['candidate_count'] else '无候选，请检查'})
                source_counts = report.pop('source_candidate_counts')
                valid_sources = report.pop('valid_sources')
                invalid_sources = report.pop('invalid_sources')
                source_comparison = [{**row, 'candidate_count': count, 'region_ids': ','.join(region_ids),
                                      'result': '存在位置候选' if count else '无候选，请检查'}
                                     for row, count, region_ids in zip(valid_sources, source_counts, source_region_ids)]
                for row in source_comparison:
                    ids = row['region_ids'].split(',') if row['region_ids'] else []
                    region = regions_by_id.get(ids[0]) if len(ids) == 1 else None
                    if region and region['candidate_count'] == 1:
                        for axis in ('x', 'y'):
                            center = (region[axis + 'min'] + region[axis + 'max']) / 2
                            source_value = float(row[axis])
                            row['chart_' + axis] = center
                            row[axis + '_absolute_error'] = abs(center - source_value)
                            row[axis + '_relative_error'] = (abs(center - source_value) / abs(source_value)
                                                             if source_value != 0 else None)
                        row['result'] = '唯一候选（区域中心估计）'
                    elif ids:
                        row['result'] = '多个候选，待复核'
                source_comparison.extend({**row, 'candidate_count': '', 'result': '不可比较'} for row in invalid_sources)
                report['source_comparison_csv'] = as_csv(source_comparison, ['name','x','y','chart_x','chart_y','x_absolute_error','y_absolute_error','x_relative_error','y_relative_error','status','sheet','x_cell','y_cell','candidate_count','region_ids','result'])
                report['source_rows'] = source_comparison
                report['box_size'] = size
                report['region_boxes'] = region_boxes
                report['region_rows'] = csv_rows
                report['chart_csv'] = as_csv(csv_rows, ['id','color','pixel_box','xmin','xmax','ymin','ymax','component','candidate_count','status'])
                runs.append(report)
            return jsonify({'runs': runs, 'weighted': weighted_rates(runs), 'weights': [0.4, 0.3, 0.3],
                            **evidence,
                            'region_box_coordinates': 'crop_pixel_xyxy_inclusive',
                            'source_csv': as_csv(sources, ['name','x','y','status','sheet','x_cell','y_cell']),
                            'image_rule': image_rule, 'source_rule': source_rule})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return _error('散点图比较失败：' + str(exc), 422)
        except Exception:
            app.logger.exception('scatter comparison failed')
            return _error('散点图比较失败，请检查输入和规则', 422)

    @app.get("/api/chart-upload/bar-image/<source>/<candidate>/<artifact>/<filename>")
    def bar_evidence_image(source, candidate, artifact, filename):
        """Serve the saved PNG at native resolution for the bar comparison panes."""
        if not (re.fullmatch(r"[0-9a-f]{24}", source) and re.fullmatch(r"[0-9a-f]{16}", candidate)
                and re.fullmatch(r"[0-9a-f]{24}", artifact)
                and re.fullmatch(r"(?:crop|enhanced-cwh-[0-9a-f]{24})\.png", filename)):
            return _error("子图不存在", 404)
        root = (config.DATA_DIR / "chart_region_crops").resolve()
        path = (root / source / candidate / artifact / filename).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return _error("子图不存在", 404)
        response = send_file(path, mimetype="image/png", conditional=True, max_age=86400)
        response.cache_control.public = False
        response.cache_control.private = True
        return response

    @app.post("/api/chart-upload/bar-scale-diagnostic")
    def bar_scale_diagnostic():
        """Explain comparable bar readings, including previously saved reports."""
        from .chart_diagnostics import bar_scale_discrepancy

        body = request.get_json(silent=True)
        rows = body.get("comparison") if isinstance(body, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return _error("需要逐柱对照数据")
        return jsonify(finding=bar_scale_discrepancy(rows))

    @app.post("/api/chart-upload/regions/analyze")
    def chart_upload_region_analyze():
        """Read exactly one explicitly selected crop from an uploaded raster/PDF."""
        from .chart_upload import ChartUploadError, analyze_structured
        from .vlm_chart_reader import VLMChartReaderError
        from .workbook_candidates import WorkbookCandidateError
        from .csv_candidates import CsvCandidateError

        uploaded = request.files.get("file")
        source = request.files.get("source")
        if uploaded is None or not uploaded.filename:
            return _error("读取子图时必须重新提交原始 PDF/PNG/JPEG 文件")
        filename = _safe_name(uploaded.filename, "figure")
        if Path(filename).suffix.lower() not in {".pdf", ".png", ".jpg", ".jpeg"}:
            return _error("子图读取仅支持 PDF、PNG、JPEG")
        if source and source.filename and not source.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
            return _error("source 仅支持 XLSX、XLSM 或 CSV")
        try:
            candidate = json.loads(request.form.get("candidate") or "null")
            source_candidate = json.loads(request.form.get("source_candidate") or "null")
        except json.JSONDecodeError:
            return _error("candidate/source_candidate 不是合法 JSON")
        if source_candidate is not None and (not source or not source.filename):
            return _error("确认标准表候选时必须提交标准源文件（XLSX/CSV）")
        try:
            source_bytes = uploaded.read()
            crop_bytes, provenance = _crop_chart_candidate(source_bytes, filename, candidate)
            crop_preview_data_url = provenance.pop("crop_preview_data_url")
            pdf_page = provenance["pdf_page"]
            reader_input_bytes, enhancement, enhanced_preview_data_url = _enhance_crop_artifacts(
                crop_bytes, provenance["crop_artifact"],
                source_pdf=source_bytes if pdf_page is not None else None,
                pdf_page=pdf_page, crop_box=provenance["crop_pixel_box"],
                page_image_size=provenance["original_size"], bar=True)
            provenance["enhancement"] = enhancement
            xlsx_bytes = source.read() if source and source.filename else None
            source_name = _safe_name(source.filename, "source.csv") if xlsx_bytes is not None else None
            chart_id = "p%s-%s" % (provenance.get("pdf_page") or 1,
                                    provenance.get("candidate_id") or "selected")
            result = analyze_structured(reader_input_bytes, xlsx_bytes, request.form.get("provider_id"),
                                       candidate=source_candidate, chart_id=chart_id,
                                       use_cwh=True,
                                       **({'selected_sheet': request.form['sheet']} if request.form.get('sheet') else {}),
                                       **({"expected_panel_label": provenance["candidate_label"]}
                                          if provenance.get("candidate_label") else {}),
                                       **({"figure_context": (source_bytes, provenance["crop_pixel_box"])}
                                          if pdf_page is None and request.form.get("source_match") == "auto" else {}),
                                        **({"auto_source": True} if request.form.get("source_match") == "auto" else {}),
                                       **({"chart_snapshot": request.form["chart_snapshot"]} if request.form.get("chart_snapshot") else {}),
                                        **({"source_name": source_name} if source_name and source_name.lower().endswith(".csv") else {}))
            if isinstance(result.get("chart", {}).get("image_input"), dict):
                result["chart"]["image_input"].update({
                    "reader_input_path": enhancement.get("reader_input_path"),
                    "source_crop_sha256": provenance.get("crop_artifact", {}).get("crop_sha256"),
                    "enhancement_status": enhancement.get("status"),
                })
            if xlsx_bytes is not None:
                import hashlib
                result["standard_file"] = {"name": source_name, "sha256": hashlib.sha256(xlsx_bytes).hexdigest()}
            result["provenance"] = provenance
            result["crop_preview_data_url"] = crop_preview_data_url
            result["enhanced_preview_data_url"] = enhanced_preview_data_url
            result["enhancement"] = enhancement
            result["chart_crop"] = {"format": "PNG",
                                    "width": provenance["crop_size"][0],
                                    "height": provenance["crop_size"][1],
                                    "initial_crop_pixel_box": provenance["initial_crop_pixel_box"],
                                     "crop_pixel_box": provenance["crop_pixel_box"],
                                     "crop_boundary_check": provenance["crop_boundary_check"],
                                    "margin_clamped": provenance["margin_clamped"],
                                    "crop_artifact": provenance["crop_artifact"],
                                    "reader_input": enhancement["reader_input"],
                                    "reader_input_size": enhancement["reader_input_size"],
                                    "reader_input_path": enhancement["reader_input_path"],
                                    "enhancement_status": enhancement["status"],
                                    "enhancement_steps": enhancement["steps"],
                                    "review_required": provenance["review_required"],
                                    "review_flags": provenance["review_flags"],
                                    "note": "读图使用另存的增强裁剪图；增强关闭或失败时使用原始裁剪图。"}
            # Include stable origin metadata on each reading without altering the
            # existing standard CSV, comparison evidence, or their source cells.
            for row in result.get("chart_rows", []):
                row["provenance"] = provenance
            for row in result.get("comparison", []):
                if row.get("chart_value") is not None:
                    row["provenance"] = provenance
            return jsonify(result)
        except VLMChartReaderError as exc:
            status = 503 if exc.code in {"missing_api_key", "provider_unavailable", "model_unavailable", "quota_exceeded"} else 422
            return jsonify({"code": exc.code, "error": str(exc)}), status
        except (ValueError, ChartUploadError, WorkbookCandidateError, CsvCandidateError) as exc:
            return _error(str(exc), 422)
        except Exception as exc:
            app.logger.exception("chart upload selected-crop analyze failed")
            return _error("子图裁剪或读图/读表失败：%s" % type(exc).__name__, 422)

    def whole_chart_input(working_copy, original_sha256):
        from io import BytesIO
        scratch = BytesIO()
        working_copy.convert("RGB").save(scratch, format="PNG")
        return scratch.getvalue(), "image-" + original_sha256[:24]

    @app.post("/api/chart-upload/analyze")
    def chart_upload_analyze():
        """AI proposes XLSX coordinates; Python reads all standard values."""
        from .chart_upload import ChartUploadError, analyze_structured
        from .vlm_chart_reader import VLMChartReaderError
        from .workbook_candidates import WorkbookCandidateError
        from .csv_candidates import CsvCandidateError
        image = request.files.get("image")
        source = request.files.get("source")
        if image is None or not image.filename:
            return _error("请上传图表图片（PNG/JPEG）")
        if not image.filename.lower().endswith((".png", ".jpg", ".jpeg")):
            return _error("image 仅支持 PNG/JPEG")
        if source and source.filename and not source.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
            return _error("source 仅支持 XLSX、XLSM 或 CSV")
        try:
            asset = _prepare_chart_image(image.read(), _safe_name(image.filename, "figure.png"))
            metadata = _asset_metadata(asset)
            with asset.create_working_copy() as working:
                image_bytes, chart_id = whole_chart_input(working, metadata["sha256"])
            source_blob = source.read() if source and source.filename else None
            source_name = _safe_name(source.filename, "source.csv") if source_blob is not None else None
            result = analyze_structured(image_bytes, source_blob,
                                        request.form.get("provider_id") or None,
                                        chart_id=chart_id, **({"source_name": source_name} if source_name and source_name.lower().endswith(".csv") else {}))
            if isinstance(result.get("chart", {}).get("image_input"), dict):
                result["chart"]["image_input"]["source_asset_id"] = metadata["asset_id"]
            result["image_asset"] = metadata
            return jsonify(result)
        except VLMChartReaderError as exc:
            status = 503 if exc.code in {"missing_api_key", "provider_unavailable", "model_unavailable", "quota_exceeded"} else 422
            return jsonify({"code": exc.code, "error": str(exc)}), status
        except (ChartUploadError, WorkbookCandidateError, CsvCandidateError) as exc:
            return _error(str(exc), 422)
        except Exception as exc:
            app.logger.exception("chart upload analyze failed")
            return _error("图像校验/保存或读图/读表失败：%s" % type(exc).__name__, 422)

    @app.post("/api/chart-upload/confirm")
    def chart_upload_confirm():
        """Revalidate a user-selected AI proposal and extract source cells."""
        from .chart_upload import ChartUploadError, analyze_structured
        from .vlm_chart_reader import VLMChartReaderError
        from .workbook_candidates import WorkbookCandidateError
        from .csv_candidates import CsvCandidateError
        image = request.files.get("image")
        source = request.files.get("source")
        raw_candidate = request.form.get("candidate")
        if image is None or not image.filename or source is None or not source.filename:
            return _error("确认候选时必须重新提交图像和标准源文件（XLSX/CSV）")
        if image is not None and image.filename and not image.filename.lower().endswith((".png", ".jpg", ".jpeg")):
            return _error("image 仅支持 PNG/JPEG")
        if source is None or not source.filename:
            return _error("确认候选时必须提交标准源文件（XLSX/CSV）")
        if not source.filename.lower().endswith((".xlsx", ".xlsm", ".csv")):
            return _error("source 仅支持 XLSX、XLSM 或 CSV")
        try:
            candidate = json.loads(raw_candidate or "null")
        except json.JSONDecodeError:
            return _error("candidate 不是合法 JSON")
        try:
            snapshot = request.form.get("chart_snapshot")
            if snapshot:
                import hashlib
                from io import BytesIO
                from PIL import Image
                original = image.read()
                with Image.open(BytesIO(original)) as working:
                    image_bytes, chart_id = whole_chart_input(working, hashlib.sha256(original).hexdigest())
            else:
                image_bytes, chart_id = image.read(), None
            return jsonify(analyze_structured(image_bytes, source.read(), request.form.get("provider_id"), candidate,
                                             chart_id=chart_id, chart_snapshot=snapshot,
                                             source_name=_safe_name(source.filename, "source.csv")))
        except VLMChartReaderError as exc:
            status = 503 if exc.code in {"missing_api_key", "provider_unavailable", "model_unavailable", "quota_exceeded"} else 422
            return jsonify({"code": exc.code, "error": str(exc)}), status
        except (ChartUploadError, WorkbookCandidateError, CsvCandidateError) as exc:
            return _error(str(exc), 422)
        except Exception as exc:
            app.logger.exception("chart upload confirm failed")
            return _error("候选复核失败：%s" % type(exc).__name__, 422)

    @app.post("/api/chart-upload/batch")
    def chart_upload_batch():
        """JSON list of {label, image_dataurl, source_dataurl, expected?} -> batch metrics."""
        import base64
        from .chart_upload import analyze_batch
        payload = request.get_json(silent=True)
        if not isinstance(payload, list):
            return _error("需要 JSON 数组")
        pairs = []
        for item in payload:
            if not isinstance(item, dict):
                return _error("批次项必须是对象")
            def decode(field, kind):
                v = item.get(field) or ""
                if v.startswith("data:"):
                    v = v.split(",", 1)[-1]
                try:
                    return base64.b64decode(v)
                except Exception:
                    raise ValueError("%s 不是合法的 base64" % field)
            try:
                pairs.append((decode("image_dataurl", "image"),
                              decode("source_dataurl", "source"),
                              item.get("label") or "", item.get("expected")))
            except ValueError as exc:
                return _error(str(exc), 400)
        return jsonify(analyze_batch(pairs))

    @app.post("/api/chart-upload/csv")
    def chart_upload_csv():
        """Convert the analyze JSON body to CSV for download (no re-read)."""
        from .chart_upload import to_csv
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "bars" not in payload:
            return _error("需要分析结果 JSON")
        csv = to_csv(payload)
        return Response(csv, mimetype="text/csv; charset=utf-8",
                              headers={"Content-Disposition":
                                       'attachment; filename="chart_bars.csv"'})

    @app.get("/api/health")
    def health():
        return jsonify({
            "status": "ok",
            "version": "0.1.0",
            "data_dir": str(config.DATA_DIR),
            "frontend_dist": str(config.FRONTEND_DIST),
            "frontend_available": (config.FRONTEND_DIST / "index.html").exists(),
            "time": utc_now(),
        })

    @app.get("/api/providers")
    def list_providers():
        return jsonify(providers.list_public())

    @app.post("/api/providers")
    def create_provider():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("需要 JSON 请求体")
        try:
            provider = providers.add_provider(payload)
        except providers.ProviderError as exc:
            return _error(str(exc), 400)
        return jsonify({"provider": provider}), 201

    @app.put("/api/providers/<provider_id>")
    def update_provider(provider_id):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("需要 JSON 请求体")
        try:
            return jsonify({"provider": providers.update_provider(provider_id, payload)})
        except providers.ProviderError as exc:
            return _error(str(exc), 400)

    @app.delete("/api/providers/<provider_id>")
    def remove_provider(provider_id):
        try:
            removed = providers.delete_provider(provider_id)
        except providers.ProviderError as exc:
            return _error(str(exc), 400)
        if not removed:
            return _error("供应商不存在", 404)
        return jsonify({"ok": True, "id": provider_id})

    @app.post("/api/audits")
    def create_audit():
        upload = request.files.get("pdf")
        if upload is None or not upload.filename:
            return _error("缺少 pdf 文件字段")
        head = upload.stream.read(5)
        upload.stream.seek(0)
        if head != b"%PDF-":
            return _error("上传的文件不是 PDF")
        source = request.files.get("source")
        mode = (request.form.get("mode") or "manual").strip().lower()
        if mode not in ("manual", "auto"):
            return _error("mode 只能是 manual 或 auto")
        provider_id = (request.form.get("provider_id") or "").strip() or None
        if provider_id and providers.get_config(provider_id) is None:
            return _error("provider_id 不存在", 400)

        raw_mapping = request.form.get("mapping")
        mapping = []
        if raw_mapping:
            try:
                parsed = json.loads(raw_mapping)
            except json.JSONDecodeError:
                return _error("mapping 不是合法的 JSON")
            if isinstance(parsed, dict):
                parsed = [parsed]
            if not isinstance(parsed, list):
                return _error("mapping 必须是数组")
            try:
                mapping = [profiles._sanitise(item) for item in parsed]
            except profiles.ProfileError as exc:
                return _error("mapping 不合法: %s" % exc)

        audit_id = uuid.uuid4().hex
        workdir = config.audit_dir(audit_id)
        pdf_name = _safe_name(upload.filename, "paper.pdf")
        upload.save(str(workdir / "paper.pdf"))

        source_name = None
        if source is not None and source.filename:
            source_name = _safe_name(source.filename, "source.csv")
            lower = source_name.lower()
            if not lower.endswith((".csv", ".xlsx", ".xlsm", ".tsv", ".txt")):
                return _error("源表只支持 CSV 或 XLSX")
            source.save(str(workdir / "source.bin"))

        db.create_audit(audit_id, pdf_name, source_name, mode, provider_id,
                        {"uploaded_at": utc_now(), "mapping": mapping or None})
        db.add_event(audit_id, "human", "done", "上传材料",
                     "PDF：%s%s" % (pdf_name, "；源表：%s" % source_name if source_name else "；未提供源表"))
        pipeline.enqueue(audit_id)
        return jsonify({"id": audit_id, "status": "queued"}), 202

    @app.post("/api/demo")
    def demo():
        """Queue a bundled demo. Scoped cases use the packaged showcase assets."""
        demo_case = request.args.get("case", "original")
        if demo_case in demo_scope.SCOPED_CASES:
            return _create_scoped_demo(demo_case)

        paper, source = _demo_files()
        if paper is None or not paper.is_file():
            return _error("本机未准备好演示论文，请手动上传 PDF 与源表", 503)
        if demo_case not in {"original", "source-mismatch"}:
            return _error("未知演示类型")
        source_data = source.read_bytes() if source and source.is_file() else None
        source_name = source.name if source_data is not None else None
        if demo_case == "source-mismatch":
            if source_name != "elife-103497-fig2-data1.xlsx" or not source_data:
                return _error("差异演示需要原始图 2 Excel 源表", 503)
            source_data = _demo_mismatch_source(source_data)
            source_name = "elife-103497-fig2-demo-edited.xlsx"
        audit_id = uuid.uuid4().hex
        workdir = config.audit_dir(audit_id)
        (workdir / "paper.pdf").write_bytes(paper.read_bytes())
        if source_data is not None:
            (workdir / "source.bin").write_bytes(source_data)
        db.create_audit(audit_id, paper.name, source_name, "manual", None,
                        {"uploaded_at": utc_now(), "demo": demo_case})
        db.add_event(audit_id, "human", "done", "载入内置演示材料",
                     "PDF：%s%s" % (paper.name,
                                   "；源表：%s" % source_name if source_name else ""))
        if demo_case == "source-mismatch":
            db.add_event(audit_id, "program", "done", "已生成差异演示用副本",
                         "仅缩放源表 Figure 2a 的 P4:P109，原 PDF 和出版方 Excel 均未修改。")
        pipeline.enqueue(audit_id)
        return jsonify({"id": audit_id, "status": "queued"}), 202

    @app.get("/api/demo/<case>/<kind>")
    def get_demo_file(case, kind):
        """Download one packaged demo asset (xlsx, plus the incomplete PDF)."""
        allowed = {"complete": {"xlsx"}, "incomplete": {"xlsx", "pdf"}}
        if case not in allowed or kind not in allowed[case]:
            return _error("演示文件不存在", 404)
        path = demo_scope.download_path(case, kind)
        if path is None or not path.is_file():
            return _error("本机未准备好演示文件", 503)
        mimetype = ("application/pdf" if kind == "pdf"
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return send_file(str(path), mimetype=mimetype, as_attachment=True,
                         download_name=path.name)

    @app.get("/api/audits/<audit_id>")
    def get_audit(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        return jsonify(_audit_payload(audit))

    @app.get("/api/audits/<audit_id>/bundle")
    def export_bundle(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        try:
            response = jsonify(report_bundle.export(audit))
        except (ValueError, FileNotFoundError) as exc:
            return _error("报告或附件无法导出" if isinstance(exc, FileNotFoundError) else str(exc), 409)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/audits/import")
    def import_bundle():
        request.max_content_length = report_bundle.MAX_BUNDLE_BYTES
        upload = request.files.get("bundle")
        if upload is None:
            return _error("请选择要导入的 JSON 文件")
        try:
            raw = upload.stream.read(report_bundle.MAX_BUNDLE_BYTES + 1)
            if len(raw) > report_bundle.MAX_BUNDLE_BYTES:
                return _error("报告文件过大", 413)
            result = report_bundle.restore(json.loads(raw), _safe_name)
        except (ValueError, TypeError, RuntimeError, RecursionError):
            return _error("报告格式无效，或附件及证据未通过校验")
        return jsonify(result), 201

    @app.get("/api/audits/<audit_id>/pdf")
    def get_pdf(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        path = config.audit_dir(audit_id) / "paper.pdf"
        if not path.exists():
            return _error("原始 PDF 不存在", 404)
        return send_file(str(path), mimetype="application/pdf",
                         as_attachment=False,
                         download_name=audit.get("pdf_name") or "paper.pdf")

    @app.get("/api/audits/<audit_id>/source")
    def get_source(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        path = config.audit_dir(audit_id) / "source.bin"
        name = audit.get("source_name")
        if not name or not path.exists():
            return jsonify({"sheets": []})
        try:
            tables = sources_load(path, name)
        except Exception as exc:
            return _error("源表无法读取: %s" % exc, 500)
        return jsonify(to_jsonable({"sheets": tables}))

    @app.post("/api/audits/<audit_id>/resolve")
    def resolve(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("需要 JSON 请求体")
        finding_id = str(payload.get("finding_id") or "").strip()
        action = str(payload.get("action") or "").strip().lower()
        choice = payload.get("choice")
        if not finding_id:
            return _error("缺少 finding_id")
        if action not in RESOLVE_ACTIONS:
            return _error("action 只能是 ai 或 human")
        finding = db.get_finding(audit_id, finding_id)
        if finding is None:
            return _error("核验项不存在", 404)
        options = finding.get("options") or []
        if choice is not None:
            choice = str(choice).strip()
            if options and choice not in {o.get("id") for o in options}:
                return _error("choice 不在候选范围内")

        if action == "ai":
            result = _resolve_with_ai(audit, finding, None)
            # Model suggestions alone do not confirm an unresolved mapping.
            updated = db.get_finding(audit_id, finding_id) or finding
            return jsonify({
                "finding": _public_finding(updated, db.get_resolutions(audit_id)),
                "status": audit["status"],
                "ai": {"ok": bool(result.get("ok")), "error": result.get("error")},
            })
        suggestion = finding.get("ai_suggestion")
        if suggestion and choice and choice == suggestion.get("choice"):
            db.update_finding(audit_id, finding_id, {
                "chosen": choice,
                "ai_suggestion": {**suggestion, "adopted": True},
            })
        db.add_event(audit_id, "human", "done", "人工确认",
                     _choice_label(options, choice) or "已确认", finding_id)

        db.set_resolution(audit_id, finding_id, action, choice,
                          _choice_label(options, choice))
        status = _recompute_status(audit_id)
        updated = db.get_finding(audit_id, finding_id) or finding
        return jsonify({
            "finding": _public_finding(updated, db.get_resolutions(audit_id)),
            "status": status,
        })

    _register_spa(app)


def sources_load(path, name):
    from . import sources
    return [{"name": t.name, "rows": t.rows}
            for t in sources.load_source(path.read_bytes(), name)]


def _choice_label(options, choice):
    if not choice:
        return None
    for option in options:
        if option.get("id") == choice:
            return option.get("label")
    return choice


def _recompute_status(audit_id):
    audit = db.get_audit(audit_id)
    if audit is None:
        return "failed"
    if audit["status"] in ("failed", "queued", "running"):
        return audit["status"]
    findings = db.get_findings(audit_id)
    resolutions = db.get_resolutions(audit_id)
    pending = [f for f in findings
               if f.get("status") == "review" and f.get("id") not in resolutions]
    status = "awaiting_review" if pending else "completed"
    if status != audit["status"]:
        db.update_audit(audit_id, status=status)
    return status


def _resolve_with_ai(audit, finding, choice):
    provider = providers.get_config(audit.get("provider_id") or None)
    if provider is None:
        db.add_event(audit["id"], "ai", "failed", "AI 复核未执行",
                     "没有可用的供应商配置", finding["id"])
        return {"ok": False, "error": "没有可用的供应商配置"}
    api_key = providers.get_api_key(provider["id"])
    if not api_key:
        db.add_event(audit["id"], "ai", "failed", "AI 复核未执行",
                     "供应商 %s 未配置 API Key" % provider.get("name"), finding["id"])
        return {"ok": False,
                "error": "供应商 %s 未配置可用的 API Key" % provider.get("name")}
    document = None
    figure = None
    try:
        from . import pdfdoc
        document = pdfdoc.load_document(config.audit_dir(audit["id"]) / "paper.pdf")
        ref_text = " ".join(r.get("label", "") for r in finding.get("pdf") or [])
        for fig in document.figures:
            if ("图 %s" % fig.number) in ref_text:
                figure = fig
                break
    except Exception:
        document = None

    result = pipeline.suggest_with_ai(audit["id"], finding, provider, api_key,
                                      document, figure)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error")}
    parsed = result.get("parsed") or {}
    raw_choice = str(parsed.get("choice") or "").strip()
    ai_choice = pipeline.safe_ai_choice(finding, raw_choice)
    if raw_choice and ai_choice is None:
        db.add_event(audit["id"], "ai", "review", "AI 建议包含推测值，已拒绝",
                     "缺失数据只能核对候选，不能用推测值补齐", finding["id"])
        return {"ok": False,
                "error": "AI 建议了缺失数据的新数值，已拒绝；请人工确认或补齐源表"}
    suggestion = {
        "provider_id": provider["id"],
        "model": provider.get("model"),
        "choice": ai_choice or None,
        "reason": parsed.get("reason") or "",
        "evidence": parsed.get("evidence") or "",
        "adopted": False,
    }
    options = finding.setdefault("options", [])
    if ai_choice and ai_choice not in {o.get("id") for o in options}:
        options.append({"id": ai_choice, "label": ai_choice})
    suggestion["adopted"] = bool(choice and choice == ai_choice)
    patch = {"options": options, "ai_suggestion": suggestion}
    if choice:
        patch["chosen"] = choice
    db.update_finding(audit["id"], finding["id"], patch)
    return {"ok": True,
            "detail": "%s（依据：%s）" % (suggestion["choice"] or "无候选",
                                      suggestion["reason"] or "未提供")}


# --------------------------------------------------------------------------- #
# static frontend
# --------------------------------------------------------------------------- #

def _register_spa(app):
    dist = config.FRONTEND_DIST

    @app.get("/")
    def index():
        return _serve_index(dist)

    @app.get("/<path:asset>")
    def assets(asset):
        if asset.startswith("api/"):
            return _error("接口不存在", 404)
        candidate = (dist / asset).resolve()
        try:
            candidate.relative_to(dist.resolve())
        except (ValueError, OSError):
            return _error("路径不合法", 404)
        if candidate.is_file():
            mime, _enc = mimetypes.guess_type(str(candidate))
            if candidate.suffix in {".js", ".mjs"}:
                # Windows often associates .mjs with text/plain. Module workers require JS MIME.
                mime = "text/javascript"
            elif candidate.suffix == ".wasm":
                mime = "application/wasm"
            return send_file(str(candidate), mimetype=mime or "application/octet-stream")
        return _serve_index(dist)


def _serve_index(dist):
    index_path = dist / "index.html"
    if index_path.is_file():
        return send_file(str(index_path), mimetype="text/html")
    return (
        "<!doctype html><meta charset='utf-8'><title>ChartAudit API</title>"
        "<body style='font-family:system-ui;padding:2rem;line-height:1.6'>"
        "<h1>ChartAudit 后端已启动</h1>"
        "<p>前端构建产物不在 %s，接口仍在 <code>/api/...</code> 正常提供。</p>"
        "<p>健康检查：<a href='/api/health'>/api/health</a></p></body>"
    ) % dist, 200, {"Content-Type": "text/html; charset=utf-8"}


# --------------------------------------------------------------------------- #
# error handlers
# --------------------------------------------------------------------------- #

def _register_errors(app):
    @app.errorhandler(404)
    def not_found(err):
        if request.path.startswith("/api/"):
            return _error("接口不存在", 404)
        return _serve_index(config.FRONTEND_DIST)

    @app.errorhandler(405)
    def method_not_allowed(err):
        return _error("方法不允许", 405)

    @app.errorhandler(413)
    def too_large(err):
        return _error("上传文件超过大小限制", 413)

    @app.errorhandler(Exception)
    def unhandled(err):
        code = getattr(err, "code", 500)
        if isinstance(code, int) and 400 <= code < 500:
            return _error(getattr(err, "description", str(err)), code)
        app.logger.exception("unhandled error")
        return _error("服务器内部错误", 500)


if __name__ == "__main__":
    main()
