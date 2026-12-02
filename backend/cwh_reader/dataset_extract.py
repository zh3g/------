"""Extract real paired PNG + XLSX test samples from 数据集.zip on demand."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from typing import Any, Iterable

_LFS_MARKER = b"version https://git-lfs.github.com/spec/v1"


def _paper_id_from_figure(filename: str) -> str:
    stem = Path(filename).stem
    m = re.match(r"^(\d+)", stem)
    return m.group(1) if m else stem.split("_")[0]


def _paper_id_from_source(filename: str) -> str:
    stem = Path(filename).stem
    m = re.match(r"^(\d+)", stem)
    return m.group(1) if m else stem.split("_")[0]


def _is_lfs_pointer(data: bytes) -> bool:
    return data.startswith(_LFS_MARKER) and len(data) < 512


def extract_dataset_samples(
    zip_path: str | Path = "数据集.zip",
    out_dir: str | Path = "outputs/test_samples",
    *,
    count: int = 3,
    paper_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Extract paired figure PNG and source XLSX samples from ``数据集.zip``.

    Ignores ``111/.git/`` and verifies that extracted entries are real binary
    files rather than Git LFS pointer texts.
    """
    zpath = Path(zip_path).resolve()
    if not zpath.is_file():
        raise FileNotFoundError(f"Dataset zip not found: {zpath}")

    dest_root = Path(out_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    wanted_ids = {str(p).strip() for p in (paper_ids or []) if str(p).strip()}

    samples: list[dict[str, Any]] = []
    skipped_lfs: list[str] = []

    with zipfile.ZipFile(zpath, "r") as zf:
        fig_by_pid: dict[str, list[str]] = {}
        xlsx_by_pid: dict[str, list[str]] = {}
        for name in zf.namelist():
            if "/.git/" in name or name.endswith("/"):
                continue
            if name.startswith("111/figures/") and name.lower().endswith(".png"):
                pid = _paper_id_from_figure(name)
                fig_by_pid.setdefault(pid, []).append(name)
            elif name.startswith("111/source/") and name.lower().endswith(".xlsx"):
                pid = _paper_id_from_source(name)
                xlsx_by_pid.setdefault(pid, []).append(name)

        common_pids = sorted(set(fig_by_pid) & set(xlsx_by_pid))
        if wanted_ids:
            common_pids = [p for p in common_pids if p in wanted_ids]

        for pid in common_pids:
            if len(samples) >= count:
                break
            fig_entry = sorted(fig_by_pid[pid])[0]
            xlsx_entry = sorted(xlsx_by_pid[pid])[0]
            fig_bytes = zf.read(fig_entry)
            xlsx_bytes = zf.read(xlsx_entry)
            if _is_lfs_pointer(fig_bytes) or _is_lfs_pointer(xlsx_bytes):
                skipped_lfs.append(pid)
                continue

            sample_dir = dest_root / pid
            sample_dir.mkdir(parents=True, exist_ok=True)
            fig_out = sample_dir / Path(fig_entry).name
            xlsx_out = sample_dir / Path(xlsx_entry).name
            fig_out.write_bytes(fig_bytes)
            xlsx_out.write_bytes(xlsx_bytes)

            samples.append(
                {
                    "paper_id": pid,
                    "figure_entry": fig_entry,
                    "source_entry": xlsx_entry,
                    "figure_path": str(fig_out),
                    "figure_bytes": len(fig_bytes),
                    "source_path": str(xlsx_out),
                    "source_bytes": len(xlsx_bytes),
                }
            )

    manifest = {
        "zip_path": str(zpath),
        "count": len(samples),
        "skipped_lfs_count": len(skipped_lfs),
        "samples": samples,
    }
    manifest_path = dest_root / "samples_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["manifest_path"] = str(manifest_path)
    return manifest
