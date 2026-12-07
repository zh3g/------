"""Targeted regression tests for column-aware whole-figure location.

Covers the three independent root causes of the 新论文.pdf 双栏串图 bug
(caption text glued across columns, a body-prose cross-reference read as a
caption, table vector lines merged into the artwork), plus wide/mixed pages,
direct embedded-image export, manifest metadata and the optional AI hook.

Synthetic PDFs are built with real embedded bitmap objects (``insert_image``)
so the same image-cluster code path as the real paper is exercised.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pymupdf
import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

ef = pytest.importorskip("extract_figures", reason="Standalone extractor was removed")
from backend import figure_ai_fallback as fallback  # noqa: E402
from backend import pdfdoc  # noqa: E402

SAMPLE = BASE / "论文" / "新论文.pdf"
ELIFE = BASE / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"
FRONT_MATTER = BASE / "论文" / "333.pdf"


# --------------------------------------------------------------------------- #
# synthetic PDF builders
# --------------------------------------------------------------------------- #

def _png_bytes(width=60, height=40, rgb=(70, 110, 200)):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height))
    pix.set_rect(pix.irect, rgb)
    return pix.tobytes("png")


def _body_column(page, x, start_y, count, step=12):
    """A column of ordinary body text so ``_detect_columns`` sees two columns."""
    for index in range(count):
        page.insert_text((x, start_y + index * step),
                         "Body text line number %d in this column of the paper."
                         % index, fontsize=8)


def _image_cluster(page, boxes, stream=None):
    stream = stream or _png_bytes()
    for box in boxes:
        page.insert_image(pymupdf.Rect(*box), stream=stream, keep_proportion=False)


def _two_column_pdf(path, *, left_blocks, right_blocks,
                    left_caption="Fig. 11. Tracking results in the dark sequence.",
                    right_caption="Fig. 12. Matching results between two frames.",
                    table_rules=False, header=False):
    """One page, 612x792, two text columns with figures and captions below."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        # enough body text in both columns for a real gutter
        _body_column(page, 49, 520, 16)
        _body_column(page, 312, 520, 16)
        if header:
            page.insert_text((49, 30), "Journal of Tests | Volume 23", fontsize=7)
        if table_rules:
            for y in (90, 120, 150, 180):
                page.draw_line(pymupdf.Point(49, y), pymupdf.Point(563, y),
                               color=(0, 0, 0), width=0.4)
        _image_cluster(page, left_blocks)
        _image_cluster(page, right_blocks)
        page.insert_text((49, 470), left_caption, fontsize=9)
        page.insert_text((312, 470), right_caption, fontsize=9)
        doc.save(path)
    return Path(path)


def _figure_boxes(x0, y0, columns=2, rows=2, w=60, h=40, gap=1):
    boxes = []
    for row in range(rows):
        for col in range(columns):
            x = x0 + col * (w + gap)
            y = y0 + row * (h + gap)
            boxes.append((x, y, x + w, y + h))
    return boxes


def _manifest_for(pdf, tmp_path, name="out"):
    out = tmp_path / name
    assert ef.main([str(pdf), "--output", str(out)]) == 0
    return json.loads((out / "manifest.json").read_text(encoding="utf-8")), out


# --------------------------------------------------------------------------- #
# real paper regression (the acceptance target)
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not SAMPLE.is_file(), reason="real sample PDF not present")
def test_real_paper_page10_figures_are_not_cross_column():
    document = pdfdoc.load_document(SAMPLE)
    by_number = {f.number: f for f in document.figures}
    fig11, fig12 = by_number["11"], by_number["12"]

    assert fig11.page == fig12.page == 10
    assert fig11.rect != fig12.rect, "the two captions must not share one box"
    # acceptance target from the audit brief
    assert [round(v, 1) for v in fig11.rect] == [56.3, 365.3, 291.8, 459.5]
    assert [round(v, 1) for v in fig12.rect] == [315.3, 365.6, 559.7, 459.5]
    assert fig11.column == "left" and fig12.column == "right"
    assert fig11.rect[2] < fig12.rect[0], "left figure must end before right begins"

    # Fig 11 = six adjacent embedded blocks merged into one figure region
    assert fig11.export_method == "render"
    assert len(fig11.candidates[0]["image_blocks"]) == 6
    # Fig 12 = one embedded image, exported straight from xref 654
    assert fig12.export_method == "embedded_image"
    assert fig12.embedded_image["xref"] == 654
    assert (fig12.embedded_image["width"], fig12.embedded_image["height"]) == (1212, 440)


