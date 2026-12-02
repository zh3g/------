import math
import re


def parse_number(value: object) -> float | None:
    """Read finite chart/workbook numbers; retain percentage-point magnitude."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace("−", "-")
    if text.endswith(("%", "％")):
        text = text[:-1].strip()
    if "," in text:
        if not re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?([eE][+-]?\d+)?", text):
            return None
        text = text.replace(",", "")
    try:
        result = float(text)
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def unit_text(value: object) -> str:
    """Extract an explicitly printed percent unit from a model's axis title."""
    text = str(value or "").strip()
    if text in {"%", "％"} or re.fullmatch(r"[\w\s-]*[（(\[]\s*[%％]\s*[）)\]]", text):
        return "%"
    return text


def parse_ratio(value: object) -> float | None:
    """Convert an image position such as 0.5 or '50%' to the same ratio."""
    number = parse_number(value)
    if number is not None and str(value).strip().endswith(("%", "％")):
        return number / 100
    return number
