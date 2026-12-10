"""Normalize uploaded source tables (XLSX/XLSM/CSV) into XLSX bytes.

The general chart pipeline (source mapping, comparison, pie aggregation) is built
around openpyxl workbooks. CSV inputs are decoded with the same encoding/delimiter
detection used by the structured flow and converted to an in-memory XLSX workbook
(no temporary files), then handed to the existing, already validated logic.
"""
from __future__ import annotations

import io
import math

from openpyxl import Workbook


def is_csv_name(filename):
    return str(filename or "").lower().endswith(".csv")


def _coerce_cell(text):
    """Keep numeric fields numeric so openpyxl-based tolerance checks still work."""
    value = str(text).strip()
    if value == "":
        return None
    try:
        number = float(value)
    except ValueError:
        return text
    return number if math.isfinite(number) else text


def csv_blob_to_xlsx(blob, source_name="source.csv"):
    """Decode a CSV blob and return equivalent XLSX bytes on a single 'CSV' sheet."""
    from . import csv_candidates

    info = csv_candidates.inspect_csv(bytes(blob), str(source_name or "source.csv"))
    records = info["_rows"]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "CSV"
    for record in records:
        sheet.append([_coerce_cell(cell) for cell in record])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def normalize_source(blob, filename):
    """Return XLSX bytes for the general pipeline.

    XLSX/XLSM blobs pass through unchanged; CSV blobs are converted in memory.
    An empty/absent source returns ``(None, False)``.
    """
    if blob is None:
        return None, False
    blob = bytes(blob)
    if not blob:
        return None, False
    if is_csv_name(filename):
        return csv_blob_to_xlsx(blob, str(filename or "source.csv")), True
    return blob, False
