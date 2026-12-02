"""AI-assisted XLSX structure proposals; Python remains the source of truth."""
from __future__ import annotations

import io
import json
import math
import re
import zipfile
from datetime import date, datetime

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string, get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from . import ai, config, providers

MAX_ROWS = 20_000
MAX_COLS = 60
PREVIEW_ROWS = 12
PREVIEW_TOTAL_ROWS = 60
PREVIEW_COLS = 16
PREVIEW_TOTAL_CELLS = 800
PREVIEW_TEXT_CHARS = 80
OUTPUT_MAX_TOKENS = 1800
CHART_AUDIT_PROVIDER = "ecloud"
CHART_AUDIT_MODEL = "deepseek-v4.1-flash"


class WorkbookCandidateError(ValueError):
    pass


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


def inspect_workbook(blob, chart_labels=None):
    """Return safe structure context under per-sheet and workbook-wide budgets."""
    formulas, values = _open_pair(blob)
    sheets, previews = [], []
    target_labels = {_display(label).casefold() for label in (chart_labels or []) if _display(label)}
    try:
        for fs, vs in zip(formulas.worksheets, values.worksheets):
            rows, cols = fs.max_row or 0, fs.max_column or 0
            if rows > MAX_ROWS or cols > MAX_COLS:
                raise WorkbookCandidateError(
                    "工作表“%s”超过处理范围（最多 %d 行、%d 列）" % (fs.title, MAX_ROWS, MAX_COLS))
            found = []
            for row_number, row in enumerate(
                    fs.iter_rows(min_row=1, max_row=min(rows, MAX_ROWS),
                                 min_col=1, max_col=min(cols, MAX_COLS)), start=1):
                cells, matches = [], False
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
                        shown = _mask_numeric_text(val)
                        matches = matches or _display(val).casefold() in target_labels
                    cells.append({"cell": cell.coordinate, "text": shown})
                if cells:
                    found.append((row_number, cells, matches))
            # Keep title/header and early structure, while giving chart-label rows and
            # their immediate neighbors priority within the per-sheet limit.
            wanted_numbers = {n for n, _, _ in found[:8]}
            matched = {n for n, _, is_match in found if is_match}
            wanted_numbers.update(n for n, _, _ in found if any(abs(n - m) <= 1 for m in matched))
            for n, _, _ in found:
                if len(wanted_numbers) >= PREVIEW_ROWS:
                    break
                wanted_numbers.add(n)
            previews.append([{"row": n, "cells": cells} for n, cells, _ in found
                             if n in wanted_numbers][:PREVIEW_ROWS])
            sheets.append({"sheet": fs.title, "max_row": rows, "max_column": cols,
                           "preview": []})
        # Round-robin allocation prevents early sheets from consuming the entire
        # workbook context; cell budget is enforced independently of row budget.
        cell_count = 0
        preview_count = 0
        for depth in range(PREVIEW_ROWS):
            for sheet, preview in zip(sheets, previews):
                if preview_count >= PREVIEW_TOTAL_ROWS:
                    break
                if depth >= len(preview) or sum(len(r["cells"]) for r in sheet["preview"]) >= PREVIEW_TOTAL_CELLS:
                    continue
                row = preview[depth]
                remaining = PREVIEW_TOTAL_CELLS - sum(len(r["cells"]) for r in sheet["preview"])
                if remaining <= 0:
                    continue
                sheet["preview"].append({**row, "cells": row["cells"][:remaining]})
                cell_count += min(len(row["cells"]), remaining)
                preview_count += 1
                if cell_count >= PREVIEW_TOTAL_CELLS:
                    break
            if cell_count >= PREVIEW_TOTAL_CELLS:
                break
        if not sheets:
            raise WorkbookCandidateError("工作簿中没有可读取的工作表")
        return sheets
    finally:
        formulas.close()
        values.close()


