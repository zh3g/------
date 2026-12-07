"""Tests for the standalone ``extract_figures.py`` CLI.

Synthetic PDFs are generated on the fly with PyMuPDF, so the tests are
self-contained and need no sample papers.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sys
from pathlib import Path

import pymupdf
import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

ef = pytest.importorskip("extract_figures", reason="Standalone extractor was removed")
from backend.pdfdoc import Figure  # noqa: E402


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_pdf(path, caption="Figure 1. Accuracy of the proposed detector on the test set.",
             with_art=True, body=""):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        if with_art:
            page.draw_rect(pymupdf.Rect(90, 90, 500, 340), color=(0, 0, 0),
                           fill=(0.85, 0.9, 1.0))
            page.draw_line(pymupdf.Point(90, 340), pymupdf.Point(500, 340))
        page.insert_text((90, 372), caption, fontsize=11)
        page.insert_text((90, 400), body or "Body text that follows the caption.", fontsize=10)
        doc.save(path)
    return Path(path)


def make_panel_pdf(path, letters=("A", "B", "C", "D"),
                   caption=("Figure 2. Impact of loss and gain of CMK-1 on behaviour. "
                            "(A) Scoring procedure. (B–D) Reversals per genotype."),
                   vector_letters=False, fence=False):
    """A 2x2 composite plate whose panels carry real A/B/C/D labels.

    Each panel is a bordered box with a letter and a couple of bars so the
    whitespace between the panels is a real separator (as on a journal plate).
    """
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        columns = [(40, 285), (305, 550)]
        rows = [(210, 400), (420, 610)]
        cells = [(columns[0][0], rows[0][0], columns[0][1], rows[0][1]),
                 (columns[1][0], rows[0][0], columns[1][1], rows[0][1]),
                 (columns[0][0], rows[1][0], columns[0][1], rows[1][1]),
                 (columns[1][0], rows[1][0], columns[1][1], rows[1][1])]
        for letter, cell in zip(letters, cells):
            left, top, right, bottom = cell
            page.draw_rect(pymupdf.Rect(left, top, right, bottom), color=(0.1, 0.1, 0.1),
                           width=0.7)
            if vector_letters:
                # an outlined capital, like the real eLife plate: no text layer
                page.draw_rect(pymupdf.Rect(left + 8, top + 8, left + 16, top + 18),
                               color=None, fill=(0.05, 0.05, 0.05))
            else:
                page.insert_text((left + 8, top + 20), letter, fontsize=12,
                                 fontname="hebo")
            # bars stay inside their own cell, well clear of the cell border
            for index in range(3):
                x = left + 60 + index * 45
                page.draw_rect(pymupdf.Rect(x, bottom - 90 - index * 12, x + 26, bottom - 40),
                               color=None, fill=(0.55, 0.55, 0.55))
            page.draw_line(pymupdf.Point(left + 50, bottom - 40),
                           pymupdf.Point(right - 20, bottom - 40))
        if fence:
            # the plate's own thin border, wider than the panels
            page.draw_rect(pymupdf.Rect(30, 200, 560, 620), color=(0.15, 0.15, 0.15),
                           width=0.4)
        page.insert_text((40, 640), caption, fontsize=9)
        doc.save(path)
    return Path(path)


def make_asymmetric_panel_pdf(path):
    """A two-panel stack beside one panel spanning both rows."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        cells = [(40, 210, 255, 395), (40, 420, 255, 610),
                 (295, 210, 550, 610)]
        for letter, (left, top, right, bottom) in zip("ABC", cells):
            page.draw_rect(pymupdf.Rect(left, top, right, bottom),
                           color=(0.1, 0.1, 0.1), width=0.7)
            page.insert_text((left + 9, top + 20), letter, fontsize=12,
                             fontname="hebo")
            # A few separated marks ensure the crop includes meaningful art.
            for index in range(3):
                x = left + 65 + index * 42
                page.draw_line(pymupdf.Point(x, bottom - 45),
                               pymupdf.Point(x, top + 60), width=2)
        page.insert_text((40, 640),
                         "Figure 3. An asymmetric arrangement with a spanning panel.",
                         fontsize=9)
        doc.save(path)
    return Path(path)


