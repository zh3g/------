"""Immutable original image assets and isolated working copies for chart uploads.

The original upload is stored byte-for-byte. Image transformations should only be
performed on images returned by :meth:`ChartImageAsset.create_working_copy`.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from PIL import Image, UnidentifiedImageError


_DEFAULT_STORAGE_ROOT = Path(__file__).resolve().parents[1] / ".runtime" / "chart_uploads"
_ALLOWED_FORMATS = {"PNG": ".png", "JPEG": ".jpg"}
_UNSAFE_FILENAME_CHARS = re.compile(r"[^\w.-]+", flags=re.UNICODE)


@dataclass(frozen=True, slots=True)
class ChartImageAsset:
    """A validated original upload with immutable identifying metadata.

    ``original_bytes`` is the exact supplied payload. ``original_path`` points to
    the unique on-disk copy. Calls to ``create_working_copy`` always decode these
    original bytes afresh and return a separate, mutable Pillow image.
    """

    asset_id: str
    safe_filename: str
    width: int
    height: int
    byte_size: int
    sha256: str
    image_format: str
    original_path: Path
    original_bytes: bytes

    @property
    def metadata(self) -> dict[str, Any]:
        """Return a detached metadata mapping (excluding payload and local path)."""
        return {
            "asset_id": self.asset_id,
            "safe_filename": self.safe_filename,
            "width": self.width,
            "height": self.height,
            "byte_size": self.byte_size,
            "sha256": self.sha256,
            "format": self.image_format,
        }

    def create_working_copy(self) -> Image.Image:
        """Decode the unmodified original bytes into a fresh mutable image."""
        with Image.open(BytesIO(self.original_bytes)) as decoded:
            decoded.load()
            return decoded.copy()

    # A concise alias for callers that model this operation as opening an image.
    def open_working_copy(self) -> Image.Image:
        return self.create_working_copy()


def _safe_filename(filename: str, image_format: str) -> str:
    if not isinstance(filename, str):
        raise TypeError("filename must be a string")
    # Treat both path separators as separators regardless of the host OS.
    leaf = filename.replace("\\", "/").rsplit("/", 1)[-1]
    stem = leaf.rsplit(".", 1)[0] if "." in leaf else leaf
    stem = _UNSAFE_FILENAME_CHARS.sub("_", stem).strip("._-")
    if not stem:
        stem = "image"
    # Never let an untrusted upload extension misrepresent the decoded format.
    return f"{stem}{_ALLOWED_FORMATS[image_format]}"


def _decode_image(raw_bytes: bytes) -> tuple[str, int, int]:
    try:
        with Image.open(BytesIO(raw_bytes)) as image:
            image_format = image.format
            if image_format not in _ALLOWED_FORMATS:
                raise ValueError("only PNG and JPEG images are supported")
            image.verify()
        # verify() checks structure but does not decode all pixels; fully load it.
        with Image.open(BytesIO(raw_bytes)) as image:
            image.load()
            if image.format not in _ALLOWED_FORMATS:
                raise ValueError("only PNG and JPEG images are supported")
            return image.format, image.width, image.height
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError("raw_bytes is not a valid PNG or JPEG image") from exc


def prepare_image_asset(
    raw_bytes: bytes,
    filename: str,
    storage_root: str | Path | None = None,
) -> ChartImageAsset:
    """Validate, uniquely persist, and describe an uploaded PNG/JPEG image.

    ``storage_root`` is the directory under which a new UUID directory is created.
    When omitted, assets are stored beneath ``.runtime/chart_uploads`` in the
    project. No existing file is ever opened for writing or replaced.
    """
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("raw_bytes must be bytes-like")
    payload = bytes(raw_bytes)
    image_format, width, height = _decode_image(payload)
    safe_name = _safe_filename(filename, image_format)
    root = Path(storage_root) if storage_root is not None else _DEFAULT_STORAGE_ROOT

    # UUID directories isolate concurrent uploads. mkdir(exist_ok=False) rejects
    # even the astronomically unlikely collision instead of reusing a directory.
    root.mkdir(parents=True, exist_ok=True)
    asset_id = str(uuid4())
    asset_dir = root / asset_id
    asset_dir.mkdir(exist_ok=False)
    original_path = asset_dir / safe_name
    try:
        # Exclusive create is a second guard against accidental replacement.
        with original_path.open("xb") as original_file:
            original_file.write(payload)
            original_file.flush()
    except BaseException:
        # Remove only the uniquely-created directory and file for this asset.
        try:
            if original_path.exists():
                original_path.unlink()
            asset_dir.rmdir()
        except OSError:
            pass
        raise

    return ChartImageAsset(
        asset_id=asset_id,
        safe_filename=safe_name,
        width=width,
        height=height,
        byte_size=len(payload),
        sha256=sha256(payload).hexdigest(),
        image_format=image_format,
        original_path=original_path,
        original_bytes=payload,
    )
