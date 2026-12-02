"""Prepare fixed PlotGround panels and independent XLSX reference CSVs.

From the project root: python chartaudit_v2/sample_check.py
Score one run: python chartaudit_v2/sample_check.py score 623428 --run RUN_DIR
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import statistics
import zipfile
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils.cell import get_column_letter, range_boundaries
from PIL import Image


# The mappings below were checked against the figure labels and workbook headers.
# Numeric answers are read only from the workbook at preparation time.
SAMPLES = {
    "271171": {
        "figure": "111/figures/271171v2_fig5.png",
        "source": "111/source/271171_file15.xlsx",
        "panel_id": "271171_fig5_DS1",
        "crop": (0, 0, 800, 816),
        "sheet": "Foglio1",
        "points": [
            (category, phase, f"{col}{row}")
            for category, col in [("Saturated", "C"), ("Unsaturated", "K")]
            for phase, row in [
                ("Exponential phase", 61), ("Stationary phase", 62),
                ("Spontaneous persisters", 68),
            ]
        ],
        "note": "Fig. 5 left. C is SATURATED; K is UFAs (Effect). "
                "The workbook calls spontaneous persisters Type II Persister.",
    },
    "623428": {
        "figure": "111/figures/623428v2_fig2.png",
        "source": "111/source/623428_file02.xlsx",
        "panel_id": "623428_fig2_C",
        "crop": (0, 592, 298, 960),
        "sheet": "Fig2",
        "points": [
            ("Control", "Uninf", "B20:B24"), ("Control", "INF", "C20:C25"),
            ("Ahcy-RNAi", "Uninf", "D20:D24"), ("Ahcy-RNAi", "INF", "E20:E24"),
        ],
        "note": "Fig. 2C, column group headers in row 18, labels in row 19. "
                "Each bar is the mean of its replicate column. The CSV and CLI "
                "mapping use category for the outer group (e.g. Control) and "
                "series for the inner label (Uninf or INF).",
    },
    "271171-right": {
        "figure": "111/figures/271171v2_fig5.png",
        "source": "111/source/271171_file15.xlsx",
        "panel_id": "271171_fig5_MG1655",
        "crop": (800, 0, 1600, 816),
        "sheet": "Foglio1",
        "points": [
            (category, series, f"{col}{row}")
            for category, col in [("Saturated", "C"), ("Unsaturated", "K")]
            for series, row in [
                ("Exponential phase", 64), ("Stationary phase", 65),
                ("Triggered persisters", 67),
            ]
        ],
        "note": "Held-out right panel of Fig. 5 in the same paper as DS1. "
                "Rows 64 and 65 are MG1655 means; row 67 is Type I Persister. "
                "Columns C and K contain SATURATED and UFAs (Effect). "
                "The parent figure supplies the shared axis title and percent unit.",
    },
}


def prepare_sample(archive: zipfile.ZipFile, sample_id: str, root: Path) -> Path:
    spec = SAMPLES[sample_id]
    dest = root / sample_id
    dest.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(archive.read(spec["figure"]))) as source_image:
        crop = spec["crop"]
        if crop[2] > source_image.width or crop[3] > source_image.height:
            raise ValueError(f"Figure dimensions do not contain crop {crop}")
        source_image.crop(crop).save(dest / "panel.png")

    xlsx = dest / "source.xlsx"
    xlsx.write_bytes(archive.read(spec["source"]))
    workbook = load_workbook(xlsx, data_only=True, read_only=True)
    refs, mappings, columns = [], [], []
    try:
        sheet = workbook[spec["sheet"]]
        for category, series, address in spec["points"]:
            if ":" in address:
                values = [cell.value for row in sheet[address] for cell in row]
                operation = "mean"
            else:
                values = [sheet[address].value]
                operation = "direct"
            if any(type(v) not in (float, int) or not math.isfinite(v) for v in values):
                raise ValueError(f"Expected numeric measurements at {sheet.title}!{address}")
            mappings.append(dict(category=category, series=series, cells=address, operation=operation))
            col, start, _, end = range_boundaries(address)
            columns.append(dict(category=category, series=series, col=get_column_letter(col),
                                data_row_start=start, data_row_end=end))
            refs.append(dict(panel_id=spec["panel_id"], category=category, series=series,
                             value=statistics.mean(values), unit="%", review_status="ok",
                             source_sheet=sheet.title, source_cell=address))
    finally:
        workbook.close()

    mapping = {k: v for k, v in spec.items() if k != "points"}
    mapping.update(unit="%", origin="manually_verified_workbook_mapping", points=mappings)
    mapping["selected_index"] = 0
    mapping["ambiguous"] = False
    mapping["candidates"] = [{
        "name": spec["panel_id"], "sheet": spec["sheet"], "layout": "column_groups",
        "header_row": 19 if sample_id == "623428" else 60,
        "data_row_start": min(c["data_row_start"] for c in columns),
        "data_row_end": max(c["data_row_end"] for c in columns),
        "aggregate": "mean" if sample_id == "623428" else "direct",
        "unit": "%", "series_columns": columns,
    }]
    (dest / "reference_mapping.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with (dest / "standard_data.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(refs[0]))
        writer.writeheader()
        writer.writerows(refs)
    return dest


def score_sample(sample_id: str, root: Path, run: Path) -> Path:
    """Score the exported CSV unchanged against the independently mapped workbook."""
    if __package__:
        from .evaluator import evaluate_csvs
    else:
        from evaluator import evaluate_csvs

    target = run / "reference_check"
    manifest = run / "run_summary.json"
    if manifest.exists() and json.loads(manifest.read_text(encoding="utf-8")).get("ok") is False:
        raise ValueError(f"本次运行尚未成功，请检查 {manifest}")
    evaluate_csvs(run / "chart_read" / "chart_data.csv", root / sample_id / "standard_data.csv", target)
    return target / "report.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=["prepare", "score"], default="prepare")
    parser.add_argument("sample", nargs="?", choices=list(SAMPLES))
    parser.add_argument("--zip", type=Path, default=Path("数据集.zip"))
    parser.add_argument("--out", type=Path, default=Path("outputs/panel-check"))
    parser.add_argument("--run", type=Path, help="Directory containing chart_read/chart_data.csv")
    args = parser.parse_args()
    if args.action == "score":
        if not args.sample or not args.run:
            parser.error("score requires a sample ID and --run")
        print(score_sample(args.sample, args.out, args.run))
        return
    with zipfile.ZipFile(args.zip) as archive:
        for sid in ([args.sample] if args.sample else SAMPLES):
            print(prepare_sample(archive, sid, args.out))


if __name__ == "__main__":
    main()