def _prompt(sheets, chart_labels, chart_unit, chart_title="未知",
            chart_series=None, chart_types=None, value_axis_title="未知"):
    context = {"chart_title_read_from_image": chart_title or "未知",
               "chart_categories_read_from_image": chart_labels,
               "chart_legend_series_read_from_image": chart_series or [],
               "chart_types_read_from_image": chart_types or [],
               "chart_unit_read_from_image": chart_unit,
                "value_axis_title_read_from_image": value_axis_title or "未知",
               "workbook_sheets": sheets}
    return (
        "请结合图表标题、数值轴标题、图像读取的横轴类别/图例系列/单位/图表类型与工作簿表头，判断最可能对应当前图表的数据区域，并返回严格 JSON。"
        "不能从图像或表格推断/抄录任何数值，也不能计算数值。输入中的 <numeric> 与 <formula> 是遮蔽标记。"
        "只允许以下结构：{\"candidates\":[{\"sheet\":字符串,\"header_row\":正整数,"
        "\"data_start_row\":正整数,\"data_end_row\":正整数,\"category_col\":Excel列字母,"
        "\"series_col\":Excel列字母或null,\"value_col\":Excel列字母或\"value_cols\":[Excel列字母,...],"
        "\"unit\":字符串或null,\"reason\":字符串}],\"review_reason\":字符串或null}。"
        "列坐标和行号均为原工作簿的 1-based 坐标。header_row 必须是列名行；"
        "data_start_row/data_end_row 应只覆盖这张图对应的数据行，排除标题、注释、空行和其他图表。"
        "类别列应包含横轴标签；长表可用系列列+单个 value_col；宽表可将各系列数值列放入 value_cols，列标题作为系列名，series_col 置空。"
        "当数值轴标题包含 Abundance ratio 等 ratio 证据时，应优先匹配表头/单位明确含 ratio 的数值列（如 ratio_mean），并将 unit 设为 ratio；不得把 ratio 当作所有数值列的通用兼容单位。"
        "不得查看或推断被遮蔽的数值；若图轴或源表任一侧缺少明确 ratio 证据，候选映射必须说明待复核而不能宣称单位已匹配。"
        "最多返回 5 个候选；"
        "遇到不确定、重复表头或无法排除歧义时返回多个候选并说明原因，不要强选。"
        "不得输出标准值、单元格值或额外字段。\n\n工作簿结构：" +
        json.dumps(context, ensure_ascii=False, separators=(",", ":")))


def _column_index(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,3}", value.strip()):
        raise WorkbookCandidateError("候选的 %s 列坐标无效" % field)
    try:
        return column_index_from_string(value.strip().upper())
    except ValueError as exc:
        raise WorkbookCandidateError("候选的 %s 列坐标无效" % field) from exc


