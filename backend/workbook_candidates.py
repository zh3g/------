"""AI-assisted XLSX structure proposals; Python remains the source of truth."""
from __future__ import annotations

import io
import csv
import json
import math
import re
import zipfile
from datetime import date, datetime
from statistics import fmean, median

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string, get_column_letter, range_boundaries
from openpyxl.utils.exceptions import InvalidFileException

from . import ai, bar_tolerance, config, providers
from .csv_candidates import parse_numeric_text

MAX_ROWS = 100_000
MAX_COLS = 128
MAX_SHEET_CELLS = 1_200_000
PREVIEW_ROWS = 60
PREVIEW_TOTAL_ROWS = 120
PREVIEW_COLS = MAX_COLS
PREVIEW_TOTAL_CELLS = 1600
PREVIEW_TEXT_CHARS = 80
OUTPUT_MAX_TOKENS = 1800


class WorkbookCandidateError(ValueError):
    pass


class WorkbookSizeLimitError(WorkbookCandidateError):
    """A valid workbook exceeds the bounds for automatic source extraction."""


class _AggregateBoundsError(WorkbookCandidateError):
    """A structural range conflict which the model can correct from the masked preview."""


class _DuplicateRowKeys(_AggregateBoundsError):
    """The proposed source rows cannot identify individual bars."""


def _stated_gene_counts(text, labels):
    """Parse exact integer counts attached to each labeled gene class in a caption."""
    if not isinstance(text, str) or not 2 <= len(labels) <= 32 or len(text) > 4000:
        return {}
    counts = {}
    for label in labels:
        match = re.fullmatch(r"(.+?)\s+(DEGs?|genes?)", label, re.I)
        if not match:
            return {}
        qualifier, noun = map(re.escape, match.groups())
        pattern = (rf"(?<![\w.,+\-])(\d+)\s+(?:{qualifier}\s+{noun}|"
                   rf"{noun}\s+(?:regulated by\s+)?{qualifier})(?![\w/+-])")
        hits = list(re.finditer(pattern, text, re.I))
        if len(hits) != 1 or re.search(r"(?:[<>~≈]|\b(?:approximately|about|at least|at most|up to|not))\s*$",
                                       text[:hits[0].start()], re.I):
            return {}
        counts[label] = int(hits[0].group(1))
    return counts


def _delimited_fields(text):
    if not isinstance(text, str) or not 2 <= text.count(",") <= 256:
        return []
    try:
        return next(csv.reader([text], strict=True))
    except csv.Error:
        return []


def _display(value):
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value).strip()


def _mask_numeric_text(value):
    """Mask numeric strings without corrupting ordinary Chinese words."""
    text = _display(value)
    cjk_digits = "零〇一二三四五六七八九十百千万亿兆两兩壹贰叁参肆伍陆柒捌玖拾佰仟萬億点點貳參陸"
    cjk_number = r"[正负負]?[" + cjk_digits + r"]+"
    cjk_suffix = r"(?:元整|圆整|圓整|百分比|%|％|个|人|次|组|倍|岁|年|月|日|件|只|元|圆|圓|块|角|分|mg|kg|ml|mL|μg|g|分钟|小时|秒)?"
    if re.fullmatch(r"(?:人民币|百分之)?(?:第)?" + cjk_number + cjk_suffix, text, re.I):
        return "<numeric>"

    def replace(match):
        return "<numeric>%" if match.group(0).endswith("%") else "<numeric>"
    text = re.sub(r"[+-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?%?",
                  replace, text)
    context = re.compile(
        r"((?:n\s*[=:：]\s*|(?:样本数|数量|剂量|浓度|编号|组别|值为|约|共|达到|第)\s*))"
        r"(" + cjk_number + r")(" + cjk_suffix + r")")
    text = context.sub(lambda match: match.group(1) + "<numeric>" + match.group(3), text)
    return text[:PREVIEW_TEXT_CHARS]


def _is_title_or_summary(value):
    text = _display(value).strip()
    if not text:
        return False
    if re.match(r"^(?:figure|fig|table|chart|panel)(?:\.|\s|[:：_-]|[0-9])", text, re.I):
        return True
    if re.match(r"^(?:图|表)\s*(?:[0-9A-Za-z一二三四五六七八九十]+)?(?:\s|[:：.、]|$)", text):
        return True
    return text.casefold().strip(" :：") in {
        "total", "subtotal", "summary", "mean", "average", "avg",
        "总计", "合计", "小计", "平均", "摘要", "汇总", "备注", "注释", "说明"
    }


def _open_pair(blob):
    if not blob:
        raise WorkbookCandidateError("请上传 XLSX 工作簿")
    try:
        if not zipfile.is_zipfile(io.BytesIO(blob)):
            raise WorkbookCandidateError("工作簿文件损坏或不是有效的 XLSX，请重新导出后上传")
        formulas = load_workbook(io.BytesIO(blob), read_only=True, data_only=False)
        values = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
        if formulas.sheetnames != values.sheetnames:
            formulas.close()
            values.close()
            raise WorkbookCandidateError("工作簿结构读取不一致，请另存为标准 XLSX 后重试")
        return formulas, values
    except WorkbookCandidateError:
        raise
    except (InvalidFileException, zipfile.BadZipFile, OSError, ValueError, KeyError) as exc:
        raise WorkbookCandidateError("工作簿损坏或格式不支持，请上传未加密的 XLSX 文件") from exc


def sheet_dimensions(sheet):
    """Handle read-only worksheets whose XML omits dimensions, including empty sheets."""
    if sheet.max_row is not None and sheet.max_column is not None:
        return sheet.max_row, sheet.max_column
    rows = cols = 0
    for rows, values in enumerate(sheet.iter_rows(values_only=True), 1):
        cols = max(cols, len(values))
    return rows, cols


def inspect_workbook(blob, chart_labels=None, *, bar_labels=None, facet_labels=None, facet_axis=None,
                     bar_keys=None, bar_title=None):
    """Return safe structure context under per-sheet and workbook-wide budgets."""
    formulas, values = _open_pair(blob)
    sheets, previews = [], []
    target_labels = {_display(label).casefold() for label in (chart_labels or []) if _display(label)}
    # A numeric treatment label printed on the chart can identify a header.
    # Restore only the complete chart phrase, never unobserved sheet values.
    chart_phrases = [x for x in (bar_labels or ()) if isinstance(x, str)
                     and re.search(r"[a-zA-Z]", x) and re.search(r"\d", x)]
    phrase_pattern = (re.compile(r"(?<![\w.+-])(?:" + "|".join(re.escape(x) for x in
                                 sorted(chart_phrases, key=len, reverse=True)) + r")(?![\w.+/-])", re.I)
                      if chart_phrases else None)
    try:
        for fs, vs in zip(formulas.worksheets, values.worksheets):
            rows, cols = sheet_dimensions(fs)
            row_limit, col_limit = (MAX_ROWS, MAX_COLS) if bar_labels is not None else (20_000, 60)
            if rows > row_limit or cols > col_limit or rows * cols > MAX_SHEET_CELLS:
                limit_reason = (f"工作表“{fs.title}”超过处理范围（{rows} 行 × {cols} 列；"
                                f"最多 {row_limit} 行、{col_limit} 列、{MAX_SHEET_CELLS} 个单元格）")
                if bar_labels is None:
                    raise WorkbookSizeLimitError(limit_reason)
                # Keep the sheet in the inventory so AI can report an unavailable
                # source. Never offer a truncated sheet as a complete data range.
                sheets.append({"sheet": fs.title, "max_row": rows, "max_column": cols,
                               "preview": [], "unavailable_reason": limit_reason})
                previews.append([])
                continue
            first_rows, priority = [], {}
            caption_cells = {}
            record_header, record_locations, duplicate_records = [], {}, set()
            matrix_rows = []
            response_blocks, response_block = [], None
            text_columns, vocabulary, numeric_runs, header_cells = set(), {}, {}, []
            repeated_labels, sample_rows = {}, {}
            visible_labels = set(bar_labels or ())
            caption_labels = sorted(visible_labels - {"", "单系列", "未知"})
            relevant = {}
            previous_two = None
            previous, previous_match = None, False
            for row_number, row in enumerate(
                    fs.iter_rows(min_row=1, max_row=min(rows, MAX_ROWS),
                                 min_col=1, max_col=min(cols, MAX_COLS)), start=1):
                cells, matches = [], False
                numeric_columns = []
                text_cells = []
                for cell in row[:PREVIEW_COLS]:
                    val = cell.value
                    if val is None:
                        continue
                    if isinstance(val, str) and val.startswith("="):
                        shown = "<formula>"
                    elif isinstance(val, (int, float)) and not isinstance(val, bool):
                        shown = "<numeric>"
                    elif isinstance(val, bool):
                        shown = "<boolean>"
                    elif isinstance(val, (datetime, date)):
                        shown = "<date>"
                    else:
                        label = _display(val)
                        if bar_labels is not None and cols == 1:
                            fields = _delimited_fields(label)
                            if row_number == 1 and fields.count("Description") == fields.count("Count") == 1:
                                record_header = fields
                            elif record_header and len(fields) == len(record_header):
                                name = fields[record_header.index("Description")]
                                if name in visible_labels:
                                    if name in record_locations:
                                        duplicate_records.add(name)
                                    record_locations[name] = cell.coordinate
                        if (caption_labels and row_number <= 8 and len(label) >= 20 and
                                _stated_gene_counts(label, caption_labels)):
                            caption_cells[cell.coordinate] = caption_labels
                        shown = _mask_numeric_text(val)
                        if phrase_pattern and "<numeric>" in shown:
                            fragments, offset = [], 0
                            for match in phrase_pattern.finditer(label):
                                fragments.extend((_mask_numeric_text(label[offset:match.start()]), match.group()))
                                offset = match.end()
                            if fragments:
                                fragments.append(_mask_numeric_text(label[offset:]))
                                shown = " ".join(part for part in fragments if part)[:PREVIEW_TEXT_CHARS]
                        if (bar_labels is not None and _number(val) is None
                                and shown != "<numeric>" and
                                (label in visible_labels or (cell.column_letter in text_columns
                                 and re.fullmatch(r"[\w ()+/\-]{1,80}", label)))):
                            shown = label[:PREVIEW_TEXT_CHARS]
                        matches = matches or _display(val).casefold() in target_labels
                    if bar_labels is not None:
                        if shown in ("<formula>", "<numeric>", "<numeric>%"):
                            numeric_columns.append(cell.column_letter)
                        elif isinstance(val, str):
                            text_cells.append((cell, val.strip(), shown))
                    cells.append({"cell": cell.coordinate, "text": shown})
                if (bar_labels is not None and not numeric_columns and len(text_cells) > 1
                        and re.fullmatch(r"(?:fig(?:ure)?\.?\s*)?\d{1,3}[a-z]", text_cells[0][1], re.I)):
                    # Panel identifiers on a header row are structural coordinates.
                    cells[0]["text"] = text_cells[0][1]
                if bar_labels is not None:
                    row_text = {c.column: (label, shown) for c, label, shown in text_cells}
                    for col in numeric_columns:
                        runs = numeric_runs.setdefault(col, [])
                        if runs and runs[-1][1] == row_number-1:
                            runs[-1][1] = row_number
                            key = (col, runs[-1][0])
                            repeated_labels[key] = {i: text for i, text in repeated_labels[key].items()
                                                    if row_text.get(i, (None,))[0] == text}
                        elif len(runs) < 12:
                            runs.append([row_number, row_number])
                            column = column_index_from_string(col)
                            repeated_labels[col, row_number] = {
                                i: label for i, (label, shown) in row_text.items()
                                if abs(i-column) == 1 and (label in visible_labels or
                                    (label == shown and _safe_label(label) and
                                     (get_column_letter(i) in text_columns or re.fullmatch(r"[\w -]{1,32}[+-]", label))))}
                    for cell, label, shown in text_cells:
                        col = cell.column_letter
                        if re.fullmatch(r"n\s*=\s*[0-9]{1,8}", label, re.I):
                            sample_rows.setdefault(col, []).append(row_number)
                        if not numeric_columns and label.casefold() in _LABEL_HEADERS:
                            text_columns.add(col)
                        safe = (label == shown and (label in visible_labels or _safe_label(label)
                                or (col in text_columns and _number(label) is None
                                    and re.fullmatch(r"[\w ()+/\-]{1,80}", label))))
                        if safe and numeric_columns and col in text_columns:
                            terms = vocabulary.setdefault(col, {})
                            if len(terms) < 160:
                                terms.setdefault(label, None)
                        if row_number <= 8 and (label in visible_labels or
                                (safe and (label.casefold() in _HEADER_TERMS
                                           or re.fullmatch(r"[\w -]{1,32}[+-]", label)))):
                            header_cells.append({"cell": cell.coordinate, "text": label})
                if bar_labels is not None:
                    by_col = {re.sub(r"\d+$", "", c["cell"]): c["text"] for c in cells}
                    labels = {v.casefold(): k for k,v in by_col.items()}
                    if {"options", "responses"} <= labels.keys() and previous and len(previous["cells"]) == 1:
                        response_block = {"header_row": row_number, "question": previous["cells"][0]["text"],
                                          "category_col": labels["options"], "value_col": labels["responses"], "options":[]}
                    elif response_block:
                        option = by_col.get(response_block["category_col"], "")
                        count = by_col.get(response_block["value_col"], "")
                        if count not in ("<numeric>", "<formula>") or not option:
                            response_block = None
                        elif option.casefold() == "total":
                            if response_block["options"]:
                                response_blocks.append(dict(response_block, total_row=row_number))
                            response_block = None
                        else:
                            response_block["options"].append(option)
                if not cells:
                    continue
                item = {"row": row_number, "cells": cells}
                if (bar_labels is not None and len(matrix_rows) < 512 and numeric_columns
                        and sum(label in visible_labels for _, label, _ in text_cells) >= 2):
                    matrix_rows.append({"row": row_number, "cells": [c for c in cells
                        if c["text"] in visible_labels or c["text"] in ("<numeric>", "<formula>")]})
                if len(first_rows) < PREVIEW_ROWS:
                    first_rows.append(item)
                starts_block = (previous is not None and len(previous["cells"]) >= 2
                                and not any(c["text"] in {"<numeric>", "<formula>"} for c in previous["cells"])
                                and any(c["text"] in {"<numeric>", "<formula>"} for c in cells))
                if bar_labels is not None and (matches or previous_match):
                    window = [r for r in (previous_two, previous, item) if r]
                    hits = {c["text"].casefold() for r in window for c in r["cells"]} & target_labels
                    score = len(hits)
                    for r in window:
                        old = relevant.get(r["row"])
                        if old is None or score > old[0]:
                            relevant[r["row"]] = (score, r)
                    # Only the strongest PREVIEW_ROWS can enter the preview.
                    # Trim periodically so common labels cannot retain a whole sheet.
                    if len(relevant) >= PREVIEW_ROWS * 2:
                        relevant = dict(sorted(relevant.items(), key=lambda entry: (-entry[1][0], entry[0]))[:PREVIEW_ROWS])
                if (matches or previous_match or starts_block) and len(priority) < PREVIEW_ROWS:
                    if previous is not None:
                        priority.setdefault(previous["row"], previous)
                    priority.setdefault(row_number, item)
                previous_two, previous, previous_match = previous, item, matches
            for item in first_rows:
                if len(priority) >= PREVIEW_ROWS:
                    break
                priority.setdefault(item["row"], item)
            # Keep the source schema when thousands of membership rows match the
            # graph. Filling the entire preview with category hits hides its header.
            ranked = {}
            for item in first_rows:
                names = {c["text"].casefold() for c in item["cells"]}
                if names & {"class", "category", "分类", "类别"} and names & {"gene", "gene id", "基因"}:
                    ranked[item["row"]] = item
            if bar_labels is not None:
                for header, first in zip(first_rows[:8], first_rows[1:9]):
                    texts = [c["text"] for c in header["cells"]]
                    if (len(texts) >= 2 and all(t not in ("<numeric>", "<formula>") for t in texts)
                            and any(c["text"] in ("<numeric>", "<formula>") for c in first["cells"])):
                        ranked.setdefault(header["row"], header)
                        ranked.setdefault(first["row"], first)
            for _, item in sorted(relevant.values(), key=lambda pair: (-pair[0], pair[1]["row"]))[:PREVIEW_ROWS]:
                ranked.setdefault(item["row"], item)
            for row_id, item in priority.items():
                ranked.setdefault(row_id, item)
            previews.append(list(ranked.values())[:PREVIEW_ROWS])
            sheets.append({"sheet": fs.title, "max_row": rows, "max_column": cols,
                           "preview": []})
            if bar_labels is not None:
                from .bar_source_layouts import locate
                located = locate(fs,caption_labels)
                if bar_keys:
                    from .bar_measure_sources import measured_rules
                    located.extend(measured_rules(fs, bar_keys, bar_title, facet_axis, (rows, cols)))
                if facet_labels:
                    from .bar_facet_evidence import proportion_rule
                    facet = proportion_rule(fs, facet_labels, facet_axis)
                    if facet:
                        located.append(facet)
                blocks = []
                for col, runs in numeric_runs.items():
                    for first, last in runs:
                        labels = [{"cell": f"{get_column_letter(i)}{first}", "text": v}
                                  for i, v in repeated_labels[col, first].items()]
                        if first < last and labels:
                            address = f"{col}{first}:{col}{last}"
                            blocks.append({"block_id": address, "range": address,
                                           "first_observation_row": first, "last_observation_row": last,
                                           "labels_in_first_observation_row": labels,
                                           "sample_size_header_rows": [r for r in sample_rows.get(col, ())
                                                                       if 0 < first-r <= 8],
                                           "labels_above_this_column": [h for h in header_cells
                                               if re.fullmatch(col + r"[0-9]+", h["cell"])
                                               and 0 < first-int(h["cell"][len(col):]) <= 8]})
                sheets[-1]["bar_structure"] = {
                    "sheet_captions": [r for r in first_rows if r["row"]<=8 and len(r["cells"])==1
                                       and r["cells"][0]["text"] not in ("<formula>","<numeric>")],
                    "matrix_rows": matrix_rows,
                    "record_counts": {name: address for name, address in record_locations.items()
                                      if name not in duplicate_records},
                    "located_cells": [{**r, "measure":_mask_numeric_text(r["measure"]),
                                       "reason":_mask_numeric_text(r["reason"])} for r in located],
                    "stated_count_cells": caption_cells,
                    "response_blocks": response_blocks,
                    "header_labels": header_cells, "text_values_by_column": {
                        col: list(terms) for col, terms in vocabulary.items()},
                    "observation_blocks": blocks[:MAX_COLS],
                    "numeric_ranges": [f"{col}{lo}:{col}{hi}" for col, runs in numeric_runs.items()
                                       for lo, hi in runs][:MAX_COLS * 2],
                }
        # Round-robin allocation prevents early sheets from consuming the entire
        # workbook context; cell budget is enforced independently of row budget.
        if sheets and all("unavailable_reason" in sheet for sheet in sheets):
            raise WorkbookSizeLimitError(sheets[0]["unavailable_reason"])
        preview_count = 0
        cell_limits = [PREVIEW_TOTAL_CELLS // len(sheets) + (i < PREVIEW_TOTAL_CELLS % len(sheets))
                       for i in range(len(sheets))]
        for depth in range(PREVIEW_ROWS):
            for i, (sheet, preview) in enumerate(zip(sheets, previews)):
                if preview_count >= PREVIEW_TOTAL_ROWS:
                    break
                if depth >= len(preview) or cell_limits[i] <= 0:
                    continue
                row = preview[depth]
                cells = row["cells"][:cell_limits[i]]
                sheet["preview"].append({**row, "cells": cells})
                cell_limits[i] -= len(cells)
                preview_count += 1
        for sheet in sheets:
            sheet["preview"].sort(key=lambda row: row["row"])
        if not sheets:
            raise WorkbookCandidateError("工作簿中没有可读取的工作表")
        return sheets
    finally:
        formulas.close()
        values.close()


