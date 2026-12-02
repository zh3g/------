"""ChartAudit v2: Modular CLI and library for chart enhancement, VLM reading,
AI-assisted XLSX normalization, and dual-CSV accuracy evaluation.
"""

from .config import AIConfig, load_ai_config, mask_secret, save_env_local
from .enhance import enhance_batch, enhance_image
from .chart_reader import (
    calibrate_linear_x_axis,
    calibrate_linear_y_axis,
    chart_json_to_csv,
    read_chart_with_vlm,
    refine_bar_y_ratios_with_cv,
    refine_scatter_with_cv_and_som,
)
from .xlsx_normalizer import (
    infer_xlsx_schema_with_ai,
    preview_xlsx,
    xlsx_to_standard_csv,
)
from .evaluator import evaluate_csvs
from .dataset_extract import extract_dataset_samples

__all__ = [
    "AIConfig",
    "load_ai_config",
    "mask_secret",
    "save_env_local",
    "enhance_image",
    "enhance_batch",
    "calibrate_linear_x_axis",
    "calibrate_linear_y_axis",
    "chart_json_to_csv",
    "read_chart_with_vlm",
    "refine_bar_y_ratios_with_cv",
    "refine_scatter_with_cv_and_som",
    "preview_xlsx",
    "infer_xlsx_schema_with_ai",
    "xlsx_to_standard_csv",
    "evaluate_csvs",
    "extract_dataset_samples",
]
