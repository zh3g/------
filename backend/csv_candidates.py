"""AI-assisted CSV structure proposals; source values are always read by Python.

Public flow: ``inspect_csv(blob, source_name)`` -> ``propose_candidates(...)`` ->
user selects one candidate -> ``extract_standard_rows(blob, candidate, source_name)``.
AI receives only a bounded, numeric-masked preview; extracted ``raw_value`` is copied
verbatim from the original CSV record and accompanied by filename/record/column provenance.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re

from . import ai, providers

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20_000
MAX_COLS = 60
PREVIEW_ROWS = 80
PREVIEW_COLS = 24
MAX_CANDIDATES = 5
DELIMITERS = (",", "\t", ";")


class CsvCandidateError(ValueError):
    """Invalid, unsafe, or unsupported CSV input/candidate."""


def _decode(blob):
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        raise CsvCandidateError("请上传非空 CSV 文件")
    if len(blob) > MAX_BYTES:
        raise CsvCandidateError("CSV 文件超过大小上限（5 MiB）")
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return bytes(blob).decode(encoding, errors="strict"), encoding
        except UnicodeDecodeError:
            continue
    raise CsvCandidateError("CSV 编码无法识别，请另存为 UTF-8 后重试")


def _dialect(text):
    sample = "\n".join(text.splitlines()[:30])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="\t,;")
        delimiter = dialect.delimiter
    except csv.Error:
        counts = {d: [line.count(d) for line in sample.splitlines() if line.strip()]
                  for d in DELIMITERS}
        scores = {d: (sum(n > 0 for n in values), sum(values)) for d, values in counts.items()}
        best = max(scores.values()) if scores else (0, 0)
        winners = [d for d, score in scores.items() if score == best and score != (0, 0)]
        if len(winners) != 1:
            raise CsvCandidateError("CSV 分隔符无法可靠识别，需人工复核")
        delimiter = winners[0]
    if delimiter not in DELIMITERS:
        raise CsvCandidateError("CSV 分隔符不受支持")
    return delimiter


def _mask(text):
    """Mask numeric strings, including numeric labels, before any AI call."""
    value = str(text).strip()
    if not value:
        return ""
    # A CSV field with any digit is conservatively masked to avoid leaking embedded values.
    value = re.sub(r"[+-]?(?:\d+(?:[.,]\d+)*(?:[eE][+-]?\d+)?|\.\d+)%?", "<numeric>", value)
    return value[:120]


def inspect_csv(blob, source_name="source.csv"):
    """Parse bounded CSV and return only numeric-masked structural preview."""
    text, encoding = _decode(blob)
    delimiter = _dialect(text)
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        rows = []
        width = 0
        for row in reader:
            if len(rows) >= MAX_ROWS:
                raise CsvCandidateError("CSV 行数超过上限（最多 %d 行）" % MAX_ROWS)
            if len(row) > MAX_COLS:
                raise CsvCandidateError("CSV 列数超过上限（最多 %d 列）" % MAX_COLS)
            width = max(width, len(row))
            rows.append(row)
    except CsvCandidateError:
        raise
    except (csv.Error, UnicodeError) as exc:
        raise CsvCandidateError("CSV 损坏或引号格式无效") from exc
    if not rows or not width:
        raise CsvCandidateError("CSV 中没有可读取的内容")
    preview = []
    for index, row in enumerate(rows[:PREVIEW_ROWS], 1):
        cells = [{"column": i + 1, "text": _mask(cell)}
                 for i, cell in enumerate(row[:PREVIEW_COLS]) if cell != ""]
        preview.append({"row": index, "cells": cells})
    # Do not expose raw filename/path or decoded source data beyond these masked fields.
    return {"source_name": str(source_name).replace("\\", "/").rsplit("/", 1)[-1][:255],
            "encoding": encoding, "delimiter": delimiter, "row_count": len(rows),
            "max_column": width, "preview": preview, "_rows": rows}


def _prompt(info, chart_labels=None, chart_unit=None):
    from .workbook_candidates import masked_preview_rows
    context = {k: info[k] for k in ("encoding", "delimiter", "row_count", "max_column", "preview")}
    context["preview"] = masked_preview_rows(info["preview"])
    return (
        "只识别最可能对应图表的 CSV 表头和数据区域，返回严格 JSON。预览中所有数字均已遮蔽；"
        "不得猜测、生成、计算或输出任何标准数值。只提表头行、类别/系列/数值列、单位和数据范围。"
        "schema: {\"candidates\":[{\"header_row\":整数,\"data_start_row\":整数,"
        "\"data_end_row\":整数,\"category_col\":正整数,\"series_col\":正整数或null,"
        "\"value_col\":正整数,\"unit\":字符串或null,\"reason\":字符串}],"
        "\"review_reason\":字符串或null}。行号列号均为原 CSV 的 1-based 记录/列号；"
        "最多 5 个候选；不确定、单位未知或有多个可能区域时不要强选，说明需要复核。"
        "<numeric> 是遮蔽标记。图表类别参考：%s；图表单位参考：%s。\nCSV结构：%s" %
        (json.dumps([_mask(label) for label in (chart_labels or [])], ensure_ascii=False),
          json.dumps(chart_unit, ensure_ascii=False),
         json.dumps(context, ensure_ascii=False, separators=(",", ":"))))


def validate_candidate(candidate, info):
    if not isinstance(candidate, dict):
        raise CsvCandidateError("候选结构必须是对象")
    allowed = {"header_row", "data_start_row", "data_end_row", "category_col", "series_col", "value_col", "unit", "reason"}
    internal = {"headers", "delimiter"}
    if set(candidate) - allowed - internal:
        raise CsvCandidateError("候选含非结构化字段/额外字段，已拒绝模型数值输出")
    def integer(field):
        value = candidate.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            raise CsvCandidateError("候选行列坐标必须是整数")
        return value
    header, start, end = (integer(k) for k in ("header_row", "data_start_row", "data_end_row"))
    if not (1 <= header < start <= end <= info["row_count"] <= MAX_ROWS):
        raise CsvCandidateError("候选行范围越界或数据区间无效")
    cat, val = integer("category_col"), integer("value_col")
    ser = candidate.get("series_col")
    if ser is not None and (isinstance(ser, bool) or not isinstance(ser, int)):
        raise CsvCandidateError("系列列坐标必须是整数或 null")
    cols = [cat, val] + ([ser] if ser is not None else [])
    if any(c < 1 or c > info["max_column"] or c > MAX_COLS for c in cols):
        raise CsvCandidateError("候选列坐标超出 CSV 范围")
    if len(set(cols)) != len(cols):
        raise CsvCandidateError("类别、系列、数值列不能重叠")
    row = info["_rows"][header - 1]
    if any(c > len(row) or not row[c - 1].strip() for c in cols):
        raise CsvCandidateError("候选表头单元格为空")
    unit, reason = candidate.get("unit"), candidate.get("reason")
    if unit is not None and (not isinstance(unit, str) or len(unit) > 80):
        raise CsvCandidateError("候选单位格式无效")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 300):
        raise CsvCandidateError("候选复核说明格式无效")
    result = {"header_row": header, "data_start_row": start, "data_end_row": end,
              "category_col": cat, "series_col": ser, "value_col": val,
              "unit": unit.strip() if isinstance(unit, str) and unit.strip() else None,
              "reason": reason or "", "headers": {"category": row[cat - 1].strip(),
              "series": row[ser - 1].strip() if ser is not None else None,
              "value": row[val - 1].strip()}, "delimiter": info["delimiter"]}
    if ("headers" in candidate and candidate["headers"] != result["headers"]
            or "delimiter" in candidate and candidate["delimiter"] != result["delimiter"]):
        raise CsvCandidateError("候选来源表头/分隔符与原 CSV 不一致")
    return result


def parse_numeric_text(text):
    if not isinstance(text, str) or not text.strip() or text.lstrip().startswith("="):
        return None
    value = text.strip().replace("−", "-").replace("％", "%")
    if "," in value:
        if not re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?(?:[Ee][+-]?\d+)?%?", value):
            return None
        value = value.replace(",", "")
    if value.endswith("%"):
        value = value[:-1].strip()
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
        return None
    try:
        number = float(value)
        if not math.isfinite(number):
            return None
        return int(value) if re.fullmatch(r"[+-]?\d+", value) else number
    except (TypeError, ValueError, OverflowError):
        return None


def extract_standard_rows(blob, candidate, source_name="source.csv", info=None):
    info = info or inspect_csv(blob, source_name)
    selected = validate_candidate(candidate, info)
    rows, complete = [], True
    for row_num in range(selected["data_start_row"], selected["data_end_row"] + 1):
        source = info["_rows"][row_num - 1]
        def at(col):
            return source[col - 1] if col <= len(source) else ""
        category, series, raw = at(selected["category_col"]), (at(selected["series_col"]) if selected["series_col"] else ""), at(selected["value_col"])
        number = parse_numeric_text(raw)
        reasons = []
        if not any(x.strip() for x in source):
            reasons.append("数据范围包含空行")
        if not category.strip():
            reasons.append("类别为空")
        if selected["series_col"] and not series.strip():
            reasons.append("系列为空")
        if raw.lstrip().startswith("="):
            reasons.append("数值疑似公式文本，未作为标准值")
        elif number is None:
            reasons.append("数值为空或不是可读数字")
        if selected["unit"] is None:
            reasons.append("单位未知")
        reason = "；".join(dict.fromkeys(reasons))
        complete = complete and not reason
        rows.append({"category": category, "series": series, "value": raw if number is not None else None, "numeric_value": number,
                     "raw_value": raw, "unit": selected["unit"], "source_file": info["source_name"],
                     "source_row": row_num, "source_column": selected["value_col"],
                     "source_column_name": selected["headers"]["value"],
                     "category_column": selected["category_col"],
                     "category_column_name": selected["headers"]["category"],
                     "series_column": selected["series_col"],
                     "series_column_name": selected["headers"]["series"],
                     "status": "ready" if not reason else "review", "reason": reason})
    return selected, rows, complete


def standard_csv(rows):
    out = io.StringIO(newline="")
    columns = ("category", "series", "value", "raw_value", "numeric_value", "unit", "source_file", "source_row",
               "source_column", "source_column_name", "category_column", "category_column_name",
               "series_column", "series_column_name", "status", "reason")
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: "" if row.get(k) is None else row.get(k, "") for k in columns})
    return out.getvalue()


def propose_candidates(blob, chart_labels=None, chart_unit=None, source_name="source.csv", provider_id=None):
    info = inspect_csv(blob, source_name)
    provider = providers.get_config(provider_id)
    if not provider:
        raise CsvCandidateError("所选供应商模型配置不可用")
    key = providers.get_api_key(provider["id"])
    if not key and provider["id"] != "codex-session":
        raise CsvCandidateError("AI CSV 判断不可用：所选供应商尚未配置 API Key")
    response = ai.structure_chat(provider, key, [{"role": "system", "content": "你只定位 CSV 结构，不输出或推断数值。"},
                                      {"role": "user", "content": _prompt(info, chart_labels, chart_unit)}], max_tokens=1400)
    if not response.get("ok"):
        raise CsvCandidateError("AI CSV 判断失败：%s" % (response.get("error") or "供应商不可用"))
    if response.get("finish_reason") == "length":
        raise CsvCandidateError("CSV 结构建议被截断，请重试")
    content = response.get("content", "")
    parsed = ai.extract_json(content)
    if parsed is None:
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            parsed = None
    if not isinstance(parsed, dict) or set(parsed) - {"candidates", "review_reason"} or not isinstance(parsed.get("candidates"), list):
        raise CsvCandidateError("AI 未返回纯结构候选，已拒绝额外字段/可能的模型数值")
    if len(parsed["candidates"]) > MAX_CANDIDATES:
        raise CsvCandidateError("AI 返回候选过多，已拒绝")
    valid = []
    for item in parsed["candidates"]:
        checked = validate_candidate(item, info)
        if checked not in valid:
            valid.append(checked)
    # Never choose among multiple valid regions silently; selection is an explicit caller step.
    review = parsed.get("review_reason")
    if len(valid) > 1:
        review = (str(review)[:240] + "；" if review else "") + "存在多个结构候选，必须由用户确认其一"
    elif not valid and not review:
        review = "未找到可验证的结构候选，需要人工复核"
    # Keep parsing details private from public response; each candidate includes structure only.
    return info, valid, review
