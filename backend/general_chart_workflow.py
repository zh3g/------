"""Workbook structure recommendation, source-cell extraction and deterministic scoring."""
from __future__ import annotations

import io
import json
import math
import re
import zipfile

from openpyxl import load_workbook
from . import config
from .workbook_candidates import masked_preview_rows, sheet_dimensions

MAX_ROWS = 250_000
MAX_COLS = 128


class GeneralChartWorkflowError(ValueError):
    pass


def propose_target_structure(blob, provider_id=None):
    """Workbook-only recommendation for callers without an image or chart labels."""
    from .workbook_candidates import propose_candidates
    sheets, candidates, review = propose_candidates(blob, [], "", provider_id)
    selected = candidates[0] if len(candidates) == 1 and not review else None
    return {"sheets": [{**sheet, "preview": masked_preview_rows(sheet["preview"])} for sheet in sheets],
            "sheet_count": len(sheets), "target_sheet": selected["sheet"] if selected else None,
            "proposal": selected, "candidates": candidates, "review_reason": review,
            "proposal_status": "ready" if selected else "review"}


def _number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def score_expected_categories(results, expected, source_rows, multi_series=False):
    """Score against an independently supplied, exhaustive list of categories."""
    if not isinstance(expected, list) or not expected or len(expected) > 5000:
        raise GeneralChartWorkflowError('完整类别清单必须包含 1 至 5000 条')
    if any(not isinstance(x, str) or not x.strip() for x in expected):
        raise GeneralChartWorkflowError('完整类别清单含空值')
    def parse_expected(line):
        if not multi_series:
            return (line.strip().casefold(), '')
        parts = line.split('|')
        if len(parts) != 2 or not all(part.strip() for part in parts):
            raise GeneralChartWorkflowError('多系列清单每行应为“类别 | 系列”')
        return tuple(part.strip().casefold() for part in parts)
    normalized = [parse_expected(x) for x in expected]
    if len(set(normalized)) != len(normalized):
        raise GeneralChartWorkflowError('完整类别清单含重复类别，不能用于逐点评分')
    source_counts = {}
    for row in source_rows:
        key = (row['category'].strip().casefold(), str(row.get('series', '')).strip().casefold() if multi_series else '')
        if key[0]:
            source_counts[key] = source_counts.get(key, 0) + 1
    if any(source_counts.get(key, 0) != 1 for key in normalized):
        raise GeneralChartWorkflowError('清单中有类别在源表不存在或重复，无法可靠计算准确率')
    by_key = {}
    for row in results:
        key = (str(row.get('category', '')).strip().casefold(), str(row.get('series', '')).strip().casefold() if multi_series else '')
        by_key.setdefault(key, []).append(row)
    details = []
    for name, key in zip(expected, normalized):
        found = by_key.get(key, [])
        status = found[0]['status'] if len(found) == 1 else ('漏读' if not found else '重复待确认')
        details.append({'category': name.strip(), 'status': status})
    correct = sum(row['status'] == '符合' for row in details)
    expected_keys = set(normalized)
    extras = [r for r in results if (str(r.get('category', '')).strip().casefold(),
              str(r.get('series', '')).strip().casefold() if multi_series else '') not in expected_keys]
    return {'correct': correct, 'total': len(details), 'accuracy': correct / len(details),
            'missing': sum(row['status'] == '漏读' for row in details),
            'extra_count': len(extras), 'details': details,
            'note': '仅在清单确为图中全部预期类别、系列与单位均已确认时有效。'}