def validate_candidate(candidate, sheets, allow_internal=False):
    """Validate model/user coordinates against real workbook bounds and headers."""
    if not isinstance(candidate, dict):
        raise WorkbookCandidateError("候选结构必须是对象")
    allowed = {"sheet", "header_row", "data_start_row", "data_end_row",
               "category_col", "series_col", "value_col", "value_cols", "unit", "reason"}
    if allow_internal:
        allowed.add("headers")
    if set(candidate) - allowed:
        raise WorkbookCandidateError("候选含非结构化字段，已拒绝模型数值/额外输出")
    sheet_name = candidate.get("sheet")
    sheet = next((s for s in sheets if s["sheet"] == sheet_name), None)
    if sheet is None:
        raise WorkbookCandidateError("候选工作表不存在")
    try:
        header_row = candidate["header_row"]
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
    header = lambda col: header_map.get("%s%d" % (get_column_letter(col), header_row), "")
    cat_header = header(cat_col)
    value_headers = {get_column_letter(col): header(col) for col in value_cols}
    series_header = header(ser_col) if ser_col is not None else None
    if not cat_header or any(not name for name in value_headers.values()) or (ser_col is not None and not series_header):
        raise WorkbookCandidateError("候选表头单元格为空或不在 AI 预览范围内")
    if cat_header == "<numeric>" or any(name == "<numeric>" for name in value_headers.values()):
        raise WorkbookCandidateError("候选类别/数值表头不可信")
    unit = candidate.get("unit")
    reason = candidate.get("reason")
    if unit is not None and (not isinstance(unit, str) or len(unit) > 80):
        raise WorkbookCandidateError("候选单位格式无效")
    if not isinstance(reason, str) or len(reason) > 300:
        raise WorkbookCandidateError("候选复核说明必须是 300 字符以内的字符串")
    return {"sheet": sheet_name, "header_row": header_row,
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
    text = str(value).strip().replace(",", "")
    if text.endswith("%"):
        text = text[:-1].strip()
    if re.fullmatch(r"[+-]?\d+", text):
        try:
            return int(text)
        except ValueError:
            return None
    try:
        number = float(text)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def extract_standard_rows(blob, candidate, sheets):
    candidate = validate_candidate(candidate, sheets, allow_internal=True)
    formulas, values = _open_pair(blob)
    rows, complete = [], True
    try:
        fws = formulas[candidate["sheet"]]
        vws = values[candidate["sheet"]]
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
            series_long = _display(at(vrow, ser_col).value) if ser_col else ""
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
                    value = _number(raw_value)
                    if value is None:
                        reason = reason or ("数值为空" if raw_value is None
                                            else "数值单元格不是可读数字（可能为标题/注释）")
                if not category:
                    reason = reason or "类别为空"
                if ser_col is not None and not series:
                    reason = reason or "系列为空"
                complete = complete and not reason
                rows.append({"category": category, "series": series, "value": value,
                             "unit": candidate["unit"], "source_sheet": candidate["sheet"],
                             "source_cell": "%s%d" % (get_column_letter(value_col), row_idx),
                             "category_cell": "%s%d" % (get_column_letter(cat_col), row_idx),
                             "series_cell": ("%s%d" % (get_column_letter(value_col), candidate["header_row"])
                                             if wide else ("%s%d" % (get_column_letter(ser_col), row_idx)
                                                           if ser_col else None)),
                             "status": "ready" if not reason else "review", "reason": reason})
    finally:
        formulas.close()
        values.close()
    return candidate, rows, complete


def standard_csv(rows):
    import csv
    import io as _io
    out = _io.StringIO(newline="")
    writer = csv.writer(out)
    columns = ("category", "series", "value", "unit", "source_sheet", "source_cell",
               "category_cell", "series_cell", "status", "reason")
    writer.writerow(list(columns))
    for row in rows:
        writer.writerow([row.get(k, "") if row.get(k) is not None else "" for k in columns])
    return out.getvalue()


def _unsupported_request_parameter(error, parameter):
    """Recognize explicit proxy rejections without treating arbitrary failures as fallback signals."""
    text = str(error or "").casefold()
    if parameter.casefold() not in text:
        return False
    return any(marker in text for marker in (
        "unsupported", "not support", "does not support", "unknown parameter",
        "unrecognized", "invalid parameter", "extra_forbidden", "not permitted",
    ))


def propose_candidates(blob, chart_labels, chart_unit, provider_id=None, *,
                       chart_title="未知", chart_series=None, chart_types=None,
                       value_axis_title="未知"):
    sheets = inspect_workbook(blob, chart_labels=chart_labels)
    if provider_id and provider_id != CHART_AUDIT_PROVIDER:
        raise WorkbookCandidateError("ChartAudit 工作簿定位固定使用 ecloud provider")
    provider = providers.get_config(CHART_AUDIT_PROVIDER)
    if not provider or provider.get("model") != CHART_AUDIT_MODEL:
        raise WorkbookCandidateError("ecloud provider 模型配置不可用，请检查现有 provider 设置")
    key = providers.get_api_key(provider["id"])
    if not key:
        raise WorkbookCandidateError("AI 工作簿判断不可用：所选供应商尚未配置 API Key")
    messages = [{"role": "system", "content": "你是工作簿结构定位器。只输出符合用户 schema 的 JSON；不读数、不算数、不把任何数字作为标准值。"},
                {"role": "user", "content": _prompt(
                    sheets, chart_labels, chart_unit, chart_title,
                    chart_series=chart_series, chart_types=chart_types,
                     value_axis_title=value_axis_title)}]
    request_options = {
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }
    response = ai.chat(provider, key, messages, max_tokens=OUTPUT_MAX_TOKENS,
                       **request_options)
    if (not response.get("ok")
            and _unsupported_request_parameter(response.get("error"), "response_format")):
        # Some OpenAI-compatible proxies reject JSON mode. Retry at most once,
        # retaining disabled thinking and the same bounded output budget; strict
        # local parsing/schema validation below remains mandatory.
        response = ai.chat(provider, key, messages, max_tokens=OUTPUT_MAX_TOKENS,
                           thinking={"type": "disabled"})
    if not response.get("ok"):
        error = response.get("error")
        if not isinstance(error, str) or not error:
            error = "供应商不可用"
        # Provider messages are untrusted and can accidentally echo credentials.
        safe_error = error.replace(key, "[已隐藏]")[:300]
        if _unsupported_request_parameter(error, "thinking"):
            raise WorkbookCandidateError(
                "ecloud 不支持禁用 thinking 参数，已安全停止；未切换到思考模式")
        if _unsupported_request_parameter(error, "response_format"):
            raise WorkbookCandidateError(
                "ecloud 不支持 JSON object response_format，且兼容回退未成功；未读取或猜测工作簿数值")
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
    if review_reason is not None and (not isinstance(review_reason, str) or len(review_reason) > 300):
        raise WorkbookCandidateError("AI review_reason 必须是 300 字符以内的字符串或 null")
    if len(parsed["candidates"]) > 5:
        raise WorkbookCandidateError("AI 返回候选过多，已拒绝；请缩小工作簿范围")
    valid, rejected = [], []
    for raw in parsed["candidates"]:
        try:
            candidate = validate_candidate(raw, sheets)
            if candidate not in valid:
                valid.append(candidate)
        except WorkbookCandidateError as exc:
            rejected.append(str(exc))
    if not valid:
        if rejected:
            raise WorkbookCandidateError("AI 候选坐标校验失败，已拒绝建议：%s" % rejected[0])
        detail = parsed.get("review_reason")
        if not isinstance(detail, str) or not detail:
            detail = "AI 未找到可信数据区域"
        raise WorkbookCandidateError("需要人工复核：%s" % detail[:240])
    if rejected:
        # Invalid AI coordinates must never be silently mixed with valid proposals.
        raise WorkbookCandidateError("AI 候选坐标校验失败，已拒绝全部建议：%s" % rejected[0])
    return sheets, valid, parsed.get("review_reason") if isinstance(parsed.get("review_reason"), str) else None