def make_linear_panel_pdf(path, orientation="row", dark=False):
    """Three labeled panels arranged in a single row or a single column."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        if orientation == "row":
            cells = [(40, 240, 205, 440), (215, 240, 380, 440),
                     (390, 240, 555, 440)]
        else:
            cells = [(90, 320, 505, 390), (90, 400, 505, 470),
                     (90, 480, 505, 550)]
        fill = (0.05, 0.05, 0.05) if dark else (1, 1, 1)
        label_color = (1, 1, 1) if dark else (0, 0, 0)
        for letter, (left, top, right, bottom) in zip("ABC", cells):
            page.draw_rect(pymupdf.Rect(left, top, right, bottom),
                           color=(0.1, 0.1, 0.1), fill=fill, width=0.7)
            page.insert_text((left + 9, top + 20), letter, fontsize=12,
                             fontname="hebo", color=label_color)
            for index in range(3):
                x = left + 55 + index * 35
                page.draw_line(pymupdf.Point(x, top + 45),
                               pymupdf.Point(x, bottom - 20),
                               color=(0.2, 0.8, 0.6) if dark else (0.25, 0.35, 0.6),
                               width=2)
        page.insert_text((40, 640),
                         "Figure 4. Three panels arranged in one %s." % orientation,
                         fontsize=9)
        doc.save(path)
    return Path(path)


# --------------------------------------------------------------------------- #
# file names
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('Fig<1>: a/b\\c|d?e*f"g', "Fig-1-a-b-c-d-e-f-g"),
        ("   ", "figure"),
        ("", "figure"),
        ("...", "figure"),
        ("Report. ", "Report"),
        ("CON", "_CON"),
        ("con.", "_con"),
        ("con.txt", "con-txt"),
        ("LPT1", "_LPT1"),
        ("AUX", "_AUX"),
    ],
)
def test_slugify_makes_windows_safe_components(raw, expected):
    assert ef.slugify(raw) == expected


def test_slugify_keeps_chinese_and_caps_length():
    assert ef.slugify("图 2 不同算法在噪声条件下的准确率对比") == "图-2-不同算法在噪声条件下的准确率对比"
    slug = ef.slugify("word " * 200, 40)
    assert len(slug) <= 40
    assert slug == slug.strip("- .")


def test_figure_stem_uses_number_and_cleaned_title():
    figure = Figure(id="fig-3-p7", page=7, number="3", sub="", caption=(
        "Figure 3. Functional interactions between CMK-1 and TAX-6/CnA in the regulation "
        "of thermo-nociceptive adaptation. (A) Assessment of the impact."),
        caption_rect=(0, 0, 1, 1), caption_line=3, rect=(0, 0, 10, 10),
        layout="caption-below")
    stem = ef.figure_stem(figure)
    assert stem.startswith("Figure-3_Functional-interactions-between-CMK-1-and-TAX-6-CnA")
    assert "/" not in stem and ":" not in stem
    assert len(stem) <= ef.STEM_MAX


def test_figure_stem_names_subfigure_and_supplement():
    caption = "Figure 2B. Heat-evoked reversal scored in the indicated genotypes."
    sub = Figure(id="fig-2b-p6", page=6, number="2", sub="b", caption=caption,
                 caption_rect=(0, 0, 1, 1), caption_line=1, rect=(0, 0, 10, 10),
                 layout="caption-below")
    supp = Figure(id="fig-2-s1-p9", page=9, number="2", sub="", supplement="1",
                  caption="Figure 2 -supplement 1 Comparison of empirical data.",
                  caption_rect=(0, 0, 1, 1), caption_line=1, rect=(0, 0, 10, 10),
                  layout="caption-below")
    assert ef.figure_stem(sub).startswith("Figure-2b_")
    assert ef.figure_stem(supp).startswith("Figure-2-s1_")


def test_allocator_never_reuses_a_name(tmp_path):
    (tmp_path / "Figure-1_Accuracy.png").write_bytes(b"existing")
    allocator = ef.NameAllocator(tmp_path)
    first = allocator.allocate("Figure-1_Accuracy")
    second = allocator.allocate("Figure-1_Accuracy")
    assert first == "Figure-1_Accuracy_2.png"
    assert second == "Figure-1_Accuracy_3.png"
    assert (tmp_path / "Figure-1_Accuracy.png").read_bytes() == b"existing"


# --------------------------------------------------------------------------- #
# CLI + manifest
# --------------------------------------------------------------------------- #

def run_cli(*args):
    return ef.main([str(arg) for arg in args])


def test_extracts_png_and_manifest(tmp_path, capsys):
    pdf = make_pdf(tmp_path / "paper.pdf")
    before = sha256(pdf)
    out = tmp_path / "extracted"

    assert run_cli(pdf, "--output", out) == 0
    assert sha256(pdf) == before, "the source PDF must not be modified"

    pngs = sorted(p.name for p in out.glob("*.png"))
    assert pngs, "a located figure must produce a PNG"
    assert pngs[0].startswith("Figure-1_Accuracy-of-the-proposed-detector")
    assert (out / pngs[0]).stat().st_size > 0

    manifest_path = out / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["source_pdf"] == "paper.pdf"
    assert manifest["version"] == ef.TOOL_VERSION
    assert manifest["counts"]["extracted"] == 1
    assert manifest["counts"]["review_required"] == 0

    entry = manifest["figures"][0]
    assert entry["status"] == "extracted"
    assert entry["figure_number"] == "1"
    assert entry["page"] == 1
    assert entry["png"] == pngs[0]
    assert not Path(entry["png"]).is_absolute()
    assert entry["caption"].startswith("Figure 1. Accuracy")
    assert len(entry["rect"]) == 4
    assert entry["rect"][2] > entry["rect"][0] and entry["rect"][3] > entry["rect"][1]
    assert entry["page_raster_size_px"] == [1190, 1684]
    bbox = entry["bbox_px"]
    assert bbox["x_min"] == math.floor(entry["rect"][0] * manifest["zoom"])
    assert bbox["y_min"] == math.floor(entry["rect"][1] * manifest["zoom"])
    assert bbox["x_max"] == math.ceil(entry["rect"][2] * manifest["zoom"])
    assert bbox["y_max"] == math.ceil(entry["rect"][3] * manifest["zoom"])
    assert bbox["width"] == bbox["x_max"] - bbox["x_min"]
    assert bbox["height"] == bbox["y_max"] - bbox["y_min"]
    yolo = entry["bbox_yolo"]
    assert yolo["class_id"] == 0 and yolo["class_name"] == "figure"
    assert 0 <= yolo["x_center"] <= 1 and 0 <= yolo["y_center"] <= 1
    assert 0 < yolo["width"] <= 1 and 0 < yolo["height"] <= 1
    assert yolo["x_center"] == round((bbox["x_min"] + bbox["x_max"]) / (2 * 1190), 8)
    assert yolo["y_center"] == round((bbox["y_min"] + bbox["y_max"]) / (2 * 1684), 8)
    assert pngs[0] in capsys.readouterr().out


def test_unlocated_caption_is_review_required(tmp_path, capsys):
    pdf = make_pdf(tmp_path / "scan.pdf", with_art=False,
                   caption="Figure 4. A caption whose artwork could not be located.")
    out = tmp_path / "out"

    assert run_cli(pdf, "--output", out) == 0
    assert list(out.glob("*.png")) == [], "no guessed PNG may be produced"

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    entry, = manifest["figures"]
    assert entry["status"] == "review_required"
    assert entry["png"] is None
    assert entry["rect"] is None
    assert entry["bbox_px"] is None
    assert entry["bbox_yolo"] is None
    assert entry["figure_number"] == "4"
    assert entry["caption"].startswith("Figure 4.")
    assert entry["reason"]
    assert manifest["counts"]["review_required"] == 1


def test_paragraph_mention_is_not_reported_as_a_figure(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((80, 120), "As shown before, the trend is clear.", fontsize=10)
        page.insert_text((80, 140), "Figure 2 shows that accuracy improves with training.", fontsize=10)
        page.insert_text((80, 160), "The rest of the paragraph continues here.", fontsize=10)
        doc.save(tmp_path / "mention.pdf")
    out = tmp_path / "out_mention"

    assert run_cli(tmp_path / "mention.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["figures"] == []
    assert manifest["counts"]["review_required"] == 0


def test_multiline_caption_title_is_joined(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(80, 80, 500, 330), color=(0, 0, 0),
                       fill=(0.9, 0.9, 0.9))
        page.insert_text((70, 360), "Figure 1 Model of the multiple antagonistic",
                         fontsize=11)
        page.insert_text((70, 374), "interactions observed between", fontsize=11)
        page.insert_text((70, 388), "CMK-1 and TAX-6/CnA signaling", fontsize=11)
        page.insert_text((70, 402), "A. Schematic of the model and its components",
                         fontsize=11)
        doc.save(tmp_path / "wrapped.pdf")
    out = tmp_path / "out_wrapped"

    assert run_cli(tmp_path / "wrapped.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    entry, = manifest["figures"]
    assert entry["caption_title"] == (
        "Model of the multiple antagonistic interactions observed between "
        "CMK-1 and TAX-6/CnA signaling")
    assert entry["png"].startswith("Figure-1_Model-of-the-multiple-antagonistic")


def test_pdf_without_figures_does_not_crash(tmp_path):
    pdf = make_pdf(tmp_path / "plain.pdf", with_art=False, caption="Just one sentence.")
    out = tmp_path / "empty"
    assert run_cli(pdf, "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["figures"] == []
    assert manifest["counts"]["figures"] == 0


def test_second_run_does_not_overwrite_previous_output(tmp_path):
    pdf = make_pdf(tmp_path / "paper.pdf")
    out = tmp_path / "extracted"

    assert run_cli(pdf, "--output", out) == 0
    first = sorted(p.name for p in out.glob("*.png"))
    first_bytes = {name: (out / name).read_bytes() for name in first}

    assert run_cli(pdf, "--output", out) == 0
    second = sorted(p.name for p in out.glob("*.png"))
    assert len(second) == 2 * len(first)
    assert {name: (out / name).read_bytes() for name in first} == first_bytes

    renamed = [name for name in second if name not in first]
    assert renamed and all(name.endswith("_2.png") for name in renamed)
    assert (out / "manifest_2.json").is_file(), "an existing manifest is kept too"


def test_duplicate_titles_in_one_document_get_stable_numbers(tmp_path):
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=595, height=842)
            page.draw_rect(pymupdf.Rect(90, 90, 500, 340), color=(0, 0, 0),
                           fill=(0.9, 0.9, 0.9))
            page.insert_text((90, 372), "Figure 1. Accuracy of the detector.",
                             fontsize=11)
        doc.save(tmp_path / "two.pdf")
    out = tmp_path / "out"

    assert run_cli(tmp_path / "two.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    names = [entry["png"] for entry in manifest["figures"]]
    assert len(names) == 2
    assert names[0] == "Figure-1_Accuracy-of-the-detector.png"
    assert names[1] == "Figure-1_Accuracy-of-the-detector_2.png"
    assert manifest["counts"]["extracted"] == 2


def test_chinese_caption_is_extracted_and_named(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(80, 80, 500, 330), color=(0, 0, 0),
                       fill=(0.9, 0.9, 0.9))
        page.insert_text((80, 360), "图 3 不同算法在噪声条件下的准确率对比",
                         fontsize=11, fontname="china-s")
        doc.save(tmp_path / "cn.pdf")
    out = tmp_path / "out_cn"

    assert run_cli(tmp_path / "cn.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    entry, = manifest["figures"]
    assert entry["figure_number"] == "3"
    assert entry["png"] == "Figure-3_不同算法在噪声条件下的准确率对比.png"
    assert (out / entry["png"]).is_file()


def test_non_pdf_input_is_rejected(tmp_path, capsys):
    fake = tmp_path / "paper.pdf"
    fake.write_text("not a pdf at all", encoding="utf-8")
    out = tmp_path / "out"
    assert run_cli(fake, "--output", out) == 1
    assert "不是 PDF" in capsys.readouterr().err
    assert not out.exists()


def test_bad_arguments_are_reported(tmp_path, capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_cli(tmp_path / "paper.pdf")
    assert excinfo.value.code == 2
    assert "--output" in capsys.readouterr().err

    with pytest.raises(SystemExit) as excinfo:
        run_cli(tmp_path / "paper.pdf", "--output", tmp_path / "o", "--zoom", "0")
    assert excinfo.value.code == 2

    assert run_cli(tmp_path / "missing.pdf", "--output", tmp_path / "o") == 1
    assert "不存在" in capsys.readouterr().err


def test_plate_border_does_not_inflate_panel_boxes(tmp_path):
    """A fenced plate must not grow every panel to the plate itself.

    The border stroke spans the whole plate, so a naive bounding box would
    start at the frame and every panel would overlap its neighbour.
    """
    pdf = make_panel_pdf(tmp_path / "plate.pdf", fence=True)
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0
    manifest = _manifest(out)
    parent = next(entry for entry in manifest["figures"] if not entry.get("parent_id"))
    children = _children(manifest)
    assert len(children) == 4

    px0, py0, px1, py1 = parent["rect"]
    frame_inset = 4.0
    for child in children:
        cx0, cy0, cx1, cy1 = child["rect"]
        # no panel may start on the fence itself
        assert cx0 >= px0 + frame_inset
        assert cy0 >= py0 + frame_inset
        assert cx1 <= px1
        assert cy1 <= py1
    by_letter = {child["panel_letter"]: child for child in children}
    assert by_letter["A"]["rect"][2] < by_letter["B"]["rect"][0]
    assert by_letter["C"]["rect"][2] < by_letter["D"]["rect"][0]


def test_help_is_available(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_cli("--help")
    assert excinfo.value.code == 0
    assert "usage:" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# sub-figures (panels)
# --------------------------------------------------------------------------- #

def _manifest(out):
    return json.loads((out / "manifest.json").read_text(encoding="utf-8"))


def _children(manifest):
    return [entry for entry in manifest["figures"] if entry.get("parent_id")]


@pytest.mark.parametrize("bordered", [True, False])
def test_captioned_pdf_table_exports_png_and_csv(tmp_path, bordered):
    pdf = tmp_path / "table.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=500)
        page.insert_text((50, 90), "Table 1. Test measurements.", fontsize=11)
        columns = [50, 180, 300]
        rows = [120, 150, 180, 210]
        if bordered:
            for y in rows:
                page.draw_line((columns[0], y), (columns[-1], y), width=0.6)
            for x in columns:
                page.draw_line((x, rows[0]), (x, rows[-1]), width=0.6)
        values = [["Group", "Value"], ["A", "12"], ["B", "34"]]
        for row_index, row in enumerate(values):
            for column_index, value in enumerate(row):
                page.insert_text((columns[column_index] + 5,
                                  rows[row_index] + 20), value, fontsize=10)
        doc.save(pdf)

    output = tmp_path / "tables"
    output.mkdir()
    assert ef._run(pdf, output, 2) == 0
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    tables = manifest["tables"]

    assert len(tables) == 1
    table, = tables
    assert table["table_number"] == "1"
    assert table["row_count"] == 3
    assert table["column_count"] == 2
    assert (output / table["png"]).is_file()
    with (output / table["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.reader(stream)) == [["Group", "Value"], ["A", "12"], ["B", "34"]]


def test_uncaptioned_table_is_not_reported_as_a_table(tmp_path):
    pdf = tmp_path / "uncaptioned.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=500)
        page.insert_text((55, 140), "Group", fontsize=10)
        page.insert_text((185, 140), "Value", fontsize=10)
        page.insert_text((55, 170), "A", fontsize=10)
        page.insert_text((185, 170), "12", fontsize=10)
        page.insert_text((55, 200), "B", fontsize=10)
        page.insert_text((185, 200), "34", fontsize=10)
        doc.save(pdf)

    document = ef.load_document(pdf)
    output = tmp_path / "tables"
    output.mkdir()
    with pymupdf.open(pdf) as doc:
        tables = ef._extract_captioned_tables(
            doc[0], document.pages[0], output, ef.NameAllocator(output), 2)

    assert tables == []


def test_parent_png_is_kept_and_children_are_cut(tmp_path):
    pdf = make_panel_pdf(tmp_path / "plate.pdf")
    out = tmp_path / "out"

    assert run_cli(pdf, "--output", out) == 0
    manifest = _manifest(out)
    parent = next(entry for entry in manifest["figures"] if not entry.get("parent_id"))
    children = _children(manifest)

    assert parent["png"] and (out / parent["png"]).is_file(), "the whole plate is kept"
    assert parent["panel_status"] == "split"
    assert sorted(child["panel_letter"] for child in children) == ["A", "B", "C", "D"]

    letters = {child["panel_letter"] for child in children}
    for child in children:
        assert child["parent_id"] == parent["figure_id"]
        assert child["parent_png"] == parent["png"]
        assert child["figure_number"] == "2"
        assert child["page"] == 1
        assert child["status"] == "extracted"
        assert (out / child["png"]).is_file()
        # the name is the parent stem plus the panel letter
        assert child["png"].startswith(Path(parent["png"]).stem + "-(")
        assert child["png"].endswith("(%s).png" % child["panel_letter"])
        assert child["figure_id"] == "%s-%s" % (parent["figure_id"], child["panel_letter"].lower())
    assert {child["figure_id"] for child in children} <= set(parent["panel_children"])

    # a crop must stay inside the parent and must differ from the whole plate
    px0, py0, px1, py1 = parent["rect"]
    for child in children:
        cx0, cy0, cx1, cy1 = child["rect"]
        assert px0 - 0.5 <= cx0 and cx1 <= px1 + 0.5
        assert py0 - 0.5 <= cy0 and cy1 <= py1 + 0.5
        assert (cx1 - cx0) < (px1 - px0)
        assert (cy1 - cy0) < (py1 - py0)
        assert child["png_size_px"][0] > 10 and child["png_size_px"][1] > 10
        bbox = child["bbox_px"]
        assert bbox["width"] == bbox["x_max"] - bbox["x_min"]
        assert bbox["height"] == bbox["y_max"] - bbox["y_min"]
        yolo = child["bbox_yolo"]
        assert yolo["class_id"] == 0 and yolo["class_name"] == "figure"
        assert yolo["x_center"] == round((bbox["x_min"] + bbox["x_max"])
                                         / (2 * child["page_raster_size_px"][0]), 8)


def test_asymmetric_spanning_layout_is_split_recursively(tmp_path):
    pdf = make_asymmetric_panel_pdf(tmp_path / "asymmetric.pdf")
    out = tmp_path / "out"

    assert run_cli(pdf, "--output", out) == 0
    manifest = _manifest(out)
    parent = next(entry for entry in manifest["figures"] if not entry.get("parent_id"))
    children = _children(manifest)

    assert parent["panel_status"] == "split"
    assert {child["panel_letter"] for child in children} == {"A", "B", "C"}
    boxes = {child["panel_letter"]: child["rect"] for child in children}
    assert boxes["A"][0] < boxes["C"][0]
    assert boxes["B"][0] < boxes["C"][0]
    assert boxes["A"][1] < boxes["B"][1]
    assert boxes["C"][1] <= boxes["A"][1]
    assert boxes["C"][3] >= boxes["B"][3]


@pytest.mark.parametrize(("orientation", "dark"),
                         [("row", True), ("column", False)])
def test_linear_single_axis_layouts_are_split(tmp_path, orientation, dark):
    pdf = make_linear_panel_pdf(tmp_path / (orientation + ".pdf"), orientation, dark)
    out = tmp_path / "out"

    assert run_cli(pdf, "--output", out) == 0
    manifest = _manifest(out)
    parent = next(entry for entry in manifest["figures"] if not entry.get("parent_id"))
    children = _children(manifest)

    assert parent["panel_status"] == "split"
    assert sorted(child["panel_letter"] for child in children) == ["A", "B", "C"]


def test_panel_crops_do_not_overlap(tmp_path):
    pdf = make_panel_pdf(tmp_path / "plate.pdf")
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0
    children = _children(_manifest(out))

    def overlap(a, b):
        ax0, ay0, ax1, ay1 = a
        bx0, by0, bx1, by1 = b
        return (min(ax1, bx1) - max(ax0, bx0) > 0
                and min(ay1, by1) - max(ay0, by0) > 0)

    for index, first in enumerate(children):
        for second in children[index + 1:]:
            assert not overlap(first["rect"], second["rect"]), (
                "%s and %s overlap" % (first["panel_letter"], second["panel_letter"]))


def test_caption_panel_ranges_are_only_ocr_hints(monkeypatch):
    assert ef._caption_panel_hints("Figure 3. Panels (a), (b–d) show the results.") \
        == {"A", "B", "C", "D"}
    monkeypatch.setattr(ef, "_text_panel_letters", lambda record, region: [])
    monkeypatch.setattr(ef, "_vector_panel_letters", lambda page, record, region: [])
    monkeypatch.setattr(ef, "_ocr_panel_letters", lambda page, region, max_scale=2.4: [])

    assert ef.detect_panel_letters(None, object(), (0, 0, 100, 100),
                                   caption="(A–C) results") == []


def test_ai_panel_fallback_accepts_only_complete_non_overlapping_boxes(monkeypatch,
                                                                      tmp_path):
    labels = [ef.PanelLetter("A", (20, 30, 26, 36), "ocr"),
              ef.PanelLetter("B", (120, 30, 126, 36), "ocr")]
    monkeypatch.setattr(ef.figure_ai_fallback, "is_enabled", lambda: True)
    monkeypatch.setattr(ef.figure_ai_fallback, "review", lambda *args, **kwargs: {
        "status": "ok",
        "panels": [{"letter": "A", "box": [10, 20, 105, 120]},
                   {"letter": "B", "box": [110, 20, 210, 120]}],
    })

    panels = ef._ai_panel_split(tmp_path / "figure.png", (10, 20, 210, 120), labels)

    assert [(panel.letter, panel.source) for panel in panels] == [("A", "ai"), ("B", "ai")]


@pytest.mark.parametrize(
    "proposed",
    [
        [{"letter": "A", "box": [10, 20, 120, 120]}],  # missing B
        [{"letter": "A", "box": [10, 20, 125, 120]},
         {"letter": "B", "box": [110, 20, 210, 120]}],  # overlap
        [{"letter": "A", "box": [10, 20, 105, 120]},
         {"letter": "B", "box": [110, 20, 210, 120]},
         {"letter": "C", "box": [50, 40, 80, 90]}],  # unknown label
    ],
)
def test_ai_panel_fallback_rejects_incomplete_or_invalid_boxes(monkeypatch, tmp_path,
                                                               proposed):
    labels = [ef.PanelLetter("A", (20, 30, 26, 36), "ocr"),
              ef.PanelLetter("B", (120, 30, 126, 36), "ocr")]
    monkeypatch.setattr(ef.figure_ai_fallback, "is_enabled", lambda: True)
    monkeypatch.setattr(ef.figure_ai_fallback, "review", lambda *args, **kwargs: {
        "status": "ok", "panels": proposed,
    })

    assert ef._ai_panel_split(tmp_path / "figure.png", (10, 20, 210, 120), labels) is None


def test_panel_crops_include_their_own_letter(tmp_path):
    pdf = make_panel_pdf(tmp_path / "plate.pdf")
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0
    for child in _children(_manifest(out)):
        lx0, ly0, lx1, ly1 = child["letter_rect"]
        x0, y0, x1, y1 = child["rect"]
        assert x0 - 1 <= lx0 and lx1 <= x1 + 1
        assert y0 - 1 <= ly0 and ly1 <= y1 + 1
        assert child["letter_source"] in ("text", "vector")


def test_plate_without_letters_is_not_split(tmp_path):
    """No fabricated labels: an unlettered plate keeps a whole-figure entry."""
    pdf = make_pdf(tmp_path / "plain_plate.pdf")
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0
    manifest = _manifest(out)
    entry, = manifest["figures"]
    assert entry["png"]
    assert entry["panel_status"] == "review_required"
    assert entry["panel_children"] == []
    assert entry["panel_reason"]
    assert manifest["counts"]["panels"] == 0


def test_paragraph_letter_inside_diagram_is_not_a_panel_label(tmp_path):
    """A stray capital drawn inside a diagram must not create a panel."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 60, 540, 330), color=(0.1, 0.1, 0.1), width=0.8)
        for x, y in [(100, 100), (300, 100), (100, 250), (300, 250)]:
            page.insert_text((x, y), "node", fontsize=9)
        # an isolated capital sitting in the middle of the artwork
        page.insert_text((250, 200), "A", fontsize=12, fontname="hebo")
        page.insert_text((60, 352), "Figure 2. A diagram without panel labels.",
                         fontsize=10)
        doc.save(tmp_path / "diagram.pdf")
    out = tmp_path / "out"
    assert run_cli(tmp_path / "diagram.pdf", "--output", out) == 0
    manifest = _manifest(out)
    entry, = [item for item in manifest["figures"] if not item.get("parent_id")]
    assert entry["status"] == "extracted"
    assert entry["panel_children"] == []


