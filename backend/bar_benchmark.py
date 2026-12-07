"""Offline bar regressions or a live, image-isolated website read."""
import argparse
import csv
import json
import random
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import fmean, median

from PIL import Image

from . import bar_tolerance, chart_upload, config, workbook_candidates

SAMPLES = config.REPO_ROOT / "cwh" / "bar_csv_test"
CASES = ("613419_fig2C", "611953_fig4c", "623428_fig2_C")
EXAMPLE = Path(__file__).parent / "cwh_reader" / "examples" / "623428"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def fixture_observation(folder):
    if folder.name == "623428_fig2_C":
        return read_json(EXAMPLE / "chart_observation.json"), read_json(EXAMPLE / "bar_top_reference.json")["points"]
    source = read_json(folder / "chart.json")
    with Image.open(folder / source["image"]) as image:
        w, h = image.size
    axes = {k: {"axis_id": k, "scale": "linear", "baseline_value": 0,
                "ticks": [{"value": v, "y_ratio": y/h} for y, v in ticks]}
            for k, ticks in source["ticks"].items()}
    rng = random.Random(42)
    points = []
    for point in source["points"]:
        x = round(point["x"]) + rng.randint(-5, 5)
        y = round(point["y"]) + rng.randint(-5, 5)
        points.append({"category": point["category"], "series": point["series"], "axis_id": point["axis"],
                       "position_x_ratio": x/(w-1), "position_y_ratio": y/h, "value_source": "axis_position",
                       "confidence": point["confidence"], "review_status": "review" if point["review"] == "check" else "ok"})
    observation = {"panel_id": folder.name, "chart_type": "grouped_bar", "y_unit": source["unit"],
                   "y_label": "c-Fos proportion" if source["unit"] == "proportion" else "Heat-evoked reversal rate (%)",
                   "points": points}
    if len(axes) == 1:
        observation["y_axis"] = next(iter(axes.values()))
    else:
        observation["y_axes"] = axes
    return observation, source["points"]


def fixture_candidate(folder):
    if folder.name != "623428_fig2_C":
        return read_json(folder / "candidate.json")
    rule = read_json(EXAMPLE / "xlsx_schema.json")["candidates"][0]
    # The B, D and E observation columns end on row 24. Row 25 contains only C25.
    groups = []
    for item in rule["series_columns"]:
        col = item["col"]
        end = 25 if col == "C" else 24
        groups.append({"category": item["category"], "series": item["series"],
                       "category_cell": "B18" if col in ("B", "C") else "D18", "series_cell": f"{col}19",
                       "range": f"{col}20:{col}{end}", "count": end-19, "operation": rule["aggregate"]})
    return {"sheet": rule["sheet"], "mode": "aggregate", "header_rows": [18, 19],
            "groups": groups, "unit": rule["unit"], "reason": rule["reason"]}


def offline(folder):
    from .cwh_integration import read_observation
    image = (folder / "panel.png").read_bytes()
    raw, reference = fixture_observation(folder)
    rows, readings, refined = read_observation(image, folder.name, raw)
    chart, rows = chart_upload._package_chart_readings(image, folder.name, rows, readings, refined)
    # Only after image reading is finished do we open the independent source.
    workbook = next(folder.glob("*.xlsx")).read_bytes()
    sheets = workbook_candidates.inspect_workbook(workbook)
    result = chart_upload._complete_workbook(chart, rows, workbook, fixture_candidate(folder),
                                             sheets, None, "离线结构规则")
    if reference:
        h = chart["image_input"]["model_input_size"][1]
        deviations = []
        for point, ref in zip(refined["points"], reference, strict=True):
            y = point.get("cv_position_y_ratio")
            deviations.append({"category": ref["category"], "series": ref["series"], "reference_y": ref["y"],
                               "detected_y": None if y is None else y*h,
                               "error": None if y is None else abs(y*h-ref["y"])})
        errors = [pt["error"] for pt in deviations if pt["error"] is not None]
        result["cv_benchmark"] = {"found": len(errors), "total": len(reference),
                                  "mean": fmean(errors) if errors else None, "median": median(errors) if errors else None,
                                  "max": max(errors, default=None), "points": deviations}
        annotation = EXAMPLE / "bar_top_reference.json" if folder.name == "623428_fig2_C" else folder / "chart.json"
        axes = read_json(annotation)["ticks"]
        refs = {(r["category"], r["series"]): r for r in reference}
        for row in result["comparison"]:
            if row["comparison_status"] not in {"matched", "different"}:
                continue
            ref = refs[row["category"], row["series"]]
            scale = bar_tolerance.linear_scale(axes[ref["axis"]])
            reference_value = scale[0]*ref["y"] + scale[1]
            delta = abs(reference_value - row["value"])
            limit = bar_tolerance.tolerance(row["value"], "estimated", scale)["absolute_limit"]
            row["reference_chart_value"] = reference_value
            row["reference_difference_px"] = delta/abs(scale[0])
            if abs(delta-limit) <= abs(scale[0]):
                evidence = "threshold_within_one_pixel"
            elif delta > limit:
                evidence = "image_and_workbook_differ"
            elif row["comparison_status"] == "different":
                evidence = "reading_difference"
            else:
                evidence = "within_tolerance"
            row["reference_check"] = evidence
    return result