_SCHEMA_TERMS = frozenset("""
category categories group series name id sample label condition treatment control time point day week
value values count number mean average median min max ratio abundance relative normalized total
error deviation variance standard sd sem unit percent percentage frequency concentration dose
x y axis column measurement measured observed expression fold change log foldchange logfoldchange
p pvalue adjusted adj padj fdr genes gene nes pathway size score statistic significant enrichment
mass volume length area weight cells cell temperature mg kg g ml l cm mm nm μm µm m c hours
类别 分类 组别 系列 名称 样本 标签 处理 对照 时间 天 数值 计数 均值 平均值 中位数 单位
比率 比例 百分比 浓度 剂量 丰度 表达量 基因 通路 分数 标准差 横轴 纵轴
""".split())

_LABEL_HEADERS = {"name", "category", "group", "condition", "series", "region",
                  "treatment", "label", "类别", "组别", "名称", "系列", "脑区"}
_HEADER_TERMS = _SCHEMA_TERMS | {"replicates", "genotype", "proportion"}


def _safe_label(label):
    # Exclude value-bearing note strings, scientific notation, and spelled numbers.
    return (0 < len(label) <= PREVIEW_TEXT_CHARS
            and re.fullmatch(r"[^\W\d_](?:[^\W\d]|[ ()\-+/])*", label) is not None
            and not re.search(r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
                              r"twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
                              r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|"
                              r"thousand|million|half|quarter)\b", label, re.I)
            and not re.search(r"[零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億]", label))


def masked_preview_rows(rows, chart_labels=(), *, semantic=False):
    """Keep candidate header labels, redact all other workbook/CSV body text."""
    nonempty = [row for row in rows if row.get("cells")]
    if semantic:
        note_columns = {re.sub(r"[0-9]+$", "", c["cell"]) for row in nonempty for c in row["cells"]
                        if re.fullmatch(r"(?:free )?(?:notes?|comments?|remarks?|备注|说明)", c["text"], re.I)}
        return [{**row, "cells": [{**cell, "text": ("<masked>" if
                 re.sub(r"[0-9]+$", "", cell["cell"]) in note_columns else cell["text"])}
                 for cell in row["cells"]]} for row in rows]
    headers = set()
    def numeric(cell):
        return "<numeric>" in cell["text"] or cell["text"] == "<formula>"
    for row, following in zip(nonempty, nonempty[1:]):
        cells = row["cells"]
        if len(cells) >= 2 and not any(map(numeric, cells)) and any(map(numeric, following["cells"])):
            headers.add(row["row"])
    observed = {str(label).strip().casefold(): i for i, label in enumerate(chart_labels) if label}

    def header_text(text):
        words = re.findall(r"[^\W\d_]+", text.casefold())
        if (words and len(words) <= 6 and all(word in _SCHEMA_TERMS for word in words)
                and not re.search(r"\d|<|>|[=:]", text)):
            return text
        index = observed.get(text.strip().casefold())
        return "<chart_label_%d>" % index if index is not None else "<masked>"

    return [{**row, "cells": [
        {**cell, "text": header_text(cell["text"]) if row["row"] in headers else
         ("<numeric>" if "<numeric>" in cell["text"] else
          "<formula>" if cell["text"] == "<formula>" else "<masked>")}
        for cell in row["cells"]]} for row in rows]


def _inventory_rules(sheets, labels, title):
    if not re.search(r"\b(?:number of genes|gene count)\b|基因数", str(title), re.I):
        return {}
    choices = {}
    for i, sheet in enumerate(sheets, 1):
        matched = []
        for row in sheet["preview"]:
            headers = {c["text"].casefold(): re.sub(r"\d+$", "", c["cell"]) for c in row["cells"]}
            classes = [headers[k] for k in ("class","category","分类","类别") if k in headers]
            genes = [headers[k] for k in ("gene","gene id","基因") if k in headers]
            if len(classes) == len(genes) == 1:
                matched.append((row, headers, classes[0], genes[0]))
        if len(matched) != 1:
            return {}
        row, headers, category, gene = matched[0]
        base = dict(mode="count_distinct", sheet=sheet["sheet"], header_row=row["row"],
                    category_col=category, id_col=gene, categories=list(labels), reason="按类别拆分并去重计数")
        choices[f"I{i}-all"] = base
        for header, col in headers.items():
            if re.fullmatch(r"(?:with )?experimental evidence|实验证据", header, re.I):
                choices[f"I{i}-{col}"] = dict(base, filter_col=col, filter_equals="Y",
                                               reason=f"按 {header} 的肯定标记统计")
    return choices


def _caption_rules(sheets, labels, title):
    if not re.search(r"(?:number|no\.?|count)\s+of\s+genes|gene count|基因数", str(title), re.I):
        return {}
    rules = {}
    for sheet in sheets:
        for cell, names in sheet.get("bar_structure", {}).get("stated_count_cells", {}).items():
            if set(names) == set(labels):
                rules[f"C{len(rules)+1}"] = dict(mode="stated_counts", sheet=sheet["sheet"],
                    cell=cell, categories=names, reason="按源表说明单元格中明确列出的类别和基因数逐项取数")
    return rules


def _record_rules(sheets, labels, title):
    """Count can be a field inside a CSV record stored in one Excel cell."""
    if not re.search(r"number of genes|gene count|#\s*genes", str(title), re.I):
        return {}
    rules = {}
    for sheet in sheets:
        locations = sheet.get("bar_structure", {}).get("record_counts", {})
        if labels and set(labels) <= locations.keys():
            rules[f"D{len(rules)+1}"] = {
                "mode":"record_count", "sheet":sheet["sheet"], "unit":"genes",
                "locations":{label:locations[label] for label in dict.fromkeys(labels)},
                "reason":"按 Description 对应原单元格，读取同一条记录的 Count 字段"}
    return rules


def _located_rules(sheets, labels, title, axis):
    result={}
    for sheet in sheets:
        for rule in sheet.get("bar_structure",{}).get("located_cells",[]):
            keys = ({p["category"] for p in rule["locations"].values()} if all("category" in p for p in rule["locations"].values())
                    else set(rule["locations"]))
            if keys!=set(labels) and not (rule["operation"]=="partial_measurement" and keys < set(labels)):
                continue
            phrase=f"{title} {axis}"
            if rule["operation"]=="survey_phase":
                if not re.search(r"response|survey|familiar|interested|%", phrase, re.I):
                    continue
                # Several questions can share the same Likert scale. Require
                # the printed question to distinguish those blocks.
                similar = [r for r in sheet["bar_structure"]["located_cells"] if
                           r["operation"]=="survey_phase" and set(r["locations"])==keys]
                if len(similar)>1:
                    words=set(re.findall(r"[a-z]{4,}", str(title).lower()))-{"this","that","with","panel","survey"}
                    scores=[len(words & set(re.findall(r"[a-z]{4,}",r["measure"].lower()))) for r in similar]
                    if max(scores)<3 or scores.count(max(scores))!=1 or similar[scores.index(max(scores))]!=rule:
                        continue
            if rule["operation"] == "species_cell_sum" and not re.search(r"number of cells|cell count", phrase, re.I):
                continue
            if rule["operation"]=="color_count" and not re.search(r"(?:unique|distinct)\s+colou?rs",phrase,re.I):
                continue
            if rule["operation"]=="mean_tm" and not re.search(r"melting temperature|\bTm\b",phrase,re.I):
                continue
            if rule["operation"]=="observations":
                words=set(re.findall(r"[a-z]{3,}",rule["measure"].lower()))-{"numeric"}
                if not words or not words.issubset(set(re.findall(r"[a-z]{3,}",phrase.lower()))):
                    continue
            result[f"L{len(result)+1}"]=rule
    return result


def _measure_directory(sheets, labels, title, axis):
    return {k:v for k,v in _located_rules(sheets, labels, title, axis).items()
            if v["operation"] in {"measurement","partial_measurement","relative_control","parameter_columns"}}


def _explicit_statistic(title, axis):
    return re.search(r"\b(?:mean|median|average)\b|均值|中位数|平均", f"{title} {axis}", re.I)


def matching_bar_measure(header, axis, image_unit, proposed_unit):
    """Require the same named measure and independent unit evidence in its Excel header."""
    if not isinstance(header, str) or not isinstance(axis, str):
        return False
    def split_title(text):
        match = re.fullmatch(r"(.+?)\s*[（(\[]\s*([^()（）\[\]]+)\s*[)）\]]", text.strip())
        return (match[1], match[2].strip()) if match else (text, "")
    measure, header_unit = split_title(header)
    axis_measure, axis_unit = split_title(axis)
    name = bar_tolerance.label_key(measure)
    if (not name or name != bar_tolerance.label_key(axis_measure)
            or name in {"unknown", "value", "values", "mean", "median", "data",
                        "percentage", "count", "n", "未知", "数值", "均值", "中位数", "百分比", "计数"}):
        return False
    units = {bar_tolerance.unit_key(u) for u in (header_unit, axis_unit, image_unit, proposed_unit) if u}
    return len(units) <= 1 and (not units or bool(header_unit))


