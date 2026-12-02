"""Command-line entrypoint for ChartAudit v2."""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from .chart_reader import CHART_CSV_COLUMNS, read_chart_with_vlm
from .config import DEFAULT_BASE_URL, DEFAULT_MODEL, load_ai_config, mask_secret, save_env_local
from .dataset_extract import extract_dataset_samples
from .enhance import VALID_PRESETS, enhance_batch, enhance_image
from .evaluator import evaluate_csvs
from .xlsx_normalizer import STANDARD_CSV_COLUMNS, infer_xlsx_schema_with_ai


def _add_ai_override_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--api-key", default=None, help="覆盖 API Key（优先于环境变量）")
    parser.add_argument("--base-url", default=None, help="覆盖 OpenAI 兼容接口地址")
    parser.add_argument("--model", default=None, help="覆盖模型名称")


def _ai_overrides(args: argparse.Namespace) -> dict[str, str | None]:
    return {
        "api_key": getattr(args, "api_key", None),
        "base_url": getattr(args, "base_url", None),
        "model": getattr(args, "model", None),
    }


def _cmd_extract_samples(args: argparse.Namespace) -> int:
    res = extract_dataset_samples(
        zip_path=args.zip,
        out_dir=args.out,
        count=args.count,
        paper_ids=args.paper_id,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_enhance(args: argparse.Namespace) -> int:
    src = Path(args.input)
    if src.is_dir():
        _reject_batch_pdf(args)
        res = enhance_batch(src, args.out, preset=args.preset)
    else:
        res = enhance_image(src, args.out, preset=args.preset, **_pdf_source(args))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_read_chart(args: argparse.Namespace) -> int:
    cfg = None if args.from_json else load_ai_config("vlm", _ai_overrides(args))
    res = read_chart_with_vlm(
        args.image,
        args.out,
        panel_id=args.panel_id,
        ai_config=cfg,
        from_json=args.from_json,
        use_cv_refine=not args.no_cv_refine,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def build_value_free_chart_hint(chart_json_or_path: dict[str, Any] | str | Path) -> str:
    """Build a strictly value-free structural hint from chart reading JSON.

    Exposes ONLY structural metadata (panel_id, chart_type, title, axis labels,
    unit, categories, series). Never includes points, numeric values, or ratios.
    """
    if isinstance(chart_json_or_path, (str, Path)):
        data = json.loads(Path(chart_json_or_path).read_text(encoding="utf-8"))
    else:
        data = dict(chart_json_or_path)

    parts: list[str] = []
    panel = str(data.get("panel_id") or "").strip()
    title = str(data.get("title") or "").strip()
    ctype = str(data.get("chart_type") or "").strip()
    x_label = str(data.get("x_label") or "").strip()
    y_label = str(data.get("y_label") or "").strip()
    y_unit = str(data.get("y_unit") or "").strip()
    categories = [str(c).strip() for c in (data.get("categories") or []) if str(c).strip()]
    series = [str(s).strip() for s in (data.get("series") or []) if str(s).strip()]

    if panel:
        parts.append(f"子图编号={panel}")
    if title:
        parts.append(f"图标题={title}")
    if ctype:
        parts.append(f"图型={ctype}")
    if x_label:
        parts.append(f"横轴标签={x_label}")
    if y_label or y_unit:
        parts.append(f"纵轴/单位={y_label} ({y_unit})".strip())
    if categories:
        parts.append(f"图表横轴类别(categories)={categories}")
    if series:
        parts.append(f"图表图例系列(series)={series}")
    return "；".join(parts)


def _cmd_normalize_xlsx(args: argparse.Namespace) -> int:
    cfg = None if (args.preview_only or args.from_json) else load_ai_config("llm", _ai_overrides(args))
    res = infer_xlsx_schema_with_ai(
        args.xlsx,
        args.out,
        hint=args.hint,
        ai_config=cfg,
        from_json=args.from_json,
        candidate_index=args.candidate_index,
        preview_only=args.preview_only,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def _cmd_evaluate(args: argparse.Namespace) -> int:
    res = evaluate_csvs(
        args.chart_csv,
        args.standard_csv,
        args.out,
        rel_tol=args.rel_tol,
        abs_tol=args.abs_tol,
        large_diff_rel=args.large_diff_rel,
        large_diff_abs=args.large_diff_abs,
    )
    compact = {
        "counts": res["counts"],
        "metrics": res["metrics"],
        "comparison_csv": res["comparison_csv"],
        "report_json": res["report_json"],
        "report_md": res["report_md"],
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    return 0


def _merge_panel_csvs(panel_csv_paths: list[Path], out_csv: Path) -> Path:
    merged_rows: list[dict[str, str]] = []
    for p in panel_csv_paths:
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                merged_rows.append({col: str(row.get(col, "")).strip() for col in CHART_CSV_COLUMNS})
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CHART_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(merged_rows)
    return out_csv


def _cmd_run(args: argparse.Namespace) -> int:
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    summary_path = out_root / "run_summary.json"
    _publish_summary(summary_path, {"ok": False, "status": "running"})
    try:
        result = _run_pipeline(args, out_root)
    except Exception as exc:
        _publish_summary(summary_path, {"ok": False, "status": "failed", "error": str(exc)})
        raise
    result["status"] = "completed" if result["ok"] else "failed"
    _publish_summary(summary_path, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def _publish_summary(path: Path, result: dict[str, Any]) -> None:
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            json.dump(result, file, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _run_pipeline(args: argparse.Namespace, out_root: Path) -> dict[str, Any]:
    img_input = Path(args.image)

    # Step 4: Enhance image or directory of cropped panels
    enhance_dir = out_root / "enhance"
    read_dir = out_root / "chart_read"
    read_dir.mkdir(parents=True, exist_ok=True)

    vlm_cfg = None if args.chart_json else load_ai_config("vlm", _ai_overrides(args))

    if img_input.is_dir():
        _reject_batch_pdf(args)
        enh_res = enhance_batch(img_input, enhance_dir, preset=args.preset)
        items = enh_res["items"]
        replay = Path(args.chart_json) if args.chart_json else None
        if replay and len(items) > 1 and not replay.is_dir():
            raise ValueError("多张子图回放需要 JSON 目录，每张图对应 <子图编号>.json")
        panel_csvs = []
        panel_results = []
        panel_reads = []
        for item in items:
            pid = item["panel_id"]
            replay_file = replay / f"{pid}.json" if replay and replay.is_dir() else replay
            result = read_chart_with_vlm(
                item["enhanced_path"], read_dir / pid, panel_id=pid, ai_config=vlm_cfg,
                from_json=replay_file, use_cv_refine=not args.no_cv_refine,
            )
            if not result.get("ok"):
                return {"stage": "read-chart", "panel_id": pid, **result}
            panel_results.append(result)
            panel_csvs.append(Path(result["csv_path"]))
            panel_reads.append((pid, result))
        chart_csv_path = _merge_panel_csvs(panel_csvs, read_dir / "chart_data.csv")
        read_res = {"ok": True, "panels": panel_results, "csv_path": str(chart_csv_path)}
    else:
        enh_res = enhance_image(img_input, enhance_dir, preset=args.preset, **_pdf_source(args))
        read_res = read_chart_with_vlm(
            enh_res["enhanced_path"],
            read_dir,
            panel_id=args.panel_id or (None if args.chart_json else img_input.stem),
            ai_config=vlm_cfg,
            from_json=args.chart_json,
            use_cv_refine=not args.no_cv_refine,
        )
        if not read_res.get("ok"):
            return {"stage": "read-chart", **read_res}
        chart_csv_path = Path(read_res["csv_path"])
        panel_reads = [(read_res["panel_id"], read_res)]

    # Step 6: Prepare standard CSV (from XLSX or external CSV)
    standard_csv_path: Path | None = None
    xlsx_res: dict[str, Any] | None = None
    if args.standard_csv:
        standard_csv_path = Path(args.standard_csv).resolve()
    elif args.xlsx:
        xlsx_dir = out_root / "xlsx_norm"
        llm_cfg = None if args.xlsx_json else load_ai_config("llm", _ai_overrides(args))
        schema_input = Path(args.xlsx_json) if args.xlsx_json else None
        if schema_input and len(panel_reads) > 1 and not schema_input.is_dir():
            raise ValueError("多张子图需要各自的 XLSX 映射文件，或直接传入带子图编号的标准 CSV")
        normalized = []
        for pid, reading in panel_reads:
            schema_path = schema_input / f"{pid}.json" if schema_input and schema_input.is_dir() else schema_input
            hint = build_value_free_chart_hint(reading["json_path"])
            with Path(reading["csv_path"]).open(encoding="utf-8-sig", newline="") as chart_file:
                expected = {(row["category"], row["series"]) for row in csv.DictReader(chart_file) if row["category"]}
            result = infer_xlsx_schema_with_ai(
                args.xlsx, xlsx_dir / pid if img_input.is_dir() else xlsx_dir,
                hint="；".join(p for p in (hint, args.hint) if p),
                ai_config=llm_cfg, from_json=schema_path,
                candidate_index=args.candidate_index, expected_points=expected, panel_id=pid,
            )
            if not result.get("ok"):
                return {"stage": "normalize-xlsx", **result}
            normalized.append((pid, result))
        if img_input.is_dir():
            standard_csv_path = xlsx_dir / "standard_data.csv"
            with standard_csv_path.open("w", encoding="utf-8-sig", newline="") as merged:
                writer = csv.DictWriter(merged, fieldnames=STANDARD_CSV_COLUMNS)
                writer.writeheader()
                for pid, result in normalized:
                    with Path(result["csv_path"]).open(encoding="utf-8-sig", newline="") as source:
                        for row in csv.DictReader(source):
                            row["子图编号"] = pid
                            writer.writerow(row)
            xlsx_res = {"ok": True, "panels": [result for _, result in normalized], "csv_path": str(standard_csv_path)}
        else:
            xlsx_res = normalized[0][1]
            standard_csv_path = Path(xlsx_res["csv_path"])

    # Step 8: Evaluate if standard CSV is available
    eval_res: dict[str, Any] | None = None
    if standard_csv_path is not None:
        eval_dir = out_root / "evaluation"
        eval_res = evaluate_csvs(
            chart_csv_path,
            standard_csv_path,
            eval_dir,
            rel_tol=args.rel_tol,
            abs_tol=args.abs_tol,
            large_diff_rel=args.large_diff_rel,
            large_diff_abs=args.large_diff_abs,
        )

    return {
        "ok": True,
        "out_dir": str(out_root),
        "enhance": enh_res,
        "chart_read": read_res,
        "xlsx_norm": xlsx_res,
        "evaluation": (
            {
                "counts": eval_res["counts"],
                "metrics": eval_res["metrics"],
                "comparison_csv": eval_res["comparison_csv"],
                "report_json": eval_res["report_json"],
                "report_md": eval_res["report_md"],
            }
            if eval_res
            else None
        ),
    }


def _cmd_setup_key(args: argparse.Namespace) -> int:
    print("== ChartAudit v2 保密密钥配置（写入本地 .env.local，已被 .gitignore 忽略）==")
    base_url = input(f"请输入主接口 base_url [默认 {DEFAULT_BASE_URL}]: ").strip() or DEFAULT_BASE_URL
    model = input(f"请输入主模型名称 [默认 {DEFAULT_MODEL}]: ").strip() or DEFAULT_MODEL
    api_key = getpass.getpass("请输入 API Key（输入过程隐藏不回显）: ").strip()

    entries: dict[str, str] = {
        "CHARTAUDIT_BASE_URL": base_url,
        "CHARTAUDIT_MODEL": model,
    }
    if api_key:
        entries["CHARTAUDIT_API_KEY"] = api_key

    sep_vlm = input("是否单独配置视觉读图模型（VLM）接口？(y/N): ").strip().lower()
    if sep_vlm in ("y", "yes"):
        vlm_base = input("请输入 VLM base_url（留空则沿用主接口）: ").strip()
        vlm_model = input("请输入 VLM 模型名称（例如 deepseek-flash）: ").strip()
        vlm_key = getpass.getpass("请输入 VLM API Key（输入过程隐藏不回显，留空则沿用主 Key）: ").strip()
        if vlm_base:
            entries["CHARTAUDIT_VLM_BASE_URL"] = vlm_base
        if vlm_model:
            entries["CHARTAUDIT_VLM_MODEL"] = vlm_model
        if vlm_key:
            entries["CHARTAUDIT_VLM_API_KEY"] = vlm_key

    saved_path = save_env_local(entries, env_file=args.env_file)
    llm_cfg = load_ai_config("llm", env_file=saved_path)
    vlm_cfg = load_ai_config("vlm", env_file=saved_path)
    out = {
        "saved_path": str(saved_path),
        "status": "已保存（已脱敏）",
        "llm": {
            "base_url": llm_cfg.base_url,
            "model": llm_cfg.model,
            "has_key": bool(llm_cfg.api_key),
            "masked_key": mask_secret(llm_cfg.api_key),
        },
        "vlm": {
            "base_url": vlm_cfg.base_url,
            "model": vlm_cfg.model,
            "has_key": bool(vlm_cfg.api_key),
            "masked_key": mask_secret(vlm_cfg.api_key),
        },
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_check_config(args: argparse.Namespace) -> int:
    llm_cfg = load_ai_config("llm", env_file=args.env_file)
    vlm_cfg = load_ai_config("vlm", env_file=args.env_file)
    out = {
        "llm": {
            "base_url": llm_cfg.base_url,
            "model": llm_cfg.model,
            "has_key": bool(llm_cfg.api_key),
            "masked_key": mask_secret(llm_cfg.api_key),
        },
        "vlm": {
            "base_url": vlm_cfg.base_url,
            "model": vlm_cfg.model,
            "has_key": bool(vlm_cfg.api_key),
            "masked_key": mask_secret(vlm_cfg.api_key),
        },
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _add_pdf_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source-pdf", help="重新渲染裁图对应的源 PDF")
    parser.add_argument("--pdf-page", type=int, help="PDF 页码，从 1 开始")
    parser.add_argument("--pdf-box", type=float, nargs=4, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="页面比例坐标，左上为原点")


def _pdf_source(args: argparse.Namespace) -> dict:
    return {"source_pdf": args.source_pdf, "pdf_page": args.pdf_page, "pdf_box": args.pdf_box}


def _reject_batch_pdf(args: argparse.Namespace) -> None:
    if any(v is not None for v in _pdf_source(args).values()):
        raise ValueError("PDF 裁剪框对应单张图片，请逐张传入")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m chartaudit_v2",
        description="ChartAudit v2 CLI：子图增强 -> VLM 读图转 CSV -> AI 整理 XLSX -> 双 CSV 准确率核验",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup-key", help="交互式保密录入 API Key 并写入本地 .env.local")
    p_setup.add_argument("--env-file", default=None, help="可选自定义环境文件路径（默认 .env.local）")
    p_setup.set_defaults(func=_cmd_setup_key)

    p_chk = sub.add_parser("check-config", help="脱敏检查当前加载的 LLM / VLM 配置与 Key 状态")
    p_chk.add_argument("--env-file", default=None, help="可选自定义环境文件路径（默认 .env.local）")
    p_chk.set_defaults(func=_cmd_check_config)

    p_ext = sub.add_parser("extract-samples", help="从 数据集.zip 提取真实 PNG + XLSX 测试样本")
    p_ext.add_argument("--zip", default="数据集.zip", help="数据集压缩包路径")
    p_ext.add_argument("--out", default="outputs/test_samples", help="输出目录")
    p_ext.add_argument("--count", type=int, default=3, help="提取配对数量")
    p_ext.add_argument("--paper-id", action="append", default=None, help="指定提取的论文 ID（可多次传入）")
    p_ext.set_defaults(func=_cmd_extract_samples)

    p_enh = sub.add_parser("enhance", help="步骤 4：CPU 轻量增强子图并保留原图")
    p_enh.add_argument("input", help="输入图片或包含多张子图的目录")
    p_enh.add_argument("--out", required=True, help="输出目录")
    p_enh.add_argument("--preset", choices=VALID_PRESETS, default="auto", help="增强预设")
    p_enh.set_defaults(func=_cmd_enhance)
    _add_pdf_args(p_enh)

    p_read = sub.add_parser("read-chart", help="步骤 5：VLM 读图输出 JSON，Python 转 chart_data.csv")
    p_read.add_argument("image", help="输入图表图片（建议使用增强后的图片）")
    p_read.add_argument("--out", required=True, help="输出目录")
    p_read.add_argument("--panel-id", default=None, help="子图编号")
    p_read.add_argument("--from-json", default=None, help="离线回放已有 chart_reading.json")
    p_read.add_argument("--no-cv-refine", action="store_true", help="关闭 OpenCV 刻度与柱顶像素精修")
    _add_ai_override_args(p_read)
    p_read.set_defaults(func=_cmd_read_chart)

    p_xlsx = sub.add_parser("normalize-xlsx", help="步骤 6：AI 识别 XLSX 结构 JSON，Python 生成 standard_data.csv")
    p_xlsx.add_argument("xlsx", help="原始 XLSX 文件路径")
    p_xlsx.add_argument("--out", required=True, help="输出目录")
    p_xlsx.add_argument("--preview-only", action="store_true", help="仅生成结构预览文本，不调用 AI")
    p_xlsx.add_argument("--from-json", default=None, help="离线回放已有 xlsx_schema.json")
    p_xlsx.add_argument("--candidate-index", type=int, default=None, help="指定选用的候选表索引")
    p_xlsx.add_argument("--hint", default=None, help="来自图表侧的提示信息（如标题/类别/单位）")
    _add_ai_override_args(p_xlsx)
    p_xlsx.set_defaults(func=_cmd_normalize_xlsx)

    p_eval = sub.add_parser("evaluate", help="步骤 8：对齐读图 CSV 与标准 CSV，计算准确率并标出相差大项")
    p_eval.add_argument("--chart-csv", required=True, help="读图生成的 chart_data.csv")
    p_eval.add_argument("--standard-csv", required=True, help="标准数据 CSV（本工具或队友输出）")
    p_eval.add_argument("--out", required=True, help="输出目录")
    p_eval.add_argument("--rel-tol", type=float, default=0.05, help="一致判定相对误差阈值（默认 0.05）")
    p_eval.add_argument("--abs-tol", type=float, default=0.05, help="近零值绝对误差阈值（默认 0.05）")
    p_eval.add_argument("--large-diff-rel", type=float, default=0.10, help="相差大相对误差阈值（默认 0.10）")
    p_eval.add_argument("--large-diff-abs", type=float, default=0.10, help="相差大绝对误差阈值（默认 0.10）")
    p_eval.set_defaults(func=_cmd_evaluate)

    p_run = sub.add_parser("run", help="串联执行：图像增强 -> 读图转 CSV -> XLSX 整理 -> 准确率评估")
    p_run.add_argument("--image", required=True, help="单张图表或子图目录")
    p_run.add_argument("--out", required=True, help="输出目录")
    p_run.add_argument("--xlsx", default=None, help="原始 XLSX 文件路径")
    p_run.add_argument("--standard-csv", default=None, help="直接提供已整理好的标准 CSV（跳过 XLSX 整理）")
    p_run.add_argument("--preset", choices=VALID_PRESETS, default="auto", help="图像增强预设")
    p_run.add_argument("--panel-id", default=None, help="子图编号")
    p_run.add_argument("--hint", default=None, help="XLSX 整理提示")
    p_run.add_argument("--candidate-index", type=int, default=None, help="指定 XLSX 候选表索引")
    p_run.add_argument("--chart-json", default=None, help="离线提供 chart_reading.json（跳过 VLM）")
    p_run.add_argument("--xlsx-json", default=None, help="离线提供 xlsx_schema.json（跳过 LLM）")
    p_run.add_argument("--no-cv-refine", action="store_true", help="关闭 OpenCV 刻度与柱顶像素精修")
    p_run.add_argument("--rel-tol", type=float, default=0.05)
    p_run.add_argument("--abs-tol", type=float, default=0.05)
    p_run.add_argument("--large-diff-rel", type=float, default=0.10)
    p_run.add_argument("--large-diff-abs", type=float, default=0.10)
    _add_ai_override_args(p_run)
    p_run.set_defaults(func=_cmd_run)
    _add_pdf_args(p_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, ValueError, IndexError, ImportError) as exc:
        print(json.dumps({"ok": False, "stage": args.command, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