@pytest.mark.skipif(not SAMPLE.is_file(), reason="real sample PDF not present")
def test_real_paper_double_column_pages_are_split():
    document = pdfdoc.load_document(SAMPLE)
    by_page = {}
    for figure in document.figures:
        by_page.setdefault(figure.page, []).append(figure)
    for page_no, numbers in ((4, {"3", "4"}), (5, {"5", "6"})):
        figures = by_page[page_no]
        assert {f.number for f in figures} == numbers
        columns = {f.column for f in figures}
        assert columns == {"left", "right"}, "each caption owns its own column"
        assert figures[0].rect != figures[1].rect


@pytest.mark.skipif(not SAMPLE.is_file(), reason="real sample PDF not present")
def test_real_paper_wide_and_mixed_pages():
    document = pdfdoc.load_document(SAMPLE)
    fig2 = next(f for f in document.figures if f.number == "2")
    assert fig2.page == 3 and fig2.column == "wide"
    assert fig2.layout_type == "wide"
    assert fig2.rect[0] < 100 and fig2.rect[2] > 500  # spans both columns

    fig10 = next(f for f in document.figures if f.page == 9)
    assert fig10.column == "wide" and fig10.rect[2] - fig10.rect[0] > 400

    # page 10 is a mixed layout: a full-width vector table above two column
    # figures.  Neither figure box may reach up into the table band.
    for figure in (f for f in document.figures if f.page == 10):
        assert figure.rect[1] > 350, "table rules (y 90-350) must not be in the figure box"


@pytest.mark.skipif(not SAMPLE.is_file(), reason="real sample PDF not present")
def test_real_paper_caption_text_stays_in_its_own_column():
    """Root cause 1: two captions at the same height must not be glued together."""
    document = pdfdoc.load_document(SAMPLE)
    fig11 = next(f for f in document.figures if f.number == "11")
    fig12 = next(f for f in document.figures if f.number == "12")
    assert "roomdark 01" in fig11.caption, "Fig 11 keeps its left-column continuation"
    assert "roomdark 02" not in fig11.caption, "Fig 11 must not absorb Fig 12's text"
    assert "roomdark 02" in fig12.caption, "Fig 12 keeps its right-column continuation"
    assert "roomdark 01" not in fig12.caption, "Fig 12 must not absorb Fig 11's text"
    assert fig11.caption != fig12.caption


@pytest.mark.skipif(not SAMPLE.is_file(), reason="real sample PDF not present")
def test_real_paper_prose_cross_reference_is_not_a_caption():
    """Root cause 2: 'Fig. 10. This poses ...' is body prose, not a caption."""
    document = pdfdoc.load_document(SAMPLE)
    fig10 = next(f for f in document.figures if f.number == "10")
    assert "This poses a significant challenge" not in fig10.caption
    assert "comparison of mapping" in fig10.caption.lower() or fig10.column == "wide"