def _simple_bar_subsets(blob, sheets, chart_keys, axis, unit, panel_label):
    """Stream actual Excel labels and unit headers; the masked AI preview is not a search boundary."""
    keys = list(chart_keys or [])
    wanted = {bar_tolerance.label_key(c): c for c, _ in keys}
    if (not 2 <= len(wanted) == len(keys) <= 512 or any(s not in ("单系列", "", None) for _, s in keys)
            or not unit or wanted.keys() & {"", "未知", "unknown"} or not isinstance(axis, str)):
        return [], False
    categories = _LABEL_HEADERS | {"species", "class", "sample", "group name", "method", "item", "物种", "处理", "样本"}
    panels = {"fig", "figure", "panel", "图号", "子图", "面板"}
    scopes = {"dataset", "site", "time", "timepoint", "dose", "experiment", "cohort", "study", "批次", "时间点", "数据集"}
    panel_hint = re.compile(r"(?:\b(?:figure|fig\.?|panel)\s*\d*[ ._\-]*|图\s*\d+[ ._\-]*)([a-z])\b", re.I)
    rules = []
    uncertain = False
    sheet_budget = MAX_SHEET_CELLS
    def priority(sheet):
        preview = [c["text"] for r in sheet.get("preview", []) for c in r["cells"]]
        return (any(matching_bar_measure(c, axis, unit, unit) for c in preview),
                len(wanted.keys() & {bar_tolerance.label_key(c) for c in preview}))
    book = load_workbook(io.BytesIO(blob), read_only=True, data_only=False)
    try:
        for sheet in sorted(sheets, key=priority, reverse=True):
            height, width = sheet["max_row"], sheet["max_column"]
            if width < 2 or height < 2:
                continue
            if sheet.get("unavailable_reason") or width*height > sheet_budget:
                uncertain = True
                continue
            sheet_budget -= width*height
            sheet_panel = panel_hint.search(sheet["sheet"])
            if sheet_panel and (not panel_label or panel_label.upper() != sheet_panel[1].upper()):
                continue
            blocks = []
            region_panel = None
            def finish():
                nonlocal uncertain
                for block in blocks:
                    hits = block["hits"]
                    if not hits:
                        continue
                    if block["duplicate"] or len(rules) >= 5:
                        uncertain = True
                        continue
                    if block["scope_cols"]:
                        # Dataset/time columns add a separate semantic condition.
                        # Show addresses but do not assert this is the plotted subset.
                        uncertain = True
                    positions = [p[0] for p in hits.values()]
                    rules.append(dict(sheet=sheet["sheet"], header_row=block["header"],
                                      data_start_row=min(positions), data_end_row=max(positions),
                                      category_col=get_column_letter(block["cat"]+1),
                                      value_col=get_column_letter(block["val"]+1), unit=unit,
                                      category_aliases={wanted[k]: label for k, (_, label) in hits.items()},
                                      reason="原列标出图中度量与单位；按唯一原类别标签逐项定位。"))
                blocks.clear()
            for n, row in enumerate(book[sheet["sheet"]].iter_rows(max_row=height, max_col=width, values_only=True), 1):
                text = {i: v.strip() for i,v in enumerate(row) if isinstance(v, str) and v.strip()}
                if len(text) == 1 and sum(v is not None for v in row) == 1:
                    tagged = panel_hint.match(next(iter(text.values())))
                    if tagged:
                        finish()
                        region_panel = tagged[1].upper()
                        continue
                cat_cols = [i for i,v in text.items() if v.casefold() in categories]
                if cat_cols:
                    vals = [i for i,v in text.items() if matching_bar_measure(v, axis, unit, unit)]
                    # A new header, including a different measurement, ends the previous block.
                    other_header = any(b["val"] in text and not text[b["val"]].startswith("=") for b in blocks)
                    if vals or (other_header and len(text) >= 2 and len(text) == sum(v is not None for v in row)):
                        finish()
                        if region_panel and (not panel_label or region_panel != panel_label.upper()):
                            continue
                        panel_cols = [i for i,v in text.items() if v.casefold().strip(".") in panels]
                        for cat in cat_cols:
                            # Other grouping columns can distinguish samples even if the target labels are unique.
                            scope_cols = [i for i,v in text.items() if i != cat and v.casefold() in scopes | categories]
                            for val in vals:
                                if val != cat:
                                    blocks.append(dict(cat=cat, val=val, header=n, hits={}, duplicate=False,
                                                       scope_cols=scope_cols, panel_cols=panel_cols))
                        continue
                if not any(v is not None for v in row):
                    finish()
                    continue
                for block in blocks:
                    label = text.get(block["cat"], "")
                    key = bar_tolerance.label_key(label)
                    if key not in wanted or label.startswith("="):
                        continue
                    if block["panel_cols"]:
                        figures = {_figure_panel(row[i]) for i in block["panel_cols"]}
                        if figures != {str(panel_label or "").upper()}:
                            # Interleaved panels cannot be represented by a rectangular range
                            # with plain category aliases, even when their numeric cells coincide.
                            block["duplicate"] = True
                            continue
                    if key in block["hits"]:
                        block["duplicate"] = True
                    block["hits"][key] = (n,label)
            finish()
    finally:
        book.close()
    if len(rules)==1 and len(rules[0]["category_aliases"])<2:
        uncertain = True
    return rules, uncertain


def _coverage_only(reason):
    if not reason:
        return True
    if not isinstance(reason, str):
        return False
    missing = re.search(r"缺[少失]|未[出找提涵覆]|没有|部分|不完整|不全|missing|not (?:present|found)|partial|incomplete", reason, re.I)
    semantic_doubt = re.search(
        r"歧义|不一致|不匹配|不兼容|不相符|不同|不符|无法确认(?:单位|度量|面板|数据集)|"
        r"数据集|样本归属|统计量|换算|聚合|时间点|季度|"
        r"ambig|conflict|mismatch|different|incompatib|dataset|aggregation|timepoint", reason, re.I)
    return bool(missing and not semantic_doubt)


def _bin_rules(sheets, labels, axis):
    if not re.search(r"(?:#\s*|number of\s+)genes\b", str(axis), re.I) or not 3<=len(labels)<=50:
        return {}
    edges = [str(i) for i in range(1,len(labels))]+[f"{len(labels)}+"]
    if set(labels)!=set(edges):
        return {}
    rules = {}
    for sheet in sheets:
        for row in sheet["preview"]:
            headers={c["text"].casefold():re.sub(r"\d+$","",c["cell"]) for c in row["cells"]}
            # The sheet title independently identifies the counted entity and dimension.
            for name,col in headers.items():
                field = re.fullmatch(r"number of ([a-z]+)",name)
                if ("gene" not in headers or not field or
                        not re.search(rf"\b{re.escape(field[1])}\s+(?:per|in|across)\s+genes?\b",
                                      sheet["sheet"],re.I)):
                    continue
                rules[f"H{len(rules)+1}"] = dict(mode="gene_histogram",sheet=sheet["sheet"],
                    header_row=row["row"],id_col=headers["gene"],bin_col=col, categories=edges,
                    unit="genes",reason=f"按 {name} 分箱并统计不同 Gene，末组包含更大整数")
    return rules


def _address_ranges(col, rows):
    """Lossless Excel range notation for the cells that contributed to this bin."""
    spans=[]
    for row in rows:
        if spans and spans[-1][1]==row-1:
            spans[-1][1]=row
        else:
            spans.append([row,row])
    return ", ".join(f"{col}{a}" if a==b else f"{col}{a}:{col}{b}" for a,b in spans)


def _matrix_rules(sheets, chart_keys, value_axis_title=None):
    """Find contiguous wide tables containing every printed row and metric name."""
    keys = set(map(tuple, chart_keys or []))
    cats = {c for c,_ in keys}
    series = {s for _,s in keys}
    anonymous = len(series)==1 and bool(series & {"单系列","",None})
    one_metric = len(series)==1
    if anonymous and isinstance(value_axis_title,str) and re.fullmatch(r"[A-Z][A-Z0-9-]{1,15}",value_axis_title):
        series = {value_axis_title}
    if (len(cats) < 2 or not series or series & {"","单系列","未知",None}
            or len(cats)*len(series) != len(keys)):
        return {}
    rules = {}
    for sheet in sheets:
        available = sheet.get("bar_structure", {}).get("matrix_rows", []) + sheet["preview"]
        rows = {row["row"]: {re.sub(r"\d+$","",c["cell"]):c["text"] for c in row["cells"]}
                for row in available}
        for header, cells in rows.items():
            if not one_metric and len(cells)>=3 and not any(t in ("<numeric>","<formula>") for t in cells.values()):
                records=[rows.get(i,{}) for i in range(header+1,header+1+len(keys))]
                for cat,value in records[0].items():
                    if value not in cats:
                        continue
                    for ser,first in records[0].items():
                        if ser==cat or first not in series or {(r.get(cat),r.get(ser)) for r in records}!=keys:
                            continue
                        for val,title in cells.items():
                            if (val not in (cat,ser) and title and
                                    all(r.get(val) in ("<numeric>","<formula>") for r in records)):
                                rules[f"M{len(rules)+1}"]=dict(sheet=sheet["sheet"],header_row=header,
                                    data_start_row=header+1,data_end_row=header+len(keys),
                                    category_col=cat,series_col=ser,value_col=val,
                                    reason=f"完整类别与系列组合对应列 {title}")
            metrics = [col for col,name in cells.items() if name in series]
            if len(metrics)!=len(series) or {cells[col] for col in metrics}!=series:
                continue
            body = [rows.get(i,{}) for i in range(header+1,header+1+len(cats))]
            for col, first in body[0].items():
                if (first not in cats or col in metrics or {row.get(col) for row in body}!=cats or
                        any(row.get(m) not in ("<numeric>","<formula>") for row in body for m in metrics)):
                    continue
                rules[f"M{len(rules)+1}"] = dict(sheet=sheet["sheet"],header_row=header,
                    data_start_row=header+1,data_end_row=header+len(cats),category_col=col,
                    reason="类别行与全部指标列的标签逐项对应",
                    **({"value_col":metrics[0]} if anonymous else {"value_cols":metrics}))
    if one_metric:
        # A single named axis can distinguish columns even when two dataset
        # sheets contain exactly the same set of methods.
        if len(rules)<2 or not all(re.search(r"\bdataset\b",_matrix_caption(r,sheets), re.I) for r in rules.values()):
            return {}
    return rules


def _matrix_caption(rule, sheets):
    matching = next(s for s in sheets if s["sheet"]==rule["sheet"])
    return " ".join(row["cells"][0]["text"] for row in matching.get("bar_structure",{}).get("sheet_captions",matching["preview"])
                    if 0<rule["header_row"]-row["row"]<=3 and len(row["cells"])==1)


def _covered_matrices(matrices, suggested, sheets, chart_title):
    def words(text):
        return set(re.findall(r"[a-z]{3,}",text.casefold()))-{"numeric","table","data","dataset","the","with","and"}
    titles = {k:words(_matrix_caption(rule,sheets)+" "+rule["sheet"]) for k,rule in matrices.items()}
    visible = words(str(chart_title))
    identified = [rule for k,rule in matrices.items()
                  if visible & (titles[k]-set.union(set(),*(terms for j,terms in titles.items() if k!=j)))]
    return identified if len(identified)==1 and identified[0] in suggested else list(matrices.values())


def _observation_label(header, label):
    def terms(text):
        # A spaced plus joins named treatments. Preserve genotype signs within names.
        return re.sub(r"\s+\+\s+", " ", str(text)).strip().casefold().split()
    actual, expected = terms(header), terms(label)
    return bool(expected) and (actual == expected or (
        len(actual) == len(expected)+1 and actual[1:] == expected and actual[0].isalpha()))


def _column_rules(sheets, chart_keys):
    """Locate measured replicates underneath a complete single-series header row."""
    keys = list(chart_keys or [])
    labels = [c for c,_ in keys]
    if (not 2 <= len(labels) <= 60 or len(set(labels)) != len(labels) or
            any(s not in ("", None, "单系列") for _,s in keys)):
        return {}
    rules = {}
    for sheet in sheets:
        runs = sheet.get("bar_structure", {}).get("numeric_ranges", [])
        for row in sheet["preview"]:
            if row["row"]>12 or len(row["cells"]) < len(labels):
                continue
            matches = {label:[c for c in row["cells"] if _observation_label(c["text"],label)] for label in labels}
            if any(len(cells)!=1 for cells in matches.values()):
                continue
            prefixes = set()
            for name,(cell,) in matches.items():
                text=re.sub(r"\s+\+\s+"," ",cell["text"]).casefold().split()
                expected=re.sub(r"\s+\+\s+"," ",name).casefold().split()
                if len(text)>len(expected):
                    # A control column can explicitly describe its stored observations
                    # as averages. Locate those cells without inferring a bar statistic.
                    if expected == ["control"] and text[0] in {"mean", "average"}:
                        continue
                    prefixes.add(text[0])
            if len(prefixes)>1 or prefixes & {"mean","median","average","sd","sem"}:
                continue
            blocks={}
            for label,(cell,) in matches.items():
                col=re.sub(r"\d+$","",cell["cell"])
                for item in runs:
                    match=re.fullmatch(rf"{col}(\d+):{col}(\d+)",item)
                    if match:
                        first,last=map(int,match.groups())
                        if row["row"]+1<=first<=row["row"]+2 and 2<=last-first+1<=30:
                            blocks[label]=dict(header_cell=cell["cell"],range=item)
                            break
            if len(blocks)==len(labels) and len({b["header_cell"] for b in blocks.values()})==len(labels):
                rules[f"R{len(rules)+1}"]=dict(mode="raw_observations",sheet=sheet["sheet"],blocks=blocks,
                    reason="图上类别对应原始重复观测列，逐项列出原单元格")
    return rules


def _response_rules(sheets, labels, unit, title):
    """List only complete answer blocks whose question is independently identifiable."""
    if unit not in ("%", "％") or not labels or len(labels) != len(set(labels)):
        return {}
    def terms(text):
        return {w for w in re.findall(r"[a-z]{3,}", str(text).lower())
                if w not in {"the","and","for","are","with","this","that","numeric"}}
    choices = {}
    for i,sheet in enumerate(sheets):
        for block in sheet.get("bar_structure", {}).get("response_blocks", ()):
            options = block["options"]
            lookup = {v.casefold(): v for v in options}
            if len(options) != len(labels) or len(lookup) != len(options):
                continue
            aliases = {}
            for label in labels:
                source = lookup.get(label.casefold())
                if not source and label.casefold() == "neither":
                    source = lookup.get("neither agree nor disagree")
                if source:
                    aliases[label] = source
            tokens = terms(block["question"])
            # Titles may spell out an abbreviation or omit a questionnaire
            # number. Require substantial shared wording, never numeric agreement.
            overlap = terms(title) & tokens
            if (len(set(aliases.values())) == len(options) and len(overlap) >= 4
                    and len(overlap) >= .65 * len(tokens)):
                row = block["header_row"]
                choices[f"Q{i}-{row}"] = {"sheet":sheet["sheet"], "mode":"response_percent",
                    "header_row":row, "data_start_row":row+1, "data_end_row":block["total_row"]-1,
                    "category_col":block["category_col"], "value_col":block["value_col"],
                    "category_aliases":aliases, "unit":"%", "reason":block["question"]}
    return choices