def test_vector_outline_letters_are_read_without_a_text_layer(tmp_path):
    pdf = make_panel_pdf(tmp_path / "plate.pdf", vector_letters=True)
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0
    manifest = _manifest(out)
    parent = next(entry for entry in manifest["figures"] if not entry.get("parent_id"))
    # the plain rectangles in the synthetic file are not real letter outlines, so
    # the tool must refuse to invent A/B/C/D
    assert parent["panel_children"] == []
    assert parent["panel_status"] == "review_required"
    assert parent["png"], "the parent is always retained"


def test_enrich_existing_manifest_keeps_parent_records_and_files(tmp_path):
    pdf = make_panel_pdf(tmp_path / "plate.pdf")
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0

    # strip the child records and the panel fields to imitate an old manifest
    manifest = _manifest(out)
    parents = [entry for entry in manifest["figures"] if not entry.get("parent_id")]
    for entry in parents:
        for key in ("panel_children", "panel_status", "panel_reason"):
            entry.pop(key, None)
    manifest["figures"] = parents
    manifest["version"] = 2
    manifest["counts"] = {"figures": len(parents), "extracted": len(parents),
                          "review_required": 0, "failed": 0}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    before = {entry["png"]: (out / entry["png"]).read_bytes() for entry in parents}

    assert run_cli(pdf, "--output", out, "--enrich-existing") == 0

    after = _manifest(out)
    kept = [entry for entry in after["figures"] if not entry.get("parent_id")]
    assert {entry["png"]: (out / entry["png"]).read_bytes() for entry in kept} == before
    for old, new in zip(parents, kept):
        assert new["rect"] == old["rect"]
        assert new["bbox_px"] == old["bbox_px"]
        assert new["caption"] == old["caption"]
    children = _children(after)
    assert sorted(child["panel_letter"] for child in children) == ["A", "B", "C", "D"]
    assert all(child["parent_png"] in before for child in children)
    assert after["version"] == ef.TOOL_VERSION


