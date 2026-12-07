"""按确认的工作表、列和行提取原始数据，生成可追溯的标准 CSV。"""
import argparse
import csv
import json
import math
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

HERE = Path(__file__).resolve().parent
FIELDS = ["子图", "图表类型", "类别", "系列", "数值名称", "数值", "单位", "气泡大小", "来源", "来源工作表", "类别单元格", "数值单元格", "大小单元格"]


def main():
    parser = argparse.ArgumentParser(description="按 JSON 指定的工作表和行提取 Excel 数据")
    parser.add_argument("--source", type=Path, default=HERE.parent / "1用户输入" / "589460_file07.xlsx")
    parser.add_argument("--rules", type=Path, default=HERE / "AI源表提取位置_模拟.json")
    parser.add_argument("--output", type=Path, default=HERE / "标准源表_模拟.csv")
    args = parser.parse_args()
    rules = json.loads(args.rules.read_text(encoding="utf-8-sig"))
    charts = rules.get("charts")
    if not isinstance(charts, list) or not charts:
        raise ValueError("规则需要包含非空的 charts 列表")
    book = load_workbook(args.source, read_only=True, data_only=True)
    rows = []
    try:
        for chart in charts:
            sheet = book[chart["sheet"]]
            category_col = chart["category_column"].upper()
            value_col = chart["value_column"].upper()
            size_col = chart.get("size_column", "").upper()
            for col in (category_col, value_col, *([size_col] if size_col else [])):
                column_index_from_string(col)
            selected = chart.get("rows")
            if not isinstance(selected, list) or not selected:
                raise ValueError(f"{sheet.title} 缺少需要提取的行")
            seen = set()
            for item in selected:
                row = item["row"]
                if isinstance(row, bool) or not isinstance(row, int) or row <= chart.get("header_row", 0) or row > sheet.max_row or row in seen:
                    raise ValueError(f"{sheet.title} 行号无效或重复：{row}")
                seen.add(row)
                category_cell, value_cell = f"{category_col}{row}", f"{value_col}{row}"
                category, value = sheet[category_cell].value, sheet[value_cell].value
                if category != item.get("category"):
                    raise ValueError(f"{sheet.title}!{category_cell} 与规则类别不一致，请核对源表")
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError(f"{sheet.title}!{value_cell} 无可读取的数值，可能为空或公式未缓存")
                size_cell = f"{size_col}{row}" if size_col else ""
                size = sheet[size_cell].value if size_cell else None
                if size is not None and (isinstance(size, bool) or not isinstance(size, (int, float)) or not math.isfinite(size)):
                    raise ValueError(f"{sheet.title}!{size_cell} 不是有效数值")
                rows.append({"子图": chart["panel"], "图表类型": chart.get("chart_type", ""), "类别": category,
                             "系列": "", "数值名称": chart.get("value_name", ""), "数值": value,
                             "单位": chart.get("value_unit") or "", "气泡大小": size, "来源": "Excel 原单元格",
                             "来源工作表": sheet.title, "类别单元格": category_cell, "数值单元格": value_cell,
                             "大小单元格": size_cell})
    finally:
        book.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"已生成：{args.output.resolve()}，共 {len(rows)} 条")


if __name__ == "__main__":
    main()