def _figure_panel(text):
    match = re.fullmatch(r"(?:fig(?:ure)?\.?\s*)?(?:(?:<numeric>|\d+)[ ._-]*)?\(?([A-Za-z])\)?",
                         str(text or "").strip(), re.I)
    return match[1].upper() if match else None


def validate_figure_panel(blob, candidate, sheets, panel_label):
    """Match the panel to Figure cells in the selected source rows, including rows outside the preview."""
    if not panel_label:
        return
    if candidate.get("groups"):
        headers = candidate["header_rows"]
        bounds = [range_boundaries(g["range"]) for g in candidate["groups"]]
        rows = {i for _, top, _, bottom in bounds for i in range(top, bottom+1)}
    elif candidate.get("data_start_row") and candidate.get("data_end_row"):
        headers = [candidate["header_row"]]
        rows = range(candidate["data_start_row"], candidate["data_end_row"]+1)
    else:
        return
    sheet = next(s for s in sheets if s["sheet"] == candidate["sheet"])
    columns = {re.sub(r"\d+$", "", c["cell"]) for r in sheet["preview"] if r["row"] in headers
               for c in r["cells"] if c["text"].strip().casefold() == "figure"}
    if len(columns) != 1:
        return
    col = columns.pop()
    idx = column_index_from_string(col)
    book = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    try:
        selected = book[sheet["sheet"]].iter_rows(min_col=idx, max_col=idx, min_row=min(rows),
                                                   max_row=max(rows), values_only=True)
        for row_num, (value,) in enumerate(selected, min(rows)):
            letter = _figure_panel(value)
            if row_num in rows and letter and letter != panel_label:
                raise _AggregateBoundsError(f"候选源表 {sheet['sheet']}!{col}{row_num} 的 Figure 为 {value}，与子图 {panel_label} 不一致")
    finally:
        book.close()


def _prompt(sheets, chart_labels, chart_unit, chart_title="未知",
            chart_series=None, chart_types=None, value_axis_title="未知", chart_keys=None, panel_label=None):
    context = {"chart_title_read_from_image": chart_title or "未知",
               "chart_categories_read_from_image": chart_labels,
               "chart_keys_read_from_image": chart_keys or [],
               "chart_legend_series_read_from_image": chart_series or [],
               "chart_types_read_from_image": chart_types or [],
               "chart_unit_read_from_image": chart_unit,
                "value_axis_title_read_from_image": value_axis_title or "未知",
               "workbook_sheets": [{**s, **({"bar_structure": {k:v for k,v in s["bar_structure"].items()
                                                               if k not in ("response_blocks","matrix_rows","record_counts","located_cells","sheet_captions")}} if "bar_structure" in s else {}),
                                    "preview": masked_preview_rows(s["preview"], chart_series or [],
                                                                   semantic="bar_structure" in s)} for s in sheets]}
    # Repeated observation sheets have a compact, independent catalog of concrete
    # blocks. Give it priority when the image's two dimensions are represented.
    # The model must still select the sheet and assign every chart key itself.
    targets = {str(t).strip() for t in chart_labels or []}
    legends = {str(t).strip() for t in chart_series or []}
    measures = _measure_directory(sheets, chart_labels, chart_title, value_axis_title)
    if measures:
        return ("这些目录已逐项验证图上类别和度量字段。选择与图题、面板和图例相符的目录 ID。"
                "若多个仍有可能，列出全部。不根据数值选择，不替未解释的缩写背书。"
                '仅返回 {"candidates":[{"rule_id":"所选ID"}],"review_reason":null或原因}。'
                + json.dumps({"图题":chart_title,"数值轴":value_axis_title,"目录":measures}, ensure_ascii=False))
    matrices = _matrix_rules(sheets, chart_keys, value_axis_title)
    if matrices:
        directory = {key: dict(**rule, title=_matrix_caption(rule,sheets)) for key,rule in matrices.items()}
        directions = ("多个目录都覆盖全部类别。若图未指明数据集，返回所有仍可能的目录项和缺少的标识。"
                      if len(matrices)>1 else "仅有一个目录能对应全部柱。若数值字段也符合图轴，选它且 review_reason 为 null；"
                      "不要求图上另有数据集名称。")
        return ("目录中的全部类别与指标组合已由 Python 逐项核对。" + directions +
                '仅返回 {"candidates":[{"rule_id":"所选ID"}],"review_reason":null或原因}。'
                + json.dumps({"图标题":chart_title,"数值轴":value_axis_title,"图例":chart_series,
                              "类别":chart_labels,"候选位置":directory},ensure_ascii=False))
    captions = _caption_rules(sheets, chart_labels, value_axis_title)
    if captions:
        menu = {key: {k: rule[k] for k in ("sheet", "cell", "categories")} for key, rule in captions.items()}
        return ("仅根据图的度量、类别与工作簿说明单元格中的结构选择目录 ID。每个单元格都按类别写有明确整数，"
                "由 Python 取数。若范围不符或有歧义，返回空候选。"
                '只返回 {"candidates":[{"rule_id":"所选ID"}],"review_reason":null}。'
                + json.dumps({"图标题": chart_title, "数值轴": value_axis_title, "类别": chart_labels,
                              "源表说明目录": menu}, ensure_ascii=False))
    located = _located_rules(sheets, chart_labels,chart_title,value_axis_title)
    if located:
        return ("请按图的度量和类别核对以下原表位置；这些类别已逐一对应原单元格，"
                "重复观测列仅列出来源。类别可以是整张表中的子集。原始值由 Python 读取。"
                '返回 {"candidates":[{"rule_id":"所选ID"}],"review_reason":null或原因}。' +
                json.dumps({"图题":chart_title,"数值轴":value_axis_title,"目录":located},ensure_ascii=False))
    histograms = _bin_rules(sheets,chart_labels,value_axis_title)
    if histograms:
        return ('图中横轴为整数及末尾开放区间，纵轴为基因数。根据图标签和表头选择对应的分箱目录，'
                'Python 按 Gene 去重计数，仅返回 {"candidates":[{"rule_id":"所选ID"}],"review_reason":null或原因}。' +
                json.dumps({"图题":chart_title, "分箱目录":histograms}, ensure_ascii=False))
    records = _record_rules(sheets, chart_labels, value_axis_title)
    if records:
        return ("源表单元格内是 CSV 记录，Description 与图类别逐项对应，Count 是基因数。"
                "根据图标题、类别及表名选择有依据的目录。只返回 "
                '{"candidates":[{"rule_id":"所选ID"}],"review_reason":null或原因}。' +
                json.dumps({"图题":chart_title, "目录":records}, ensure_ascii=False))
    observations = _column_rules(sheets,chart_keys) if not _explicit_statistic(chart_title,value_axis_title) else {}
    if observations:
        menu = {k: {"sheet":r["sheet"], "columns":r["blocks"]} for k,r in observations.items()}
        return ("这些原表列的表头与每根柱的处理标签逐一对应。仅确定对应的原始观测单元格，不确定汇总公式。"
                "按图上实际面板标识核对工作表名称；纵轴名称不必出现在类别列头。"
                "优先使用全部处理标签和表名验证；若只有一表完整对应且没有矛盾，选择该表。"
                '输出 {"candidates":[{"rule_id":"所选ID"}],"review_reason":null或原因}。'
                + json.dumps({"图题":chart_title,"数值轴":value_axis_title,"目录":menu}, ensure_ascii=False))
    survey = _response_rules(sheets, chart_labels, chart_unit, chart_title)
    if survey:
        menu = {key: {"sheet":rule["sheet"], "header_row":rule["header_row"], "question":rule["reason"]}
                for key,rule in survey.items()}
        return ("图像中的调查题目与哪个选项计数表对应？根据题干与图中类别选择，Python 使用同题总人数算百分比。"
                "若题目不符或不唯一，返回空候选。只输出 JSON {\"candidates\":[{\"rule_id\":\"所选ID\"}],\"review_reason\":null}。"
                + json.dumps({"图题":chart_title,"图类别":chart_labels,"问题目录":menu}, ensure_ascii=False))
    inventory = _inventory_rules(sheets, chart_labels, value_axis_title)
    if inventory:
        # For gene inventories only the header coordinates are necessary. Never
        # send identifiers, memberships, flag values or source measurements.
        inventories = []
        for sheet in sheets:
            for row in sheet["preview"]:
                names = {c["text"].casefold() for c in row["cells"]}
                if names & {"class", "category", "分类", "类别"} and names & {"gene", "gene id", "基因"}:
                    inventories.append({"sheet": sheet["sheet"], "header_row": row["row"], "headers": row["cells"]})
        if inventories and len(inventories) == len(sheets):
            context["workbook_sheets"] = inventories
            context["count_distinct"] = {key: {k:r[k] for k in ("sheet","header_row","category_col","id_col","reason")}
                                         for key,r in inventory.items()}
            return ("从 count_distinct 目录中选择有依据的基因计数规则。只输出 JSON："
                    '{"candidates":[{"rule_id":"复制目录中的一个ID"}],"review_reason":null}。'
                    "不写列号、类别或源值。Python 按规则拆分多重分类，对每个类别按基因标识去重。"
                    "明确全部基因时选整表。若图未写明统计范围，且整表与经实验验证子集均有可能，列出两项。"
                    "Python 将列出采用的原表单元格。\n" +
                    json.dumps(context, ensure_ascii=False, separators=(",", ":")))
    summaries = []
    for sheet in sheets:
        for row in sheet["preview"]:
            headers = {c["text"].casefold(): c["cell"] for c in row["cells"]}
            if {"figure", "condition", "mean", "median"} <= headers.keys():
                cols = {k: re.sub(r"\d+$", "", headers[k]) for k in ("figure", "condition", "mean", "median")}
                records = [{"row": r["row"], **{k: c["text"] for c in r["cells"]
                            for k in ("figure", "condition") if c["cell"] == cols[k]+str(r["row"])}}
                           for r in sheet["preview"] if r["row"] > row["row"]]
                if panel_label:
                    records = [r for r in records if _figure_panel(r.get("figure")) in (None, panel_label)]
                summaries.append(dict(sheet=sheet["sheet"], header_row=row["row"], columns=cols, records=records))
    if (summaries and len(summaries) == len(sheets) and chart_types and "bar" in chart_types
            and not legends - {"", "单系列"}):
        context["workbook_sheets"] = summaries
        return ("仅定位本子图对应的 Condition 行。表含 Mean、Median；这两个统计量由 Python 分别取数。"
                "请返回一个普通行结构候选，以 Mean 列作为行定位的 value_col；这不代表图一定画均值。"
                "图未标明统计量也要定位行。结合印刷面板字母与 Figure、项目名称、每个标签及符号；"
                "例如同一面板内 +/+ sham 只对应一个带相同基因型和处理的完整标签。不得混合不同面板。"
                "给每个图上标签填写 category_aliases，值是原表 Condition 的精确全文。"
                '只输出 {"candidates":[{"sheet":"原表名","header_row":行号,"data_start_row":首行,"data_end_row":末行,'
                '"category_col":"类别列字母","value_col":"均值列字母","category_aliases":{"图标签":"原标签"},'
                '"unit":"图示单位","reason":"行定位依据"}],"review_reason":null}。'
                "只有行本身不可定位时才返回空候选。\n" + json.dumps(context, ensure_ascii=False, separators=(",", ":")))
    def represented(wanted, labels):
        return bool(wanted) and all(any(x == y or (x in {"+", "-", "−"} and y.endswith(x.replace("−", "-")))
                                        for y in labels) for x in wanted)

    block_sheets = []
    for sheet in sheets:
        blocks = sheet.get("bar_structure", {}).get("observation_blocks", [])
        if not blocks:
            continue
        above = {c["text"] for b in blocks for c in b["labels_above_this_column"]}
        beside = {c["text"] for b in blocks for c in b["labels_in_first_observation_row"]}
        if ((represented(targets, above) and represented(legends, beside))
                or (represented(targets, beside) and represented(legends, above))):
            block_sheets.append({"sheet": sheet["sheet"], "observation_blocks": blocks})
    if block_sheets:
        context["workbook_sheets"] = block_sheets
        return (
            "为图中的柱子选择 Excel 重复观测块。只允许 JSON："
            '{"candidates":[{"sheet":"列出的工作表名","mode":"aggregate","groups":['
            '{"category":"图中原类别","series":"图中原系列","block_id":"对应块的原样ID","operation":"mean"}],'
            '"unit":"图中单位","reason":"匹配依据"}],"review_reason":null}。'
            "一个 candidate 代表整张图的完整取数方案。把同一张图的所有柱写进同一个 groups 数组；"
            "绝不能每根柱输出一个 candidate。仅有多套可覆盖整图的候选时才返回多个 candidates。"
            "每根柱选一个块。同一列的上方标签和首个观测旁标签分别提供两种分组依据。"
            "不要编造标签、地址，不要返回行列字段；只返回已列出的 block_id。"
            "若无法对应可返回空 candidates 并说明理由。Python 会读取实际单元格并聚合；不输出任何标准值。"
            "\n\n工作簿结构：" + json.dumps(context, ensure_ascii=False, separators=(",", ":")))
    return (
        "请结合图表标题、数值轴标题、图像读取的横轴类别/图例系列/单位/图表类型与工作簿表头，判断最可能对应当前图表的数据区域，并返回严格 JSON。"
        "同表若有多个重复表头，结合图上实际印刷的面板字母与表头首格的图号（如 B 对应 3B），并同时核对类别、系列和行列范围。numeric_ranges 给出每个连续观测列的确切边界，允许同组各列长度不同。"
        "不能从图像或表格推断/抄录任何数值，也不能计算数值。输入中的 <numeric> 与 <formula> 是遮蔽标记。"
        "只允许以下结构：{\"candidates\":[{\"sheet\":字符串,\"header_row\":正整数,"
        "\"data_start_row\":正整数,\"data_end_row\":正整数,\"category_col\":Excel列字母,"
        "\"series_col\":Excel列字母或null,\"value_col\":Excel列字母或\"value_cols\":[Excel列字母,...],"
        "\"unit\":字符串或null,\"reason\":字符串}],\"review_reason\":字符串或null}。"
        "列坐标和行号均为原工作簿的 1-based 坐标。单行列名用 header_row；分层列名可改用递增的 header_rows 数组。"
        "data_start_row/data_end_row 应只覆盖这张图对应的数据行，排除标题、注释、空行和其他图表。"
        "图上类别带有 +/+、-/- 等前缀时必须完整保留；若源表还带检测物或基因名称，用 category_aliases 明确逐项对应原标签。"
        "对 Number of genes 等计数纵轴，EC number、Gene ID 等标识字段不是计数列。只有精确对应同一统计范围的计数才可比较；"
        "如存在基因分类明细，可用 {mode:'count_distinct',sheet,header_row,category_col,id_col,categories:图中全部类别,"
        "filter_col:入选条件列或null,filter_equals:肯定标记或null,reason} 按类别统计唯一基因。"
        "若源表仅是更大范围的清单而缺少入选基因或过滤依据，返回空候选并写明原因。"
        "类别列应包含横轴标签；长表可用系列列+单个 value_col；宽表可将各系列数值列放入 value_cols，列标题作为系列名，series_col 置空。"
        "若同组有多行样本（如标签以 _1、_2、_3 结尾），而图画的是均值柱，应选 mode:'aggregate'、operation:'mean'，"
        "逐柱覆盖该组的连续观测区间（如 B3:B6），不要用普通 value_cols 导出未聚合行。"
        "若图中类别需组合源表两列（如物种和周龄），或源表一列拼接了类别和系列（如 AON/LV SCoR2+/+），"
        "必要时可用 category_aliases/series_aliases 声明图标签到源表原标签的一对一映射。可在 aggregate 中按图上每根柱的 (category,series) 显式指定单格，如 range:'D2:D2',count:1,operation:'mean'。单系列的 series 可填空字符串。"
        "当数值轴标题包含 Abundance ratio 等 ratio 证据时，应优先匹配表头/单位明确含 ratio 的数值列（如 ratio_mean），并将 unit 设为 ratio；不得把 ratio 当作所有数值列的通用兼容单位。"
        "不得查看或推断被遮蔽的数值；若图轴或源表任一侧缺少明确 ratio 证据，候选映射必须说明待复核而不能宣称单位已匹配。"
        "普通单值表的数值列表头与图上度量、单位相同且类别标签唯一时，"
        "即使图或表缺少某些类别，也要返回含已证实类别的实际数据区域。不可为缺项猜值，Python 会逐柱核对交集。"
        "图上和原表标签相同不写别名；仅当长表使用不同的完整标签时，用 category_aliases 或 series_aliases 声明有证据的映射。"
        "只选择匹配这两组字典的类别和系列。不输出逐点坐标。bar_structure.text_values_by_column 仅是标签词汇。"
        "若每柱是一组重复观测且 observation_blocks 已列出对应块，优先用块选择模式："
        "{mode:'aggregate',sheet,groups:[{category:图上原类别,series:图上原系列,"
        "block_id:本表列出的确切block_id,operation:'mean'}],unit,reason}。"
        "此模式不返回 header_rows、range、count、category_cell 或 series_cell；Python 会从已核实的块取这些字段。"
        "category 和 series 要完全沿用图标签（图例为 + 或 - 时保留单独符号），原表中的较长标签由 Python 留证。"
        "仅当缺少适用的 block_id 时，改用完整坐标候选：{mode:'aggregate',sheet,header_rows:[行号,...],groups:["
        "{category:图类别,series:图系列,range:'C5:C31',operation:'mean',count:观测格数,"
        "category_cell:表中类别标签地址,series_cell:表中系列标签地址}],unit,reason}。"
        "range 是连续单列；count 根据范围内的行数，操作只允许 mean/median/sum/count。"
        "优先综合组标签、时间与 observation_blocks 跨工作表选取重复观测列，不按图号字母盲选。"
        "每个 block 的 first_observation_row 和 last_observation_row 都是有效样本（含首含尾）。"
        "labels_in_first_observation_row 是与首个观测并排的组标签，其所在行必须进入 range，不能写入 header_rows。"
        "所有 header_rows 必须严格小于所有组的首个观测行；标签地址 category_cell/series_cell 可来自表头或观测行。"
        "独立统计量/标准误/汇总行不能混入重复观测。所有数值均由 Python 从原单元格计算。"
        "最多返回 5 个候选；"
        "遇到不确定、重复表头或无法排除歧义时返回多个候选并说明原因，不要强选。"
        "review_reason 只写仍需人工决定的结构歧义。唯一匹配时填 null；原表行覆盖、数值读取、非空数、别名逐项核实均由 Python 完成。"
        "预览是抽样；text_values_by_column、numeric_ranges 是从原工作表扫描的证据，不能仅因预览折叠或数值已遮蔽要求人工再选。"
        "不得输出标准值、单元格值或额外字段。\n\n工作簿结构：" +
        json.dumps(context, ensure_ascii=False, separators=(",", ":")))