def online(image, workbook, name, provider):
    from .vlm_chart_reader import VLMChartReaderError
    result = {}
    try:
        chart, rows = chart_upload._read_structured_image(image.read_bytes(), name, provider, use_cwh=True)
        result = {"chart": chart, "chart_rows": rows, "chart_csv": chart_upload.chart_data_csv(rows)}
        return chart_upload._analyze_workbook(chart, rows, workbook.read_bytes(), provider, None, lambda: None)
    except (VLMChartReaderError, workbook_candidates.WorkbookCandidateError) as exc:
        return {**result, "status": "failed", "stage": "table" if result else "image",
                "error": str(exc), "metric": {"state": "unavailable", "display": "未完成核验"}}


def save_result(folder, result):
    folder.mkdir(parents=True, exist_ok=True)
    for field, name in [("chart_csv", "chart.csv"), ("standard_csv", "table.csv")]:
        if result.get(field) is not None:
            (folder / name).write_text(result[field], encoding="utf-8-sig", newline="")
    details = result.get("comparison", [])
    columns = ("category", "series", "source_category", "source_series", "source_sheet", "source_cell",
               "chart_value", "value", "absolute_error", "relative_error", "comparison_status",
               "comparison_reason", "absolute_limit", "pixel_floor", "value_per_px",
               "reference_chart_value", "reference_difference_px", "reference_check")
    with (folder / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in details:
            writer.writerow({**row, **(row.get("tolerance") or {})})
    report = {k: v for k, v in result.items() if k not in {"chart_snapshot", "chart_csv", "standard_csv"}}
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"status": result["status"], "metric": result["metric"], "counts": dict(Counter(
        r["comparison_status"] for r in details)), "cv": {k: v for k, v in result.get("cv_benchmark", {}).items()
                                                       if k != "points"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--online", action="store_true")
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--image", type=Path)
    parser.add_argument("--workbook", type=Path)
    parser.add_argument("--provider")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if (args.image or args.workbook) and (not args.online or not args.image or not args.workbook or args.case):
        parser.error("custom inputs require --online --image FILE --workbook FILE")
    label = "offline" if args.offline else "online"
    root = args.output or config.REPO_ROOT / "outputs" / "bar-benchmark" / label
    if args.online:
        root = root / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    root.mkdir(parents=True, exist_ok=True)
    if args.online:
        from . import db
        from run_local import load_model_key
        db.init_db()
        load_model_key()
    summary = {}
    for name in ([args.image.stem] if args.image else args.case or CASES):
        folder = SAMPLES / name
        if args.offline:
            result = offline(folder)
        else:
            image = args.image or folder / "panel.png"
            workbook = args.workbook or next(folder.glob("*.xlsx"))
            result = online(image, workbook, name, args.provider)
        summary[name] = save_result(root / name, result)
        print(name, result["status"], result["metric"]["display"])
    (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(root)
    if any(item["status"] != "ready" for item in summary.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