def extract_source_rows(blob, sheet_name, header_row, category_column, value_column, series_column=None, source_rows=None):
    """Copy chosen cells from a workbook; callers select the region separately."""
    from openpyxl.utils import column_index_from_string
    if not blob or len(blob) > config.MAX_SOURCE_BYTES or not zipfile.is_zipfile(io.BytesIO(blob)):
        raise GeneralChartWorkflowError("源表为空、超出限制或不是有效 XLSX")
    try:
        category_index = column_index_from_string(category_column.upper())
        value_index = column_index_from_string(value_column.upper())
        series_index = column_index_from_string(series_column.upper()) if series_column else None
        indices = [category_index, value_index] + ([series_index] if series_index else [])
        if not 1 <= header_row <= MAX_ROWS or max(indices) > MAX_COLS or len(set(indices)) != len(indices):
            raise ValueError()
        wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    except Exception as exc:
        raise GeneralChartWorkflowError("工作簿或列参数无效") from exc
    try:
        if sheet_name not in wb.sheetnames:
            raise GeneralChartWorkflowError("所选工作表不存在")
        sheet = wb[sheet_name]
        row_count, column_count = sheet_dimensions(sheet)
        if row_count > MAX_ROWS or column_count > MAX_COLS:
            raise GeneralChartWorkflowError("工作表范围超过限制")
        if source_rows is not None:
            if (not isinstance(source_rows, (list, tuple, set)) or not source_rows
                    or len(source_rows) > 5000
                    or any(isinstance(row, bool) or not isinstance(row, int)
                           or row <= header_row or row > row_count for row in source_rows)):
                raise GeneralChartWorkflowError("指定源数据行无效或超出工作表范围")
            row_numbers = sorted(set(source_rows))
        else:
            row_numbers = range(header_row + 1, row_count + 1)
        selected = set(row_numbers) if source_rows is not None else None
        rows = []
        # A read-only worksheet is a forward-only XML stream. Iterate once from
        # the first data row; seeking separately for each requested row rescans
        # the worksheet XML and can become quadratic for long sheets.
        for row_num, values in enumerate(sheet.iter_rows(min_row=header_row + 1,
                max_row=row_count, max_col=max(indices), values_only=True),
                header_row + 1):
            if selected is not None and row_num not in selected:
                continue
            category, value = values[category_index - 1], values[value_index - 1]
            if category is None and value is None:
                continue
            series = values[series_index - 1] if series_index else None
            rows.append({"category": str(category).strip() if category is not None else "",
                         "value": float(value) if _number(value) else None,
                         "sheet": sheet.title, "category_cell": f"{category_column.upper()}{row_num}",
                         "value_cell": f"{value_column.upper()}{row_num}",
                         "status": "ready" if category is not None and _number(value) and (not series_index or series is not None) else "review",
                         **({'series': str(series).strip() if series is not None else '',
                             'series_cell': f'{series_column.upper()}{row_num}'} if series_index else {})})
        return rows
    finally:
        wb.close()


def _ai_safe_workbook_preview(sheets):
    """Keep a structurally detected header row and safe markers; redact other text."""
    return [{**sheet, "preview": masked_preview_rows(sheet.get("preview", []))} for sheet in sheets]


def _infer_unique_series_column(sheets, sheet_name, points, excluded_columns):
    """Infer a series column only from labels in the already-masked preview."""
    from openpyxl.utils import column_index_from_string, get_column_letter

    labels = {str(point.get('series') or '').strip().casefold()
              for point in points if isinstance(point, dict)}
    labels.discard('')
    if not labels:
        return None
    sheet = next((item for item in sheets if item.get('sheet') == sheet_name), None)
    if not sheet:
        return None

    values_by_column = {}
    for row in sheet.get('preview', []):
        for cell in row.get('cells', []):
            match = re.fullmatch(r'([A-Z]+)[1-9][0-9]*', str(cell.get('cell') or ''))
            if not match:
                continue
            column = match.group(1)
            try:
                column_index = column_index_from_string(column)
            except ValueError:
                continue
            if column_index > min(sheet.get('max_column') or 0, MAX_COLS) or column in excluded_columns:
                continue
            text = str(cell.get('text') or '').strip().casefold()
            if text:
                values_by_column.setdefault(column, set()).add(text)

    matches = [column for column, values in values_by_column.items() if labels <= values]
    return get_column_letter(column_index_from_string(matches[0])) if len(matches) == 1 else None