def _column_index(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,3}", value.strip()):
        raise WorkbookCandidateError("候选的 %s 列坐标无效" % field)
    try:
        return column_index_from_string(value.strip().upper())
    except ValueError as exc:
        raise WorkbookCandidateError("候选的 %s 列坐标无效" % field) from exc


def _alias_key(label):
    return " ".join(label.split())


def _aliases(mapping, field):
    if (not isinstance(mapping, dict) or not 1 <= len(mapping) <= 512
            or any(not isinstance(v, str) or not v.strip() or len(v) > 160
                   for pair in mapping.items() for v in pair)):
        raise WorkbookCandidateError(f"{field} 必须是显式的非空文本标签映射")
    result = {a.strip(): b.strip() for a, b in mapping.items()}
    if (len({_alias_key(k).casefold() for k in result}) != len(mapping)
            or len({_alias_key(v).casefold() for v in result.values()}) != len(mapping)):
        raise WorkbookCandidateError(f"{field} 必须一对一，不能有重复或歧义的标签")
    # Signed chart aliases may expand to words, but two explicit polarities must agree.
    polarity = re.compile(r"[+-]/[+-]|[+-](?=\s|$)")
    for label, source in result.items():
        display_signs = polarity.findall(label.replace("−", "-"))
        source_signs = polarity.findall(source.replace("−", "-"))
        if display_signs and source_signs and display_signs != source_signs:
            symbols = set("".join(display_signs + source_signs)) - {"/"}
            if len(symbols) > 1:
                raise _AggregateBoundsError(f"{field} 的图示与源表标签正负号冲突")
    return result


def _check_aggregate(candidate, sheet):
    allowed = {"mode", "sheet", "header_rows", "groups", "unit", "reason", "category_aliases", "series_aliases"}
    if set(candidate) - allowed:
        raise WorkbookCandidateError("聚合候选含非结构化字段")
    headers, groups = candidate.get("header_rows"), candidate.get("groups")
    if (not isinstance(headers, list) or not headers
            or any(type(r) is not int or not 1 <= r <= sheet["max_row"] for r in headers)
            or headers != sorted(set(headers))):
        raise _AggregateBoundsError("聚合候选必须声明递增、有效的复合表头行")
    if not isinstance(groups, list) or not 1 <= len(groups) <= 512:
        raise WorkbookCandidateError("聚合候选的 groups 必须是非空、有限的列表")
    checked, keys, intervals = [], set(), {}
    for group in groups:
        fields = {"category", "series", "range", "operation", "count", "category_cell", "series_cell"}
        if not isinstance(group, dict) or set(group) - fields:
            raise WorkbookCandidateError("聚合组含非结构化字段")
        category, series = group.get("category"), group.get("series")
        if (not isinstance(category, str) or not 0 < len(category.strip()) <= 160
                or "series" not in group or (series is not None and not isinstance(series, str))):
            raise WorkbookCandidateError("聚合组缺少类别或系列标签")
        category, series = category.strip(), (series or "").strip()
        if len(series) > 160:
            raise WorkbookCandidateError("聚合组系列标签过长")
        address = group.get("range")
        if not isinstance(address, str) or not re.fullmatch(r"[A-Za-z]{1,3}[1-9]\d{0,4}:[A-Za-z]{1,3}[1-9]\d{0,4}", address):
            raise WorkbookCandidateError("聚合 range 必须为原表内的单列 A1:A9 区间")
        left, top, right, bottom = range_boundaries(address)
        if (left != right or left > min(MAX_COLS, sheet["max_column"])
                or not headers[-1] < top <= bottom <= min(MAX_ROWS, sheet["max_row"])):
            raise _AggregateBoundsError("聚合列区间或行范围越界")
        count = group.get("count", bottom-top+1)
        if type(count) is not int or count != bottom-top+1:
            raise _AggregateBoundsError("聚合样本数与区间长度不符")
        if group.get("operation") not in ("mean", "sum", "median", "count"):
            raise WorkbookCandidateError("聚合操作仅允许 mean、median、sum 或 count")
        key = (category.casefold(), series.casefold())
        if key in keys or any(lo <= bottom and hi >= top for lo, hi in intervals.get(left, [])):
            raise WorkbookCandidateError("聚合组重复或重复使用同一观测区间")
        keys.add(key)
        intervals.setdefault(left, []).append((top, bottom))
        clean = dict(group, category=category, series=series,
                     range=address.upper(), count=count)
        for field in ("category_cell", "series_cell"):
            if field not in group:
                continue
            cell = group[field]
            if not isinstance(cell, str) or not re.fullmatch(r"[A-Za-z]{1,3}[1-9]\d{0,4}", cell):
                raise _AggregateBoundsError("聚合组标签单元格地址无效")
            col, row, _, _ = range_boundaries(cell)
            if col > min(MAX_COLS, sheet["max_column"]) or row > min(MAX_ROWS, sheet["max_row"]):
                raise WorkbookCandidateError("聚合组标签单元格越界")
            clean[field] = cell.upper()
        checked.append(clean)
    aliases = {k: _aliases(candidate[k], k) for k in ("category_aliases", "series_aliases") if candidate.get(k)}
    for field in ("category", "series"):
        declared = {bar_tolerance.label_key(g[field]) for g in checked}
        for label, original in aliases.get(field+"_aliases", {}).items():
            target = bar_tolerance.label_key(original)
            if target in declared and target != bar_tolerance.label_key(label):
                raise _AggregateBoundsError("聚合别名指向图中另一个已声明的标签")
    return dict(candidate, groups=checked, **aliases)


def _expand_block_selection(candidate, sheet, blob):
    groups = candidate["groups"]
    fields = {"category", "series", "block_id", "operation"}
    if "header_rows" in candidate or any(not isinstance(g, dict) or set(g) != fields for g in groups):
        raise _AggregateBoundsError("观测块模式只接受 category、series、block_id、operation；请删除手写地址")
    if not 1 <= len(groups) <= 512 or any(not all(isinstance(v, str) for v in g.values()) for g in groups):
        raise WorkbookCandidateError("观测块组必须声明文本类别、系列、标识符和聚合方式")
    if "bar_structure" not in sheet and blob is not None:
        labels = {g[k] for g in groups for k in ("category", "series")}
        sheet = next(s for s in inspect_workbook(blob, bar_labels=labels) if s["sheet"] == sheet["sheet"])
    blocks = {b["block_id"]: b for b in sheet.get("bar_structure", {}).get("observation_blocks", [])}
    normalized, headers, starts = [], set(), []
    for g in groups:
        block = blocks.get(g["block_id"])
        if not block:
            raise _AggregateBoundsError("所选工作表中没有这个观测块")
        first = block["first_observation_row"]
        starts.append(first)
        headers.update(block.get("sample_size_header_rows", ()))
        headers.update(range_boundaries(h["cell"])[1] for h in block["labels_above_this_column"])
        group = {k: g[k] for k in ("category", "series", "operation")}
        group.update(range=block["range"], count=block["last_observation_row"] - first + 1)
        above = block["labels_above_this_column"]
        beside = block["labels_in_first_observation_row"]
        # A model explicitly selected this block. Retain the original labels at
        # their structural addresses, allowing time and treatment to switch roles.
        if (any(c["text"] == group["series"] for c in above)
                or any(c["text"] == group["category"] for c in beside)):
            above, beside = beside, above
        for field, cells in (("category", above), ("series", beside)):
            exact = [c for c in cells if c["text"] == group[field]]
            choices = exact or cells
            if len(choices) == 1:
                group[field+"_cell"] = choices[0]["cell"]
            else:
                raise _AggregateBoundsError("观测块的行列标签不唯一，请改用完整坐标候选")
        normalized.append(group)
    return dict(candidate, groups=normalized, header_rows=sorted(r for r in headers if r < min(starts)))