@pytest.mark.skipif(not SAMPLE.is_file(), reason="real sample PDF not present")
def test_real_paper_cli_manifest_and_direct_png(tmp_path):
    manifest, out = _manifest_for(SAMPLE, tmp_path, "real")
    # The manifest keeps the CLI's current version constants; reading them
    # (instead of hardcoding a number) keeps this location regression valid
    # across version bumps.
    assert manifest["version"] == ef.TOOL_VERSION
    assert manifest["schema_extension"] == ef.SCHEMA_EXTENSION
    fig11 = next(e for e in manifest["figures"]
                 if e["figure_number"] == "11" and e["page"] == 10)
    fig12 = next(e for e in manifest["figures"]
                 if e["figure_number"] == "12" and e["page"] == 10)
    assert fig11["rect"] != fig12["rect"]
    assert fig11["export_method"] == "render"
    assert fig12["export_method"] == "embedded_image"
    assert fig12["embedded_image"]["xref"] == 654
    assert fig12["png_size_px"] == [1212, 440], "native pixels, not page rendering"
    # the locator box still refers to PDF page space even for a direct export
    assert fig12["rect"][0] > 300 and fig12["bbox_px"]["x_min"] > 600
    assert (out / fig12["png"]).is_file()
    for key in ("layout_type", "column", "confidence", "candidates",
                "confirmation", "review_reason", "review_source", "image_blocks",
                "caption_form_review"):
        assert key in fig12, key
    # old fields are all retained
    for key in ("figure_id", "figure_number", "caption", "caption_title", "page",
                "layout", "status", "png", "rect", "page_size", "bbox_px",
                "bbox_yolo", "panel_children", "panel_status", "panel_reason"):
        assert key in fig12, key


# --------------------------------------------------------------------------- #
# synthetic layouts: single / double / wide / mixed
# --------------------------------------------------------------------------- #

def test_synthetic_double_column_left_right_each_one_figure(tmp_path):
    pdf = _two_column_pdf(
        tmp_path / "two.pdf",
        left_blocks=_figure_boxes(60, 370, 2, 2, 60, 40),
        right_blocks=[(319, 370, 555, 450)])
    manifest, _ = _manifest_for(pdf, tmp_path)
    figures = [e for e in manifest["figures"] if not e.get("parent_id")]
    assert len(figures) == 2
    left = next(e for e in figures if e["figure_number"] == "11")
    right = next(e for e in figures if e["figure_number"] == "12")
    assert left["column"] == "left" and right["column"] == "right"
    assert left["rect"] != right["rect"]
    assert left["rect"][2] < right["rect"][0]
    assert len(left["image_blocks"]) == 4, "adjacent blocks of one figure are merged"
    assert len(right["image_blocks"]) == 1
    assert right["export_method"] == "embedded_image"


def test_synthetic_wide_figure_spans_both_columns(tmp_path):
    """A single adjacent bitmap plate crossing the gutter is one wide figure."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        _body_column(page, 49, 520, 16)
        _body_column(page, 312, 520, 16)
        _image_cluster(page, _figure_boxes(70, 80, columns=7, rows=2, w=65, h=40))
        page.insert_text((49, 300), "Fig. 2. Full width architecture of the system.",
                         fontsize=9)
        doc.save(tmp_path / "wide.pdf")
    manifest, _ = _manifest_for(tmp_path / "wide.pdf", tmp_path)
    entry, = [e for e in manifest["figures"] if not e.get("parent_id")]
    # A wide plate may have a narrow/left-aligned caption; the *candidate* is
    # what must span both columns.
    assert entry["layout_type"] == "wide"
    assert any(c["column"] == "wide" for c in entry["candidates"])
    assert entry["rect"][0] < 100 and entry["rect"][2] > 500
    assert len(entry["image_blocks"]) == 14


def test_synthetic_mixed_page_table_rules_excluded(tmp_path):
    """Root cause 3: full-width table rules above the figures are not artwork."""
    pdf = _two_column_pdf(
        tmp_path / "mixed.pdf",
        left_blocks=_figure_boxes(60, 370, 2, 2, 60, 40),
        right_blocks=[(319, 370, 555, 450)],
        table_rules=True, header=True)
    document = pdfdoc.load_document(pdf)
    for figure in document.figures:
        assert figure.rect[1] > 350, "table/header band leaked into the figure box"
        for candidate in figure.candidates:
            assert candidate["box"][1] > 350, "candidate box must exclude table rules"
    for figure in document.figures:
        assert figure.rect[1] < 470  # still below the artwork, above the caption


def test_single_column_pdf_keeps_legacy_behaviour(tmp_path):
    """A single-column page must not be re-routed through the column logic."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(90, 90, 500, 340), color=(0, 0, 0),
                       fill=(0.85, 0.9, 1.0))
        page.insert_text((90, 372),
                         "Figure 1. Accuracy of the proposed detector on the test set.",
                         fontsize=11)
        page.insert_text((90, 400), "Body text that follows the caption.", fontsize=10)
        doc.save(tmp_path / "single.pdf")
    document = pdfdoc.load_document(tmp_path / "single.pdf")
    assert len(document.figures) == 1
    assert document.figures[0].layout_type == "single-column"
    assert document.figures[0].column == "full"
    assert document.figures[0].confidence == 0.90


