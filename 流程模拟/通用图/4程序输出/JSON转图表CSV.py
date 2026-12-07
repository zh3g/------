"""把 AI 给出的图表数据 JSON 转成一份 CSV；默认读写本脚本所在目录。"""
import argparse
import csv
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description="将图表数据 JSON 转成 CSV")
    parser.add_argument("--input", type=Path, default=HERE / "AI读图结果_模拟.json")
    parser.add_argument("--output", type=Path, default=HERE / "图表数据_模拟.csv")
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    charts = data.get("charts")
    if not isinstance(charts, list) or not charts:
        raise ValueError("JSON 需要包含非空的 charts 列表")
    rows = []
    for chart in charts:
        if not isinstance(chart.get("points"), list):
            raise ValueError("每张图需要 points 列表")
        for point in chart["points"]:
            value = point.get("value")
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                raise ValueError("value 必须是有效数值或 null")
            rows.append({
                "子图": chart.get("panel", ""), "图表类型": chart.get("chart_type", ""),
                "类别": point.get("category", ""), "系列": point.get("series") or "",
                "数值名称": chart.get("value_name", ""), "数值": value,
                "单位": chart.get("value_unit") or "", "气泡大小": point.get("bubble_size"),
                "来源": chart.get("value_source", ""),
            })
    args.output.parent.mkdir(parents=True, exist_ok=True)
    columns = ["子图", "图表类型", "类别", "系列", "数值名称", "数值", "单位", "气泡大小", "来源"]
    with args.output.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    print(f"已生成：{args.output.resolve()}，共 {len(rows)} 条数据")


if __name__ == "__main__":
    main()