def validate_candidate(candidate, sheets, allow_internal=False, *, blob=None):
    """Validate model/user coordinates against real workbook bounds and headers."""
    if not isinstance(candidate, dict):
        raise WorkbookCandidateError("候选结构必须是对象")
    if allow_internal and "unit_source_cell" in candidate:
        # The prior result may have inferred its unit from a caption. Recheck
        # the current caption and axis in _complete_workbook on every replay.
        candidate = {k: v for k, v in candidate.items() if k not in {"unit", "unit_source_cell"}}
    if candidate.get("mode") == "rows":
        candidate = {k: v for k, v in candidate.items() if k != "mode"}
    sheet_name = candidate.get("sheet")
    sheet = next((s for s in sheets if s["sheet"] == sheet_name), None)
    if sheet is None:
        raise WorkbookCandidateError("候选工作表不存在")
    if sheet.get("unavailable_reason"):
        raise WorkbookSizeLimitError(sheet["unavailable_reason"])
    if allow_internal and (
            (candidate.get("mode") == "stated_counts" and candidate.get("unit") == "genes") or
            (candidate.get("mode") == "located_cells" and candidate.get("operation") == "color_count"
             and candidate.get("unit") == "colors")):
        # These units are assigned after extraction. Revalidate the same source
        # rule that produced them before deriving the unit again.
        candidate = {k: v for k, v in candidate.items() if k != "unit"}
    if candidate.get("mode")=="located_cells":
        if candidate not in sheet.get("bar_structure",{}).get("located_cells",[]):
            raise WorkbookCandidateError("标签和源表单元格对应关系未通过验证")
        return candidate
    if candidate.get("mode") == "gene_histogram":
        labels = candidate.get("categories")
        if (not isinstance(labels,list) or any(not isinstance(s,str) for s in labels) or
                candidate not in _bin_rules([sheet],labels,"# genes").values()):
            raise WorkbookCandidateError("分箱标签或工作表字段未能核实")
        return candidate
    if candidate.get("mode") == "record_count":
        locations = candidate.get("locations")
        if not isinstance(locations,dict) or candidate not in _record_rules([sheet],list(locations),"gene count").values():
            raise WorkbookCandidateError("记录中的类别、来源和计数列无法验证")
        return candidate
    if candidate.get("mode") == "raw_observations":
        blocks=candidate.get("blocks")
        if (set(candidate)!={"mode","blocks","sheet","reason"} or not isinstance(blocks,dict)
                or not 2<=len(blocks)<=60 or not all(isinstance(k,str) for k in blocks)):
            raise WorkbookCandidateError("重复观测位置无效")
        valid=_column_rules([sheet],[(label,"") for label in blocks])
        if candidate not in valid.values():
            raise WorkbookCandidateError("重复观测位置不符合原表结构")
        return candidate
    if candidate.get("mode") == "stated_counts":
        address = candidate.get("cell")
        names = sheet.get("bar_structure", {}).get("stated_count_cells", {})
        if (set(candidate) != {"mode", "cell", "sheet", "categories", "reason"} or
                not isinstance(address, str) or address not in names or candidate["categories"] != names[address]
                or not isinstance(candidate["reason"], str) or len(candidate["reason"]) > 300):
            raise WorkbookCandidateError("计数说明单元格与实际类别不匹配")
        return candidate
    unit = candidate.get("unit")
    reason = candidate.get("reason")
    if unit is not None and (not isinstance(unit, str) or len(unit) > 80):
        raise WorkbookCandidateError("候选单位格式无效")
    if not isinstance(reason, str) or len(reason) > 300:
        raise WorkbookCandidateError("候选复核说明必须是 300 字符以内的字符串")
    if candidate.get("mode") == "count_distinct":
        required = {"mode", "sheet", "header_row", "category_col", "id_col", "categories", "reason"}
        allowed = required | {"filter_col", "filter_equals", "unit"}
        if allow_internal:
            allowed |= {"headers", "data_start_row", "data_end_row"}
        if required-set(candidate) or set(candidate)-allowed:
            raise WorkbookCandidateError("分类计数规则含无效字段")
        row = candidate["header_row"]
        labels = candidate["categories"]
        if (type(row) is not int or not 1 <= row < sheet["max_row"] or not isinstance(labels, list)
                or not 1 <= len(labels) <= 512 or any(not isinstance(v,str) or not v.strip() or len(v)>160 for v in labels)
                or len({v.strip().casefold() for v in labels}) != len(labels)):
            raise WorkbookCandidateError("分类计数表头或图示类别无效")
        fields = ["category_col", "id_col"]
        if candidate.get("filter_col") is not None:
            fields.append("filter_col")
            if candidate.get("filter_equals") not in ("Y","Yes","TRUE"):
                raise WorkbookCandidateError("分类计数过滤条件必须为明确的肯定标记")
        elif candidate.get("filter_equals") is not None:
            raise WorkbookCandidateError("分类计数缺少过滤列")
        header = next((r for r in sheet["preview"] if r["row"] == row), {})
        cols = []
        for field in fields:
            ref = candidate[field]
            matches = [re.sub(r"\d+$", "", c["cell"]) for c in header.get("cells", [])
                       if isinstance(ref, str) and ref.strip().casefold() == c["text"].casefold()]
            cols.append(_column_index(matches[0] if len(matches) == 1 else ref, field))
        if len(set(cols)) != len(cols) or max(cols)>sheet["max_column"]:
            raise WorkbookCandidateError("分类计数列重叠或超出工作表")
        by_cell = {c["cell"]: c["text"] for c in header.get("cells", [])}
        names = [by_cell.get(f"{get_column_letter(col)}{row}", "") for col in cols]
        if (not re.fullmatch(r"(?:metabolic )?(?:class|category)|类别|分类", names[0], re.I)
                or not re.fullmatch(r"gene(?:[ _-]*(?:id|identifier|name))?|基因(?:编号|名称)?",names[1],re.I)
                or (len(names)>2 and not re.search(r"evidence|validated|verified|curated|obtained from|annotated|验证|证据",names[2],re.I))):
            raise WorkbookCandidateError("分类计数缺少可核实的基因、分类或筛选表头")
        return {**candidate, **dict(zip(fields,(get_column_letter(col) for col in cols))),
                "data_start_row": row+1, "data_end_row": sheet["max_row"], "unit":"genes",
                "headers":{"category":names[0],"value":names[1],"filter":names[2] if len(names)>2 else None}}
    if candidate.get("mode") == "aggregate":
        groups = candidate.get("groups")
        if isinstance(groups, list) and any(isinstance(g, dict) and "block_id" in g for g in groups):
            candidate = _expand_block_selection(candidate, sheet, blob)
        return _check_aggregate(candidate, sheet)
    if candidate.get("mode") == "response_percent":
        raw = {k:v for k,v in candidate.items() if k != "mode"}
        rule = validate_candidate(raw, sheets, allow_internal=allow_internal, blob=blob)
        if (rule["unit"] != "%" or rule["series_col"] or rule["value_cols"]
                or rule["headers"]["value"].casefold() != "responses"
                or rule["headers"]["category"].casefold() != "options"
                or rule["data_start_row"] != rule["header_row"]+1 or rule["data_end_row"] >= sheet["max_row"]):
            raise WorkbookCandidateError("问卷百分比需要同题的选项、回答数及合计行")
        return {**rule,"mode":"response_percent"}
    allowed = {"sheet", "header_row", "header_rows", "data_start_row", "data_end_row",
               "category_col", "series_col", "value_col", "value_cols", "unit", "reason",
               "category_aliases", "series_aliases"}
    if allow_internal:
        allowed.add("headers")
    if set(candidate) - allowed:
        raise WorkbookCandidateError("候选含非结构化字段，已拒绝模型数值/额外输出")
    try:
        header_rows = candidate.get("header_rows", [candidate.get("header_row")])
        if (not isinstance(header_rows, list) or not header_rows
                or any(type(r) is not int or r < 1 for r in header_rows)
                or sorted(set(header_rows)) != header_rows):
            raise ValueError
        header_row = header_rows[-1]
        if "header_row" in candidate and candidate["header_row"] != header_row:
            raise ValueError
        start_row = candidate["data_start_row"]
        end_row = candidate["data_end_row"]
        if any(isinstance(x, bool) or not isinstance(x, int) for x in (header_row, start_row, end_row)):
            raise ValueError
    except (KeyError, ValueError, TypeError) as exc:
        raise WorkbookCandidateError("候选行坐标必须是整数") from exc
    if not (1 <= header_row < start_row <= end_row <= sheet["max_row"] <= MAX_ROWS):
        raise WorkbookCandidateError("候选行范围越界或数据区间无效")
    cat_col = _column_index(candidate.get("category_col"), "类别")
    value_col_raw = candidate.get("value_col")
    value_cols_raw = candidate.get("value_cols")
    if value_cols_raw is not None and (not isinstance(value_cols_raw, list)
                                       or not 1 <= len(value_cols_raw) <= PREVIEW_COLS):
        raise WorkbookCandidateError("候选 value_cols 必须是 1–%d 个列坐标" % PREVIEW_COLS)
    if value_col_raw not in (None, "") and value_cols_raw:
        raise WorkbookCandidateError("候选不能同时指定 value_col 和 value_cols")
    if value_col_raw in (None, "") and not value_cols_raw:
        raise WorkbookCandidateError("候选必须指定 value_col 或 value_cols")
    value_cols = ([_column_index(c, "数值") for c in value_cols_raw]
                  if value_cols_raw else [_column_index(value_col_raw, "数值")])
    wide = bool(value_cols_raw)
    ser_raw = candidate.get("series_col")
    ser_col = None if ser_raw in (None, "") else _column_index(ser_raw, "系列")
    if wide and ser_col is not None:
        raise WorkbookCandidateError("宽表 value_cols 的列标题就是系列名，不可再指定 series_col")
    cols = [cat_col, *value_cols] + ([ser_col] if ser_col is not None else [])
    if any(c < 1 or c > sheet["max_column"] or c > MAX_COLS for c in cols):
        raise WorkbookCandidateError("候选列坐标超出工作表范围")
    if len(set(cols)) != len(cols):
        raise WorkbookCandidateError("类别、系列、数值列不能重叠或重复")
    header_map = {cell["cell"]: cell["text"] for row in sheet["preview"] for cell in row["cells"]}
    if blob is not None:
        # The AI context is budgeted, but user-confirmed / proposed coordinates
        # are checked directly against the original sheet, including later headers.
        wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=False)
        try:
            chosen = set(header_rows)
            for number, row in enumerate(wb[sheet_name].iter_rows(min_row=header_rows[0],
                                         max_row=header_row, max_col=max(cols), values_only=True), header_rows[0]):
                if number in chosen:
                    for col in cols:
                        raw = row[col - 1] if col <= len(row) else None
                        address = f"{get_column_letter(col)}{number}"
                        label = _display(raw)
                        header_map[address] = (label if isinstance(raw, str) and not label.startswith("=")
                                               and _mask_numeric_text(label) != "<numeric>" else "")
        finally:
            wb.close()
    def header(col):
        labels = [header_map.get(f"{get_column_letter(col)}{r}", "") for r in header_rows]
        return " / ".join(dict.fromkeys(label for label in labels if label))
    cat_header = header(cat_col)
    # An unlabeled category column can be identified by a textual inline label
    # alongside the first numeric observation. Verify both in the original row.
    inline_category = False
    if not cat_header and blob is not None:
        wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
        try:
            first = next(wb[sheet_name].iter_rows(min_row=start_row, max_row=start_row,
                                                  max_col=max(cols), values_only=True))
            inline = first[cat_col-1]
            if isinstance(inline, str) and inline.strip() and any(
                    _number(first[col-1]) is not None for col in value_cols):
                inline_category = True
        finally:
            wb.close()
    value_headers = {get_column_letter(col): header(col) for col in value_cols}
    series_header = header(ser_col) if ser_col is not None else None
    if not wide and not unit and re.fullmatch(r"proportion|占比|比例", next(iter(value_headers.values())), re.I):
        unit = "proportion"
    if (not cat_header and not inline_category) or any(not name for name in value_headers.values()) or (ser_col is not None and not series_header):
        raise WorkbookCandidateError("候选表头缺少可核实的列名")
    if cat_header == "<numeric>" or any(name == "<numeric>" for name in value_headers.values()):
        raise WorkbookCandidateError("候选类别/数值表头不可信")
    aliases = {k: _aliases(candidate[k], k) for k in ("category_aliases", "series_aliases")
               if candidate.get(k) not in (None, {})}
    if aliases and (("series_aliases" in aliases and not ser_col) or wide):
        raise WorkbookCandidateError("显式长表映射需要类别、系列及单一数值列")
    if "header_rows" in candidate:
        aliases["header_rows"] = header_rows
    return {**aliases, "sheet": sheet_name, "header_row": header_row,
            "data_start_row": start_row, "data_end_row": end_row,
            "category_col": get_column_letter(cat_col),
            "series_col": get_column_letter(ser_col) if ser_col else None,
            "value_col": get_column_letter(value_cols[0]) if not wide else None,
            "value_cols": [get_column_letter(c) for c in value_cols] if wide else None,
            "unit": unit, "reason": reason or "", "headers": {
                "category": cat_header,
                "value": value_headers[get_column_letter(value_cols[0])] if not wide else None,
                "value_columns": value_headers,
                "series": series_header}}


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return parse_numeric_text(str(value))


def _percent_cell(cell):
    if isinstance(cell.value, bool) or not isinstance(cell.value, (int, float)):
        return False
    # Quoted, escaped and bracketed characters do not scale the value.
    code = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|[_*].', '', cell.number_format or '')
    sections = code.split(';')
    index = 1 if cell.value < 0 and len(sections) >= 2 else 2 if cell.value == 0 and len(sections) >= 3 else 0
    return '%' in sections[index]


def _displayed_number(cell):
    number = _number(cell.value)
    if number is not None and _percent_cell(cell):
        number *= 100
        if not math.isfinite(number):
            return None
    return number


def _label_tokens(value):
    return re.findall(r"[^\W_]+|[+/\-]", str(value).casefold().replace("−", "-"))


def _label_cells(label, paired_label, cells, anchor=None):
    """Return the cells that prove a label, retaining an explicit anchor when supplied."""
    want = _label_tokens(label)
    other = _label_tokens(paired_label)
    if not want:
        return []
    for start, cell in enumerate(cells):
        text = _display(cell.value)
        tokens = _label_tokens(text)
        if not tokens:
            continue
        single = (tokens == want or (other and tokens in (want + other, other + want))
                  or (want in (["+"], ["-"]) and tokens[-1:] == want
                      and tokens.count("+") + tokens.count("-") == 1)
                  or re.fullmatch(re.escape(label) + r"_\d+", text, re.I))
        if single and (anchor is None or cell.coordinate == anchor):
            return [cell]
        joined = list(tokens)
        for end in range(start + 1, len(cells)):
            if len(joined) >= len(want):
                break
            joined.extend(_label_tokens(cells[end].value))
            if joined == want:
                match = cells[start:end+1]
                if anchor is None or any(c.coordinate == anchor for c in match):
                    return match
    return []


def _aggregate_rows(ws, candidate):
    # Read the bounded worksheet rectangle once, including any explicit label cells.
    groups = candidate["groups"]
    references = [range_boundaries(g[k]) for g in groups
                  for k in ("range", "category_cell", "series_cell") if k in g]
    left = 1
    top = min(min(r[1] for r in references), candidate["header_rows"][0])
    max_col = min(ws.max_column or MAX_COLS, MAX_COLS)
    values = list(ws.iter_rows(min_row=top, max_row=max(r[3] for r in references),
                               min_col=left, max_col=max_col))
    rows = []
    for group in groups:
        col, first, _, last = range_boundaries(group["range"])
        for row in candidate["header_rows"]:
            sample_size = re.fullmatch(r"n\s*=\s*([0-9]{1,8})", _display(values[row-top][col-left].value), re.I)
            if sample_size and int(sample_size[1]) != group["count"]:
                raise WorkbookCandidateError(f"{group['range']} 样本数与原表 n 表头不一致")
        observations = [values[r-top][col-left] for r in range(first, last+1)]
        numbers = [_displayed_number(cell) for cell in observations]
        usable = sum(x is not None for x in numbers)
        operation = group["operation"]
        reason = ""
        value = None
        if usable != group["count"]:
            reason = "观测数不符，存在空值、非有限数值或缺失公式缓存"
        else:
            aggregate = {"mean": fmean, "median": median, "sum": sum, "count": len}[operation]
            try:
                value = aggregate(numbers)
                if not math.isfinite(value):
                    raise OverflowError
            except OverflowError:
                value, reason = None, "聚合结果超过有限数值范围"
        percent_formats = [_percent_cell(cell) for cell in observations]
        if any(percent_formats) and (not all(percent_formats) or
                (operation != "count" and bar_tolerance.unit_key(candidate.get("unit")) not in ("", "%"))):
            reason = reason or "观测区间的百分数尺度与候选单位不一致"
        labels, label_cells = {}, {}
        for name in ("category", "series"):
            target = group[name]
            if name == "series" and target in ("", "单系列"):
                continue
            anchor = group.get(name+"_cell")
            label_row = first
            if anchor:
                _, label_row, _, _ = range_boundaries(anchor)
            expected = (candidate.get(name+"_aliases") or {}).get(target, target)
            other = group["series" if name == "category" else "category"]
            matched = []
            if label_row in candidate["header_rows"] and anchor:
                x, _, _, _ = range_boundaries(anchor)
                # A spanned header applies until the next occupied header in the same row.
                if x <= col and all(c.value is None for c in values[label_row-top][x:col]):
                    matched = _label_cells(expected, other, [values[label_row-top][x-left]], anchor)
            elif first <= label_row <= last:
                row_labels = [c for i, c in enumerate(values[label_row-top], left)
                              if i != col and c.value is not None and (isinstance(c.value, str) or c.coordinate == anchor)]
                matched = _label_cells(expected, other, row_labels, anchor)
                if not anchor and not matched:
                    header = [values[h-top][col-left] for h in candidate["header_rows"]
                              if values[h-top][col-left].value is not None]
                    matched = _label_cells(expected, other, header)
            if not matched:
                reason = reason or "原表标签与声明的类别或系列不符，无法核实聚合映射"
            labels[name] = " ".join(_display(c.value) for c in matched) or None
            if anchor and not matched:
                x, y, _, _ = range_boundaries(anchor)
                labels[name] = _display(values[y-top][x-left].value) or None
            label_cells[name] = ", ".join(c.coordinate for c in matched) or anchor
        unit = candidate.get("unit") or ("%" if all(percent_formats) and operation != "count" else None)
        rows.append({"category": group["category"], "series": group["series"], "unit": unit,
                     "source_category": labels.get("category"), "source_series": labels.get("series"),
                     "value": value, "source_sheet": ws.title, "sample_count": usable,
                     **({"raw_values": [c.value for c in observations], "value_scale": "excel_percent_x100"} if any(percent_formats) else {}),
                     "source_cell": f"{ws.title}!{group['range']} ({operation}, n={usable})",
                     "category_cell": label_cells.get("category"), "series_cell": label_cells.get("series"),
                     "status": "review" if reason else "ready", "reason": reason})
    return candidate, rows, all(r["status"] == "ready" for r in rows)