# --------------------------------------------------------------------------- #
# caption-form review flags
# --------------------------------------------------------------------------- #

def test_caption_form_review_flags_fullwidth_dash_and_bilingual():
    assert "全角数字" in pdfdoc._caption_form_review("图３ 不同算法准确率对比")
    assert "连字符子编号" in pdfdoc._caption_form_review("图 1-1 系统整体框架")
    assert "中英重复图注" in pdfdoc._caption_form_review(
        "图 3 算法流程 Fig. 3 The pipeline of the algorithm")
    assert pdfdoc._caption_form_review("Figure 3. Accuracy of the detector.") == ""


def test_fullwidth_digit_caption_is_still_located_but_flagged(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(90, 90, 500, 340), color=(0, 0, 0),
                       fill=(0.85, 0.9, 1.0))
        page.insert_text((90, 372), "图３ 不同算法在噪声条件下的准确率对比",
                         fontsize=11, fontname="china-s")
        page.insert_text((90, 400), "正文内容继续在这里。", fontsize=10,
                         fontname="china-s")
        doc.save(tmp_path / "cn.pdf")
    document = pdfdoc.load_document(tmp_path / "cn.pdf")
    assert len(document.figures) == 1
    figure = document.figures[0]
    assert figure.number == "3"
    assert figure.confirmation == "manual_review_required"
    assert "全角数字" in figure.review_reason
    assert figure.confidence <= 0.40
    manifest, _ = _manifest_for(tmp_path / "cn.pdf", tmp_path, "cn_out")
    entry = manifest["figures"][0]
    assert entry["caption_form_review"]
    assert entry["confirmation"] == "manual_review_required"
    assert entry["status"] == "review_required"


# --------------------------------------------------------------------------- #
# direct embedded-image export safety
# --------------------------------------------------------------------------- #

