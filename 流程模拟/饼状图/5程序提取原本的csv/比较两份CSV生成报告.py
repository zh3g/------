"""比较图读 CSV 与标准 CSV，输出明细和可离线打开的 HTML。"""
import argparse
import csv
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEYS = ("子图", "类别")


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {*KEYS, "数值"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError(f"{path} 缺少字段：{required}")
        rows = {}
        for line, row in enumerate(reader, 2):
            key = tuple((row.get(k) or "").strip() for k in KEYS)
            if not key[0] or not key[1] or key in rows:
                raise ValueError(f"{path} 第 {line} 行子图或类别为空，或者出现重复键：{key}")
            rows[key] = row
        return rows


def number(text):
    try:
        value = Decimal(text)
        return value if value.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def main():
    parser = argparse.ArgumentParser(description="按子图和类别比较两份 CSV")
    parser.add_argument("--chart", type=Path,
                        default=HERE.parent / "4程序输出" / "图表数据.csv")
    parser.add_argument("--standard", type=Path, default=HERE / "标准源表.csv")
    parser.add_argument("--tolerance", type=Decimal, default=Decimal("1.0"),
                        help="占比允许的绝对误差（百分点）")
    parser.add_argument("--output", type=Path, default=HERE / "比较结果.html")
    parser.add_argument("--details", type=Path, default=HERE / "比较明细.csv")
    args = parser.parse_args()
    if not args.tolerance.is_finite() or args.tolerance < 0:
        raise ValueError("允许误差必须是非负有限数")
    chart, standard = read_csv(args.chart), read_csv(args.standard)
    if not standard:
        raise ValueError("标准表为空，无法计算")

    results = []
    for key in list(standard) + [key for key in chart if key not in standard]:
        a, b = chart.get(key), standard.get(key)
        av = number(a.get("数值")) if a else None
        bv = number(b.get("数值")) if b else None
        difference = abs(av - bv) if av is not None and bv is not None else None
        same_metric = bool(a and b and (a.get("数值名称") or "").strip() == (b.get("数值名称") or "").strip()
                           and (a.get("单位") or "").strip() == (b.get("单位") or "").strip())
        if not a:
            status = "漏读"
        elif not b:
            status = "多读"
        elif difference is None or not same_metric:
            status = "待核对"
        elif difference <= args.tolerance:
            status = "符合"
        else:
            status = "差异"
        results.append({
            "子图": key[0], "类别": key[1],
            "图读值": str(av) if av is not None else "",
            "源表值": str(bv) if bv is not None else "",
            "绝对误差": str(difference) if difference is not None else "",
            "图读计数": (a.get("计数") if a else ""),
            "源表计数": (b.get("计数") if b else ""),
            "结果": status,
            "来源工作表": b.get("来源工作表", "") if b else "",
        })

    fields = list(results[0])
    args.details.parent.mkdir(parents=True, exist_ok=True)
    with args.details.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(results)

    correct = sum(r["结果"] == "符合" for r in results)
    extra = sum(r["结果"] == "多读" for r in results)
    rate = Decimal(correct) * 100 / len(standard)
    labels = {"符合": "ok", "差异": "bad", "漏读": "bad", "多读": "extra", "待核对": "review"}

    def esc(s):
        return escape(str(s))

    def fmt(s):
        n = number(s)
        return format(n, ".4f") if n is not None else "—"

    body = []
    for r in results:
        cells = [r["子图"], r["类别"], fmt(r["图读值"]), r["图读计数"] or "—",
                 fmt(r["源表值"]), r["源表计数"] or "—", fmt(r["绝对误差"]), r["结果"],
                 r["来源工作表"] or "—"]
        body.append('<tr class="' + labels[r["结果"]] + '">'
                    + ''.join('<td>' + esc(c) + '</td>' for c in cells) + '</tr>')

    template = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>图表与源表比较结果</title><style>
body{font:16px/1.6 system-ui,"Microsoft YaHei",sans-serif;background:#f3f6fb;color:#17243b;margin:0}.wrap{max-width:1200px;margin:32px auto;padding:0 20px}h1{margin-bottom:4px}section{background:white;border:1px solid #dce4ef;border-radius:12px;padding:22px;margin:16px 0}.warning{background:#fff7e7;border-color:#efd49b}.score{font-size:36px;font-weight:700;color:#1459af}.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;white-space:nowrap}th,td{text-align:left;padding:10px;border-bottom:1px solid #e5eaf2}th{background:#f4f7fb}.ok td:nth-child(8){color:#13804a;font-weight:700}.bad td:nth-child(8){color:#c32929;font-weight:700}.extra td:nth-child(8){color:#2059b7;font-weight:700}.review td:nth-child(8){color:#a66a00;font-weight:700}small{color:#56657d}
</style></head><body><main class="wrap"><h1>图表与源表比较结果</h1><small>数据来源：模拟图读 CSV 和对应 Excel 聚合的标准 CSV</small><section class="warning"><strong>这是流程演示，不是真实读图准确率。</strong> 图读数据由已看过源表的人工模拟生成，不能作为独立盲测成绩。分母是已选定的标准数据；仅在清单完整、匹配关系和单位经核对后才有意义。</section><section><div>占比允许绝对误差：<strong>__TOLERANCE__</strong> 个百分点</div><div class="score">__RATE__%</div><div>符合 __CORRECT__ 条 / 标准 __TOTAL__ 条；多读 __EXTRA__ 条另计</div><small>结果以未四舍五入的数值计算；表格显示保留四位小数。</small></section><section><h2>逐项比较</h2><div class="scroll"><table><thead><tr><th>子图</th><th>类别</th><th>图读值</th><th>图读计数</th><th>源表值</th><th>源表计数</th><th>绝对误差</th><th>结果</th><th>来源工作表</th></tr></thead><tbody>__ROWS__</tbody></table></div></section></main></body></html>'''
    replacements = {"__TOLERANCE__": esc(args.tolerance), "__RATE__": f"{rate:.1f}",
                    "__CORRECT__": str(correct), "__TOTAL__": str(len(standard)),
                    "__EXTRA__": str(extra), "__ROWS__": ''.join(body)}
    for old, new in replacements.items():
        template = template.replace(old, new)
    args.output.write_text(template, encoding="utf-8")
    print(f"符合 {correct}/{len(standard)} = {rate:.1f}%；多读 {extra} 条")
    print(f"HTML：{args.output.resolve()}")
    print(f"明细 CSV：{args.details.resolve()}")


if __name__ == "__main__":
    main()