def extract_standard_rows(blob, candidate, sheets):
    candidate = validate_candidate(candidate, sheets, allow_internal=True, blob=blob)
    formulas, values = _open_pair(blob)
    rows, complete = [], True
    try:
        fws = formulas[candidate["sheet"]]
        vws = values[candidate["sheet"]]
        if candidate.get("mode")=="located_cells":
            repeat=candidate["operation"]=="observations"
            sum_cells = candidate["operation"] == "species_cell_sum"
            unit=candidate.get("unit") or ("colors" if candidate["operation"]=="color_count" else "")
            for label,ref in candidate["locations"].items():
                cells=[dict(source_sheet=vws.title,source_cell=address,value=_displayed_number(vws[address]))
                       for address in ref["values"]]
                ok=all(x["value"] is not None for x in cells)
                if sum_cells:
                    ok = ok and all(x["value"] >= 0 and float(x["value"]).is_integer() for x in cells)
                value = None if repeat or not ok else (sum(x["value"] for x in cells) if sum_cells else cells[0]["value"])
                address = ", ".join(ref["values"])
                if candidate["operation"] == "parameter_columns" and len(cells) > 1:
                    value = None
                if candidate["operation"] == "relative_control":
                    numerator, denominator = (c["value"] for c in cells)
                    ok = ok and denominator > 0
                    value = numerator / denominator if ok else None
                    address = " / ".join(ref["values"])
                if candidate["operation"]=="survey_phase":
                    numerator, denominator = (c["value"] for c in cells)
                    if not ok or denominator <= 0 or not 0 <= numerator <= denominator or not all(float(c["value"]).is_integer() for c in cells):
                        raise WorkbookCandidateError("问卷人数或合计无效")
                    value = 100*numerator/denominator
                    address = " / ".join(ref["values"])
                rows.append(dict(category=ref.get("category",label),series=ref.get("series",""),source_sheet=vws.title,
                                 source_cell=address,category_cell=ref.get("label_cell"),
                                 value=value,unit=unit,
                                 status="ready" if ok else "review",reason="" if ok else "原单元格缺少可读数值",
                                 **({"source_observations":cells} if repeat else {})))
            if candidate["operation"]=="survey_phase":
                refs=list(candidate["locations"].values())
                total=_displayed_number(vws[refs[0]["values"][1]])
                if sum(_displayed_number(vws[r["values"][0]]) for r in refs)!=total:
                    raise WorkbookCandidateError("同题选项人数之和与合计不一致")
            return candidate,rows,all(r["status"]=="ready" for r in rows)
        if candidate.get("mode") == "gene_histogram":
            ids=column_index_from_string(candidate["id_col"])-1
            counts=column_index_from_string(candidate["bin_col"])-1
            membership={}
            bins={label:[] for label in candidate["categories"]}
            for i,record in enumerate(vws.iter_rows(min_row=candidate["header_row"]+1,max_col=max(ids,counts)+1,
                                                    values_only=True),candidate["header_row"]+1):
                identifier, number = _display(record[ids]), _number(record[counts])
                if not identifier and record[counts] is None:
                    continue
                if not identifier or number is None or number<1 or int(number)!=number:
                    raise WorkbookCandidateError("基因或分箱原始数值缺失，无法完整计数")
                label=str(int(number)) if number<len(bins) else candidate["categories"][-1]
                if identifier in membership:
                    if membership[identifier]!=label:
                        raise WorkbookCandidateError("同一基因落入不同分箱")
                    continue
                membership[identifier]=label
                bins[label].append(i)
            if not all(bins.values()):
                raise WorkbookCandidateError("源表未覆盖图中全部非空分箱")
            for name,indices in bins.items():
                rows.append(dict(category=name,series="",unit="genes",value=len(indices),source_sheet=vws.title,
                                 source_cell=_address_ranges(candidate["bin_col"],indices),
                                 category_cell=candidate["bin_col"]+str(candidate["header_row"]),
                                 status="ready",reason=""))
            return candidate,rows,True
        if candidate.get("mode") == "record_count":
            headers = _delimited_fields(vws["A1"].value)
            wanted = {cell:name for name,cell in candidate["locations"].items()}
            for (cell,) in vws.iter_rows(min_row=2,min_col=1,max_col=1):
                if getattr(cell,"coordinate",None) not in wanted:
                    continue
                name = wanted[cell.coordinate]
                fields = _delimited_fields(cell.value)
                if (len(fields)!=len(headers) or fields[headers.index("Description")]!=name
                        or not re.fullmatch(r"\d+", fields[headers.index("Count")])):
                    raise WorkbookCandidateError("记录 Count 字段或 Description 与来源不符")
                count = int(fields[headers.index("Count")])
                rows.append(dict(category=name,series="",unit="genes",value=count,source_sheet=vws.title,
                                 source_cell=cell.coordinate,category_cell=cell.coordinate,status="ready",reason=""))
            if len(rows)!=len(wanted):
                raise WorkbookCandidateError("记录原单元格缺失")
            return candidate,rows,True
        if candidate.get("mode") == "raw_observations":
            for label,block in candidate["blocks"].items():
                if not _observation_label(vws[block["header_cell"]].value,label):
                    raise WorkbookCandidateError("原始观测列名无法与图标签唯一对应")
                col,top,_,bottom=range_boundaries(block["range"])
                cells=[]
                for (cell,) in vws.iter_rows(min_row=top,max_row=bottom,min_col=col,max_col=col):
                    n=_displayed_number(cell)
                    if n is None:
                        raise WorkbookCandidateError("重复观测区间含不可读单元格")
                    cells.append(dict(source_sheet=vws.title,source_cell=cell.coordinate,value=n))
                rows.append(dict(category=label,series="",source_sheet=vws.title,source_cell=block["range"],
                                 source_observations=cells,category_cell=block["header_cell"],value=None,
                                 status="ready",unit="",reason="原始观测"))
            from .bar_source_layouts import verified_treatment_means
            means = verified_treatment_means(vws, rows)
            for row in rows:
                if row["category"] in means:
                    row["source_treatment_mean"] = means[row["category"]]
            return candidate,rows,True
        if candidate.get("mode") == "stated_counts":
            address = candidate["cell"]
            counts = _stated_gene_counts(vws[address].value, candidate["categories"])
            if not counts:
                raise WorkbookCandidateError("源单元格未逐项列明唯一计数")
            rows = [{"category": name, "series": "", "value": n, "numeric_value": n, "unit": "genes",
                     "source_sheet": vws.title, "source_cell": address, "category_cell": address,
                     "status": "ready", "reason": ""} for name,n in counts.items()]
            return candidate, rows, True
        if candidate.get("mode") == "count_distinct":
            return _count_memberships(vws, candidate)
        if candidate.get("mode") == "aggregate":
            return _aggregate_rows(vws, candidate)
        categories = {_alias_key(v): k for k, v in candidate.get("category_aliases", {}).items()}
        series_names = {_alias_key(v): k for k, v in candidate.get("series_aliases", {}).items()}
        found_categories, found_series = set(), set()
        cat_col = column_index_from_string(candidate["category_col"])
        value_cols = ([column_index_from_string(c) for c in candidate["value_cols"]]
                      if candidate.get("value_cols") else
                      [column_index_from_string(candidate["value_col"])])
        ser_col = column_index_from_string(candidate["series_col"]) if candidate["series_col"] else None
        cols = [cat_col, *value_cols] + ([ser_col] if ser_col else [])
        min_col, max_col = min(cols), max(cols)
        f_iter = fws.iter_rows(min_row=candidate["data_start_row"], max_row=candidate["data_end_row"],
                               min_col=min_col, max_col=max_col)
        v_iter = vws.iter_rows(min_row=candidate["data_start_row"], max_row=candidate["data_end_row"],
                               min_col=min_col, max_col=max_col)
        header_labels = candidate.get("headers") or {}
        normalize_label = lambda value: _display(value).strip().casefold()
        header_keys = {normalize_label(header_labels.get(name)) for name in ("category", "series", "value")
                       if header_labels.get(name)}
        for row_idx, (frow, vrow) in enumerate(zip(f_iter, v_iter), candidate["data_start_row"]):
            def at(row, col):
                return row[col - min_col]
            cat_cell = at(frow, cat_col)
            cat_value = at(vrow, cat_col).value
            category = _display(cat_value)
            if isinstance(cat_cell.value, str) and cat_cell.value.startswith("=") and cat_value is None:
                category = ""
            series_value = at(vrow, ser_col).value if ser_col else None
            series_long = _display(series_value)
            category_key = _alias_key(category)
            series_key = _alias_key(series_long)
            if (categories and category_key not in categories) or (series_names and series_key not in series_names):
                continue
            found_categories.add(category_key)
            found_series.add(series_key)
            for value_col in value_cols:
                value_cell = at(frow, value_col)
                raw_value = at(vrow, value_col).value
                wide = bool(candidate.get("value_cols"))
                series = candidate["headers"]["value_columns"][get_column_letter(value_col)] if wide else series_long
                data_labels = (cat_value, raw_value, series)
                repeated_header = any(normalize_label(value) in header_keys
                                      for value in data_labels if value is not None)
                if _is_title_or_summary(cat_value):
                    reason = "类别文本疑似标题/摘要/汇总行"
                else:
                    reason = "数据范围包含重复表头/标题行" if repeated_header else ""
                if isinstance(cat_cell.value, str) and cat_cell.value.startswith("=") and cat_value is None:
                    reason = "类别公式没有缓存结果"
                if isinstance(value_cell.value, str) and value_cell.value.startswith("=") and raw_value is None:
                    reason = reason or "公式没有缓存结果，未补值"
                    value = None
                else:
                    value = _displayed_number(at(vrow, value_col))
                    if _percent_cell(at(vrow, value_col)) and bar_tolerance.unit_key(candidate["unit"]) not in ("", "%"):
                        reason = reason or "单元格显示百分数，候选单位与百分数尺度不一致"
                    if value is None:
                        reason = reason or ("数值为空" if raw_value is None
                                            else "数值单元格不是可读数字（可能为标题/注释）")
                if not category:
                    reason = reason or "类别为空"
                if ser_col is not None and not series:
                    reason = reason or "系列为空"
                complete = complete and not reason
                rows.append({"category": categories.get(category_key, category),
                             "series": series_names.get(series_key, series), "value": value,
                             "source_category": cat_value if isinstance(cat_value, str) else category,
                             "source_series": series_value if isinstance(series_value, str) else series,
                             "unit": candidate["unit"] or ("%" if _percent_cell(at(vrow, value_col)) else None),
                             "source_sheet": candidate["sheet"],
                             "source_cell": "%s%d" % (get_column_letter(value_col), row_idx),
                             **({"raw_value": raw_value, "number_format": at(vrow, value_col).number_format,
                                 "value_scale": "excel_percent_x100"} if _percent_cell(at(vrow, value_col)) else {}),
                             "category_cell": "%s%d" % (get_column_letter(cat_col), row_idx),
                             "series_cell": ("%s%d" % (get_column_letter(value_col), candidate["header_row"])
                                             if wide else ("%s%d" % (get_column_letter(ser_col), row_idx)
                                                           if ser_col else None)),
                             "status": "ready" if not reason else "review", "reason": reason})
        if categories.keys() - found_categories or series_names.keys() - found_series:
            raise WorkbookCandidateError("候选中的类别/系列别名在指定源表范围内没有精确匹配")
        if candidate.get("mode") == "response_percent":
            end = candidate["data_end_row"] + 1
            total_cell = vws[f"{candidate['value_col']}{end}"]
            total = _number(total_cell.value)
            if (_display(vws[f"{candidate['category_col']}{end}"].value).casefold() != "total"
                    or total is None or total <= 0 or int(total) != total or not complete
                    or len(rows) != end-candidate["data_start_row"]
                    or any(r["value"] is None or r["value"] < 0 or int(r["value"]) != r["value"] for r in rows)
                    or sum(r["value"] for r in rows) != total):
                raise WorkbookCandidateError("问卷选项人数与同题合计不符，无法验证百分比")
            for r in rows:
                r.update(raw_value=r["value"], value=100*r["value"]/total,
                         source_cell=f"{r['source_cell']} / {total_cell.coordinate}", value_scale="percent_of_total")
    finally:
        formulas.close()
        values.close()
    return candidate, rows, complete