def test_embedded_image_with_text_overlay_is_rendered_not_direct(tmp_path):
    """An axis label drawn on top of the bitmap forbids a raw pixel export."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        _body_column(page, 49, 520, 16)
        _body_column(page, 312, 520, 16)
        _image_cluster(page, [(319, 370, 555, 450)])
        page.insert_text((400, 410), "axis label", fontsize=8)
        page.insert_text((312, 470), "Fig. 12. Matching results between two frames.",
                         fontsize=9)
        doc.save(tmp_path / "overlay.pdf")
    document = pdfdoc.load_document(tmp_path / "overlay.pdf")
    figure = next(f for f in document.figures if f.number == "12")
    assert figure.export_method == "render"
    assert figure.embedded_image is None


def test_low_confidence_entry_is_never_direct_exported(tmp_path):
    """Even a single clean bitmap stays a region render while awaiting review."""
    pdf = _two_column_pdf(
        tmp_path / "low.pdf",
        left_blocks=_figure_boxes(60, 370, 2, 2, 60, 40),
        right_blocks=[(319, 370, 555, 450)],
        right_caption="Fig. 3-1 Right column results. Fig. 3-1 Matching results.")
    manifest, out = _manifest_for(pdf, tmp_path, "low_out")
    right = next(e for e in manifest["figures"] if e["figure_number"] == "3")
    assert right["status"] == "review_required"
    assert right["confirmation"] == "manual_review_required"
    assert right["export_method"] == "render"
    assert right["embedded_image"] is None
    assert "连字符子编号" in right["caption_form_review"]
    assert (out / right["png"]).is_file(), "reviewable cropped PNG is still produced"


# --------------------------------------------------------------------------- #
# AI fallback hook
# --------------------------------------------------------------------------- #

def test_ai_fallback_is_off_by_default_and_makes_no_network_call(monkeypatch):
    monkeypatch.delenv(fallback.ENABLED_ENV, raising=False)
    monkeypatch.delenv(fallback.PROVIDER_ENV, raising=False)
    assert not fallback.is_enabled()
    result = fallback.review("/tmp/cropped.png", [{"box": [0, 0, 10, 10]}], {})
    assert result["status"] == "unavailable"
    assert result["confirmation"] == "manual_review_required"
    assert result["selected_candidate"] is None
    assert "默认关闭" in result["reason"]


def test_ai_fallback_accepts_cropped_image_and_candidates(monkeypatch):
    seen = {}

    def provider(cropped_image, candidates, context):
        seen["image"] = cropped_image
        seen["candidates"] = candidates
        seen["context"] = context
        return {"status": "ok", "selected_candidate": 1,
                "confirmation": "ai_suggested_verified", "reason": "pick right column"}

    fallback.unregister_all()
    fallback.register_provider("test", provider)
    monkeypatch.setenv(fallback.ENABLED_ENV, "1")
    monkeypatch.delenv(fallback.PROVIDER_ENV, raising=False)
    assert fallback.is_enabled()
    result = fallback.review("crop.png", [{"box": [0, 0, 1, 1]}, {"box": [2, 2, 3, 3]}],
                             {"page": 10})
    assert seen["image"] == "crop.png"
    assert len(seen["candidates"]) == 2
    assert result["selected_candidate"] == 1
    assert result["status"] == "ok"
    fallback.unregister_all()


def test_ai_fallback_broken_provider_still_marks_review(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no model")

    fallback.unregister_all()
    fallback.register_provider("broken", broken)
    monkeypatch.setenv(fallback.ENABLED_ENV, "1")
    result = fallback.review(None, [], {})
    assert result["status"] == "error"
    assert result["confirmation"] == "manual_review_required"
    fallback.unregister_all()


# --------------------------------------------------------------------------- #
# audit-pipeline compatibility
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not ELIFE.is_file(), reason="eLife sample PDF not present")
def test_single_column_audit_figures_are_unchanged():
    """pipeline/app/checks/chartread/architecture_rules share pdfdoc.load_document."""
    document = pdfdoc.load_document(ELIFE)
    assert len(document.figures) == 5
    assert [f.number for f in document.figures] == ["1", "2", "3", "4", "5"]
    assert [round(f.rect[0], 1) for f in document.figures] == [32.6] * 5
    assert all(f.layout_type == "single-column" for f in document.figures)
    assert all(f.confirmation == "program_confirmed" for f in document.figures)


def test_old_manifest_is_still_readable_by_enrich_existing(tmp_path):
    """New fields are additive; a v2/v3 manifest without them can be enriched."""
    pdf = _two_column_pdf(
        tmp_path / "old.pdf",
        left_blocks=_figure_boxes(60, 370, 2, 2, 60, 40),
        right_blocks=[(319, 370, 555, 450)])
    out = tmp_path / "old_out"
    assert ef.main([str(pdf), "--output", str(out)]) == 0
    manifest_path = out / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    parents = [e for e in data["figures"] if not e.get("parent_id")]
    for entry in parents:
        for key in ("layout_type", "column", "confidence", "candidates",
                    "confirmation", "export_method", "embedded_image",
                    "caption_form_review", "review_source", "image_blocks"):
            entry.pop(key, None)
    data["figures"] = parents
    data["version"] = 2
    manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    assert ef.main([str(pdf), "--output", str(out), "--enrich-existing"]) == 0


# --------------------------------------------------------------------------- #
# mixed front page: full-width title / abstract above a real two-column body
# --------------------------------------------------------------------------- #

def _front_matter_pdf(path):
    """First page of a journal: page-wide title/abstract, two body columns.

    The figure sits in the RIGHT column; the LEFT column is ordinary prose.
    A naive whole-page column histogram sees the abstract band as a single
    column and would hand the right-column caption the left column's text.
    """
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        # page-wide front matter (title + abstract spanning both columns)
        page.insert_text((60, 60),
                         "A Full Width Title That Spans Both Columns Of The Page",
                         fontsize=14)
        for row in range(6):
            page.insert_text((42, 90 + row * 20),
                             "Abstract text spanning the entire page width, line %d, "
                             "which bridges the inter-column gutter completely." % row,
                             fontsize=9)
        page.insert_text((60, 220),
                         "Keywords: robot; vision; layout; column detection",
                         fontsize=9)
        # real two-column body below the front matter
        _body_column(page, 42, 285, 20)
        _body_column(page, 307, 285, 20)
        # one right-column bitmap figure + its caption
        _image_cluster(page, [(316, 400, 544, 660)])
        page.insert_text((316, 678), "Fig. 1. Internal design principle of the robot.",
                         fontsize=9)
        doc.save(path)
    return Path(path)


def test_front_matter_two_column_layout_is_detected(tmp_path):
    """Page-wide title/abstract must not hide the real two-column body."""
    pdf = _front_matter_pdf(tmp_path / "front.pdf")
    document = pdfdoc.load_document(pdf)
    layout = pdfdoc._detect_columns(document.page(1))
    assert layout.two_column is True, "front matter must not mask the body gutter"
    assert 280 < layout.gutter < 315


def test_front_matter_figure_crop_stays_in_its_own_column(tmp_path):
    """The right-column figure must not absorb left-column prose or the header."""
    pdf = _front_matter_pdf(tmp_path / "front.pdf")
    manifest, out = _manifest_for(pdf, tmp_path, "front_out")
    figure, = [e for e in manifest["figures"] if not e.get("parent_id")]
    assert figure["column"] == "right"
    assert figure["layout_type"] == "two-column"
    assert figure["rect"][0] > 300, "crop must not reach into the left column"
    assert figure["rect"][1] > 280, "crop must not reach up into the abstract band"
    assert (out / figure["png"]).is_file()


@pytest.mark.skipif(not FRONT_MATTER.is_file(), reason="333.pdf not present")
def test_real_front_matter_figure_is_column_confined():
    """333.pdf p1: 图1 lives in the right column under a page-wide abstract."""
    document = pdfdoc.load_document(FRONT_MATTER)
    fig1 = next(f for f in document.figures if f.page == 1)
    assert fig1.column == "right"
    assert fig1.layout_type == "two-column"
    # the real artwork is [316.75, 269.57, 543.52, 524.09]; the old bug
    # produced [38.34, 218.63, 547.52, 528.51] (left prose + header)
    assert fig1.rect[0] > 300, "no left-column body text in the crop"
    assert fig1.rect[1] > 250, "no page header / abstract in the crop"
    assert fig1.rect[2] > 530 and fig1.rect[3] > 510, "artwork fully included"
    assert fig1.candidates[0]["source"] == "image-cluster"


@pytest.mark.skipif(not FRONT_MATTER.is_file(), reason="333.pdf not present")
def test_real_front_matter_other_figures_are_unchanged():
    """Wide / mixed / right-column figures on later pages keep their boxes."""
    document = pdfdoc.load_document(FRONT_MATTER)
    by_number = {f.number: f for f in document.figures}
    assert [round(v, 1) for v in by_number["2"].rect] == [151.6, 68.3, 443.6, 357.3]
    assert [round(v, 1) for v in by_number["3"].rect] == [144.6, 649.6, 450.6, 750.8]
    assert [round(v, 1) for v in by_number["4"].rect] == [326.9, 68.3, 533.4, 272.4]
    assert by_number["2"].column == "wide" and by_number["4"].column == "right"
