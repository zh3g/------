"""按确认的工作表、列和过滤条件聚合 Excel，生成可追溯的标准 CSV。"""
import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description="按 JSON 规则聚合 Excel 数据")
    parser.add_argument("--source", type=Path,
                        default=HERE.parent / "1用户输入" / "617125_file31.xlsx")
    parser.add_argument("--rules", type=Path, default=HERE / "AI源表提取位置.json")
    parser.add_argument("--output", type=Path, default=HERE / "标准源表.csv")
    args = parser.parse_args()
    rules = json.loads(args.rules.read_text(encoding="utf-8-sig"))
    charts = rules.get("charts")
    if not isinstance(charts, list) or not charts:
        raise ValueError("规则需要包含非空的 charts 列表")

    rows = []
    book = load_workbook(args.source, read_only=True, data_only=True)
    try:
        for chart in charts:
            sheet = book[chart["sheet"]]
            pw_col = column_index_from_string(chart["pathway_column"])
            ev_col = column_index_from_string(chart["evidence_column"])
            separator = chart.get("pathway_separator", ",")
            require_evidence = chart.get("evidence_required", False)

            pathway_count = Counter()
            for r in sheet.iter_rows(min_row=chart["header_row"] + 1, values_only=True):
                if require_evidence and r[ev_col - 1] != "Y":
                    continue
                value = r[pw_col - 1]
                if not value:
                    continue
                for item in str(value).split(separator):
                    item = item.strip()
                    if item:
                        pathway_count[item] += 1

            total = len(pathway_count)
            bucket_count = Counter()
            for n in pathway_count.values():
                for bucket in chart["buckets"]:
                    lo = bucket["min"]
                    hi = bucket["max"]
                    if n >= lo and (hi is None or n <= hi):
                        bucket_count[bucket["label"]] += 1
                        break

            for bucket in chart["buckets"]:
                label = bucket["label"]
                count = bucket_count.get(label, 0)
                pct = round(count * 100 / total, 2) if total else 0.0
                rows.append({
                    "子图": chart["panel"], "图表类型": chart["chart_type"], "类别": label,
                    "数值名称": chart["value_name"], "数值": pct, "单位": chart["value_unit"],
                    "计数": count, "来源": "Excel 原单元格聚合",
                    "来源工作表": sheet.title, "参与聚合通路数": total,
                })
    finally:
        book.close()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    fields = ["子图", "图表类型", "类别", "数值名称", "数值", "单位", "计数",
              "来源", "来源工作表", "参与聚合通路数"]
    with args.output.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    print(f"已生成：{args.output.resolve()}，共 {len(rows)} 条")


if __name__ == "__main__":
    main()