def _count_memberships(ws, rule):
    """Count each ID once per exact class token, retaining the source rows for audit."""
    category = column_index_from_string(rule["category_col"])-1
    entity = column_index_from_string(rule["id_col"])-1
    flag = column_index_from_string(rule["filter_col"])-1 if rule.get("filter_col") else None
    labels = {s.strip().casefold(): s for s in rule["categories"]}
    members = {s: {} for s in labels.values()}
    seen_labels = set()
    incomplete = set()
    included = 0
    for i, row in enumerate(ws.iter_rows(min_row=rule["data_start_row"], max_row=rule["data_end_row"],
                                       max_col=max(category,entity,flag or 0)+1, values_only=True),rule["data_start_row"]):
        tokens = {v.strip().casefold() for v in re.split(r"[,;，；]", _display(row[category]))}
        seen_labels.update(tokens & labels.keys())
        if flag is not None:
            marker = _display(row[flag]).strip().casefold()
            if marker not in {"y", "yes", "true"}:
                continue
        included += 1
        for key in tokens & labels.keys():
            ident = _display(row[entity])
            if ident:
                members[labels[key]].setdefault(ident, i)
            else:
                incomplete.add(labels[key])
    if seen_labels != labels.keys():
        raise WorkbookCandidateError("分类列不能覆盖图中全部类别")
    if not included:
        raise WorkbookCandidateError("源表没有符合所提计数条件的记录")
    rows = []
    for label, ids in members.items():
        rows.append({"category":label, "series":"", "value":len(ids), "unit":"genes", "source_sheet":ws.title,
                     "source_cell":", ".join(f"{rule['id_col']}{i}" for i in ids.values()),
                     "category_cell":f"{rule['category_col']}{rule['header_row']}", "source_rows":list(ids.values()),
                     "source_category":label, "status":"review" if label in incomplete else "ready",
                     "reason":"计数记录缺少基因标识" if label in incomplete else ""})
    return rule, rows, not incomplete


def standard_csv(rows):
    import csv
    import io as _io
    out = _io.StringIO(newline="")
    writer = csv.writer(out)
    columns = ("category", "series", "value", "unit", "source_sheet", "source_cell",
               "category_cell", "series_cell", "status", "reason", "source_category", "source_series",
               "raw_value", "raw_values", "number_format", "value_scale", "source_rows")
    if any("statistic" in row for row in rows):
        columns += ("statistic",)
    writer.writerow(list(columns))
    for row in rows:
        writer.writerow([row.get(k, "") if row.get(k) is not None else "" for k in columns])
    return out.getvalue()


def propose_candidates(blob, chart_labels, chart_unit, provider_id=None, *,
                       chart_title="未知", chart_series=None, chart_types=None,
                       value_axis_title="未知", chart_keys=None, facet_labels=None, panel_label=None, selected_sheet=None):
    bar_labels = (set(chart_labels) | set(chart_series or [])
                  if set(chart_types or ()) & {"bar", "grouped_bar", "stacked_bar"} else None)
    sheets = inspect_workbook(blob, chart_labels=bar_labels or chart_labels, bar_labels=bar_labels,
                             facet_labels=facet_labels, facet_axis=value_axis_title,
                             bar_keys=chart_keys if bar_labels is not None else None, bar_title=chart_title)
    if selected_sheet:
        sheets = [sheet for sheet in sheets if sheet['sheet'] == selected_sheet]
        if not sheets:
            raise WorkbookCandidateError('所选工作表不存在或无法预览')
    provider = providers.get_config(provider_id)
    if not provider:
        raise WorkbookCandidateError("所选供应商模型配置不可用")
    key = providers.get_api_key(provider["id"])
    if not key and provider["id"] != "codex-session":
        raise WorkbookCandidateError("AI 工作簿判断不可用：所选供应商尚未配置 API Key")
    messages = [{"role": "system", "content": "你是工作簿结构定位器。只输出符合用户 schema 的 JSON；不读数、不算数、不把任何数字作为标准值。"},
                {"role": "user", "content": _prompt(
                    sheets, chart_labels, chart_unit, chart_title,
                    chart_series=chart_series, chart_types=chart_types,
                    value_axis_title=value_axis_title, chart_keys=chart_keys, panel_label=panel_label)}]
    try:
        parsed = _request_structure(provider, key, messages)
        if any(isinstance(c, dict) and c.get("mode") == "response_percent" for c in parsed["candidates"]):
            raise WorkbookCandidateError("问卷统计需选择已验证的题干和完整合计范围")
        measures = _measure_directory(sheets,chart_labels,chart_title,value_axis_title) if bar_labels is not None else {}
        matrices = _matrix_rules(sheets, chart_keys, value_axis_title) if not measures and bar_labels is not None else {}
        inventory = (measures or matrices or _caption_rules(sheets, chart_labels, value_axis_title)
                     or _located_rules(sheets,chart_labels,chart_title,value_axis_title)
                     or _bin_rules(sheets,chart_labels,value_axis_title)
                     or _record_rules(sheets, chart_labels, value_axis_title)
                     or (_column_rules(sheets,chart_keys) if not _explicit_statistic(chart_title,value_axis_title) else {})
                     or _response_rules(sheets, chart_labels, chart_unit, chart_title)
                     or _inventory_rules(sheets, chart_labels, value_axis_title)) if bar_labels is not None else {}
        if inventory:
            rules = []
            for item in parsed["candidates"]:
                if isinstance(item, dict) and set(item) == {"rule_id"}:
                    ident = item["rule_id"]
                    if not isinstance(ident, str) or ident not in inventory:
                        raise WorkbookCandidateError("AI 提出的统计规则不在源表目录中")
                    rules.append(inventory[ident])
                else:
                    if measures:
                        raise WorkbookCandidateError("图上度量有已验证的单元格目录，模型未选中有效目录项")
                    rules.append(item)
            parsed = {**parsed, "candidates": rules}
            if len(measures)>1 and all(r["operation"]=="parameter_columns" for r in measures.values()):
                parsed = {"candidates":list(measures.values()), "review_reason":"两张工作表都含这些方法、参数与系列缩写；图中未列出使用哪套算法版本。"}
            # The model may decline to infer an aggregate or a dataset. The
            # verified addresses still identify the records behind the labels.
            # Preserve those references independently of any numerical score.
            if (not rules and all(r.get("mode") in ("raw_observations","located_cells","record_count","gene_histogram")
                                  for r in inventory.values())):
                parsed = {"candidates":list(inventory.values()),
                          "review_reason":"已按图上标签定位以下原始单元格，模型未确认唯一的可比统计量。"}
            if len(inventory)==1 and all(r.get("mode")=="raw_observations" for r in inventory.values()):
                expected = next(iter(inventory.values()))
                if rules and all(r.get("sheet")==expected["sheet"] for r in rules if isinstance(r,dict)):
                    parsed["candidates"]=[expected]
            # A shared schema locates the cells but does not identify a dataset.
            # Keep all matching matrices available for comparison of their labels.
            if len(matrices)>1 and all(r.get("value_cols") or not r.get("series_col") for r in matrices.values()):
                parsed = {**parsed, "candidates":_covered_matrices(matrices,rules,sheets,chart_title)}
        elif bar_labels is not None and (not parsed["candidates"] or parsed.get("review_reason")):
            direct, uncertain = _simple_bar_subsets(blob, sheets, chart_keys, value_axis_title, chart_unit, panel_label)
            def same_structure(item):
                return (isinstance(item, dict) and not any(item.get(k) for k in (
                        "mode", "groups", "value_cols", "series_col", "series_aliases"))
                        and isinstance(item.get("category_aliases") or {}, dict)
                        and all(k == v for k, v in (item.get("category_aliases") or {}).items())
                        and any(all(item.get(k) == rule[k] for k in ("sheet", "header_row", "category_col", "value_col"))
                                for rule in direct))
            if direct and all(same_structure(item) for item in parsed["candidates"]):
                reason = parsed.get("review_reason")
                if uncertain:
                    reason = "已定位单元格，但分组条件、重复标签或未查全的区域使整图来源不能唯一确定。"
                elif len(direct) == 1 and _coverage_only(reason):
                    reason = None  # Missing labels are shown per bar, not a reason to discard the others.
                elif len(direct) > 1:
                    reason = reason or "多张工作表对应同一度量和类别，数据来源不唯一。"
                parsed = {"candidates": direct, "review_reason": reason}
        return _validated_proposals(parsed, sheets, blob, chart_labels, chart_series, chart_keys, bar_labels is not None, panel_label)
    except WorkbookCandidateError as exc:
        structural_errors = ("缺少可核实的列名", "候选复核说明必须是", "候选必须指定 value_col")
        if bar_labels is None or not (isinstance(exc, _AggregateBoundsError) or
                                      any(text in str(exc) for text in structural_errors)):
            raise
    # Send only the same masked input and fixed feedback. A rejected model response
    # may itself contain sensitive text or fabricated numbers; never replay it.
    feedback = ("上次规则未通过原表结构检查。请检查普通行是否有重复类别/系列键、复合类别或重复观测。仅在图表语义支持时提出聚合及操作。核对每根柱的标签和组合。优先改用 block_id 模式，仅选择下文 observation_blocks 里本表已列出的 ID。"
                "不要附加或猜测单元格地址。若确实需要完整坐标："
                "range 原样覆盖首尾观测行，count 等于末行减首行加一；header_rows 中最后一行必须在首行之前。"
                "同一行上标签与观测值并排时，该行是观测行。需要消歧时返回多个候选及说明。重新输出完整纯结构 JSON。")
    retry_messages = [messages[0], {"role": "user", "content": feedback + "\n" + messages[1]["content"]}]
    corrected = _request_structure(provider, key, retry_messages)
    try:
        return _validated_proposals(corrected, sheets, blob, chart_labels, chart_series, chart_keys, True, panel_label)
    except _DuplicateRowKeys:
        return sheets, [], "AI 重提后普通行规则仍有重复类别/系列键。请确认复合类别或重复观测的原表区域与聚合方式。"


def _request_structure(provider, key, messages):
    response = ai.structure_chat(provider, key, messages, OUTPUT_MAX_TOKENS)
    if not response.get("ok"):
        error = response.get("error")
        if not isinstance(error, str) or not error:
            error = "供应商不可用"
        # Provider messages are untrusted and can accidentally echo credentials.
        safe_error = (error.replace(key, "[已隐藏]") if key else error)[:300]
        if ai.unsupported_parameter(error, "thinking"):
            raise WorkbookCandidateError(
                "ecloud 不支持禁用 thinking 参数，已安全停止；未切换到思考模式")
        if ai.unsupported_parameter(error, "response_format"):
            raise WorkbookCandidateError(
                "所选供应商不支持 JSON object response_format，且兼容回退未成功；未读取或猜测工作簿数值")
        raise WorkbookCandidateError("AI 工作簿判断失败：%s" % safe_error)
    content = response.get("content")
    finish_reason = str(response.get("finish_reason") or "").casefold()
    if finish_reason in {"length", "max_tokens", "max_output_tokens", "token_limit",
                         "token_limit_exceeded", "output_limit"} or not isinstance(content, str) or not content.strip():
        raise WorkbookCandidateError(
            "AI 表格结构判断输出被截断或为空；请缩小工作簿/区域后重试，或选择人工候选")
    parsed = ai.extract_json(content)
    if parsed is None:
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            raise WorkbookCandidateError("AI 返回内容不是有效 JSON；请重试或选择人工候选")
    if (not isinstance(parsed, dict) or not isinstance(parsed.get("candidates"), list)
            or set(parsed) - {"candidates", "review_reason"}):
        raise WorkbookCandidateError("AI 未返回纯结构候选，已拒绝额外字段/可能的模型数值")
    review_reason = parsed.get("review_reason")
    if review_reason is not None:
        if not isinstance(review_reason, str):
            raise WorkbookCandidateError("AI review_reason 必须是字符串或 null")
        if len(review_reason) > 300:
            parsed["review_reason"] = review_reason[:299] + "…"
    if len(parsed["candidates"]) > 5:
        raise WorkbookCandidateError("AI 返回候选过多，已拒绝；请缩小工作簿范围")
    return parsed


def validate_group_coverage(candidate, chart_keys):
    if not candidate.get("groups") or chart_keys is None:
        return
    def pair(category, series):
        return (category, "" if series in (None, "", "单系列") else series)
    expected = {pair(c, s) for c, s in chart_keys if c not in (None, "", "未知") and s != "未知"}
    proposed = {pair(g["category"], g["series"]) for g in candidate["groups"]}
    complete_labels = all(c not in (None, "", "未知") and s != "未知" for c, s in chart_keys)
    if not expected.issubset(proposed) or (complete_labels and proposed != expected):
        raise _AggregateBoundsError("聚合规则未覆盖图中实际出现的类别/系列组合")


def _validated_proposals(parsed, sheets, blob, chart_labels, chart_series, chart_keys=None, check_rows=False, panel_label=None):
    valid, rejected = [], []
    for raw in parsed["candidates"]:
        try:
            candidate = validate_candidate(raw, sheets, blob=blob)
            validate_figure_panel(blob, candidate, sheets, panel_label)
            if candidate.get("mode") == "count_distinct" and (
                    set(candidate["categories"]) != set(chart_labels or ())
                    or any(s not in (None, "", "单系列") for _, s in chart_keys or ())):
                raise _AggregateBoundsError("分类计数未覆盖单系列图的全部实际类别")
            for key, known in (("category_aliases", chart_labels), ("series_aliases", chart_series)):
                if known and set(candidate.get(key, {})) - set(known):
                    raise WorkbookCandidateError("别名包含图上没有的类别或系列")
            for group in candidate.get("groups", []):
                if ((chart_labels and group["category"] not in chart_labels)
                        or (chart_series and group["series"] not in chart_series)):
                    raise WorkbookCandidateError("重复观测的组标签与图上类别或系列不一致")
            groups = candidate.get("groups")
            if groups and (set(chart_labels or []) - {g["category"] for g in groups}
                           or set(chart_series or []) - {g["series"] for g in groups}):
                raise _AggregateBoundsError("单个聚合候选未覆盖整图；请将全部柱的观测块放入一个 groups 数组")
            validate_group_coverage(candidate, chart_keys)
            if check_rows:
                _, rows, _ = extract_standard_rows(blob, candidate, sheets)
                if groups:
                    if any("聚合映射" in r["reason"] for r in rows):
                        raise _AggregateBoundsError("源表标签不能证明所提聚合映射")
                else:
                    keys = [(bar_tolerance.label_key(r["category"]), bar_tolerance.label_key(r["series"])) for r in rows]
                    if len(set(keys)) != len(keys):
                        raise _DuplicateRowKeys("普通行规则存在重复类别/系列键，请重提复合类别或重复观测聚合规则")
            if candidate not in valid:
                valid.append(candidate)
        except WorkbookCandidateError as exc:
            rejected.append(exc)
    if rejected:
        # Keep ambiguity visible: never use a subset of a mixed valid/invalid response.
        error_type = (_AggregateBoundsError if all(isinstance(e, _AggregateBoundsError) for e in rejected)
                      else WorkbookCandidateError)
        if all(isinstance(e, _DuplicateRowKeys) for e in rejected):
            error_type = _DuplicateRowKeys
        raise error_type("AI 候选坐标校验失败，已拒绝全部建议：%s" % rejected[0])
    if not valid:
        detail = parsed.get("review_reason")
        if not isinstance(detail, str) or not detail:
            detail = "AI 未找到可信数据区域"
        raise WorkbookCandidateError("需要人工复核：%s" % detail[:240])
    return sheets, valid, parsed.get("review_reason") if isinstance(parsed.get("review_reason"), str) else None