def propose_source_mapping(blob, chart, provider_id=None):
    """Recommend source coordinates using image labels and masked workbook previews."""
    from .scatter_coverage import workbook_preview, _model_json
    if not blob or len(blob) > config.MAX_SOURCE_BYTES:
        raise GeneralChartWorkflowError('源表为空或超过大小限制')
    if not isinstance(chart, dict) or not isinstance(chart.get('points'), list):
        raise GeneralChartWorkflowError('图读结果无效')
    preview_sheets = workbook_preview(blob)
    context = {'chart_type': chart.get('chart_type'),
               'categories': [str(p.get('category', '')) for p in chart['points'] if isinstance(p, dict)],
               'series': list(dict.fromkeys(str(p['series']) for p in chart['points'] if isinstance(p, dict) and p.get('series'))),
               'units': list({str(p.get('unit', ''))[:40] for p in chart['points'] if isinstance(p, dict)}),
               'sheets': _ai_safe_workbook_preview(preview_sheets)}
    prompt = ('根据图表类别、单位和工作簿表头，推荐对应的一个数据区域。'
              '若源表含有用于区分图例/多系列的独立列，返回该列；单系列时 series_column 必须为 null。'
              'JSON 必须包含 series_column，不得省略该字段。'
              '工作簿数值已遮蔽，不得猜测或输出数据值。只返回JSON：'
              '{"sheet":"工作表名","header_row":整数,"category_column":"列字母",'
              '"value_column":"列字母","series_column":"系列列字母或null",'
              '"reason":"依据","uncertain":true或false}。'
              '无法判断时返回 {"error":"原因"}。\n' + json.dumps(context, ensure_ascii=False))
    proposal = _model_json(prompt, provider_id=provider_id)
    if proposal.get('error'):
        raise GeneralChartWorkflowError('无法确定源表：' + str(proposal['error'])[:200])
    sheet = next((s for s in context['sheets'] if s['sheet'] == proposal.get('sheet')), None)
    from openpyxl.utils import column_index_from_string
    series_omitted = 'series_column' not in proposal
    fallback_uncertain = False
    try:
        header = proposal['header_row']
        cat = proposal['category_column'].strip().upper()
        val = proposal['value_column'].strip().upper()
        raw_series = proposal.get('series_column')
        if raw_series is None or (isinstance(raw_series, str) and not raw_series.strip()):
            series = None
        elif isinstance(raw_series, str):
            series = raw_series.strip().upper()
        else:
            raise ValueError()
        if sheet is None or isinstance(header, bool) or not isinstance(header, int) or not 1 <= header < sheet['max_row']:
            raise ValueError()
        base_columns = [cat, val]
        if any(not isinstance(c, str) or not re.fullmatch(r'[A-Z]{1,3}', c)
               or not 1 <= column_index_from_string(c) <= min(sheet['max_column'], MAX_COLS)
               for c in base_columns) or cat == val:
            raise ValueError()
        if series_omitted:
            series = _infer_unique_series_column(preview_sheets, sheet['sheet'], chart['points'], {cat, val})
            fallback_uncertain = series is None
        if series and (not re.fullmatch(r'[A-Z]{1,3}', series)
                       or not 1 <= column_index_from_string(series) <= min(sheet['max_column'], MAX_COLS)
                       or series in {cat, val}):
            raise ValueError()
        if not isinstance(proposal.get('uncertain'), bool):
            raise ValueError()
    except (ValueError, KeyError, AttributeError, TypeError):
        raise GeneralChartWorkflowError('AI 返回的表格位置无效，请手动确认') from None
    # Similar labels in multiple sheets are evidence of ambiguity even when the
    # model reports high confidence. Values stay masked during this check.
    from .workbook_candidates import _mask_numeric_text
    labels = {_mask_numeric_text(x).strip().casefold() for x in context['categories'] if x.strip()}
    alternatives = []
    if labels:
        for item in preview_sheets:
            found = {str(cell.get('text', '')).strip().casefold()
                     for row in item.get('preview', []) for cell in row.get('cells', [])}
            if len(found & labels) >= min(2, len(labels)):
                alternatives.append(item['sheet'])
    ambiguous = len(alternatives) > 1
    # Resolve actual source rows by exact category labels in Python. The AI never
    # receives numeric cells, and this step never uses source values to change chart reads.
    from openpyxl.utils import column_index_from_string
    try:
        wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
        try:
            ws = wb[sheet['sheet']]
            category_index = column_index_from_string(cat)
            series_index = column_index_from_string(series) if series else None
            matches = {}
            for row_num, values in enumerate(ws.iter_rows(min_row=header + 1,
                    max_col=max(category_index, series_index or 0), values_only=True), header + 1):
                category_value = values[category_index - 1]
                series_value = values[series_index - 1] if series_index else ''
                if category_value is not None and str(category_value).strip():
                    key = (str(category_value).strip().casefold(),
                           str(series_value or '').strip().casefold() if series_index else '')
                    matches.setdefault(key, []).append(row_num)
            selected_rows = []
            unresolved_categories = []
            for point in chart['points']:
                if not isinstance(point, dict):
                    continue
                category = str(point.get('category', '')).strip()
                if not category:
                    continue
                series_label = str(point.get('series') or '').strip().casefold() if series_index else ''
                key = (category.casefold(), series_label)
                found = matches.get(key, [])
                if series_index and not series_label:
                    found = [row_num for (label, _series), row_nums in matches.items()
                             if label == category.casefold() for row_num in row_nums]
                if len(found) == 1:
                    selected_rows.append(found[0])
                else:
                    unresolved_categories.append({'category': category,
                        'series': point.get('series', ''),
                        'reason': '源表类别/系列不存在' if not found else '源表类别/系列重复'})
        finally:
            wb.close()
    except Exception:
        raise GeneralChartWorkflowError('无法从推荐工作表解析实际数据行') from None
    selected_rows = sorted(set(selected_rows))
    return {'sheet': sheet['sheet'], 'header_row': header, 'category_column': cat,
            'value_column': val, 'series_column': series, 'selected_rows': selected_rows,
            'unresolved_categories': unresolved_categories,
            'reason': str(proposal.get('reason', ''))[:300],
            'uncertain': proposal['uncertain'] or ambiguous or fallback_uncertain or bool(unresolved_categories),
            'similar_sheets': alternatives}