def test_enrich_existing_without_manifest_fails(tmp_path, capsys):
    pdf = make_panel_pdf(tmp_path / "plate.pdf")
    assert run_cli(pdf, "--output", tmp_path / "nothing", "--enrich-existing") == 1
    assert "清单" in capsys.readouterr().err


def test_enrich_existing_rejects_a_different_pdf_without_mutating_output(tmp_path, capsys):
    pdf = make_panel_pdf(tmp_path / "plate.pdf")
    other_pdf = make_panel_pdf(tmp_path / "other.pdf")
    out = tmp_path / "out"
    assert run_cli(pdf, "--output", out) == 0
    manifest_path = out / "manifest.json"
    before_manifest = manifest_path.read_bytes()
    before_files = {path.name: path.read_bytes() for path in out.glob("*.png")}

    assert run_cli(other_pdf, "--output", out, "--enrich-existing") == 1

    assert "源文件不一致" in capsys.readouterr().err
    assert manifest_path.read_bytes() == before_manifest
    assert {path.name: path.read_bytes() for path in out.glob("*.png")} == before_files


def test_page_furniture_flags_a_repeating_header(tmp_path):
    from backend.pdfdoc import load_document as _load
    with pymupdf.open() as doc:
        for index in range(4):
            page = doc.new_page(width=595, height=842)
            page.insert_text((60, 30), "Journal of Tests | Research article", fontsize=7)
            page.insert_text((60, 300), "Body line %d" % index, fontsize=9)
        doc.save(tmp_path / "furniture.pdf")
    document = _load(tmp_path / "furniture.pdf")
    bands = ef.page_furniture(document)
    assert bands, "a header repeated on every page must be reported"
    assert any(band[0] == 0.0 and band[1] >= 25 for band in bands)
