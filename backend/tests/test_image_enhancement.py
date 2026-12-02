"""Deterministic, conservative CPU crop-enhancement tests."""
from __future__ import annotations

import hashlib
import io
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from backend.image_enhancement import enhance_crop_bytes  # noqa: E402


def image_bytes(mode: str, fmt: str, size=(24, 16)) -> bytes:
    image = Image.new(mode, size, 245 if mode == "L" else (245, 245, 245))
    draw = ImageDraw.Draw(image)
    ink = 25 if mode == "L" else (25, 70, 180)
    draw.line((2, size[1] - 3, size[0] - 3, 3), fill=ink, width=1)
    output = io.BytesIO()
    image.save(output, format=fmt)
    return output.getvalue()


@pytest.mark.parametrize("fmt,mode", [
    ("PNG", "L"), ("PNG", "RGB"), ("JPEG", "L"), ("JPEG", "RGB"),
])
def test_enhancement_is_repeatable_cpu_png_with_expected_size_and_source_hash(fmt, mode):
    source = image_bytes(mode, fmt)
    original_bytes = bytes(source)
    original_hash = hashlib.sha256(source).hexdigest()
    first, metadata = enhance_crop_bytes(source)
    second, second_metadata = enhance_crop_bytes(source)
    assert source == original_bytes
    assert hashlib.sha256(source).hexdigest() == original_hash
    assert first == second
    assert metadata == second_metadata
    assert metadata["status"] == "enhanced"
    assert metadata["reader_input"] == "enhanced"
    assert metadata["source_format"] == fmt
    assert metadata["source_mode"] == mode
    assert metadata["source_size"] == [24, 16]
    assert metadata["output_size"] == [48, 32]
    assert metadata["source_sha256"] == original_hash
    assert metadata["output_sha256"] == hashlib.sha256(first).hexdigest()
    assert metadata["steps"] == [
        {"name": "resize_lanczos", "scale": 2, "from": [24, 16], "to": [48, 32]},
        {"name": "mild_contrast", "factor": 1.04},
        {"name": "mild_unsharp_mask", "radius": 0.7, "percent": 45, "threshold": 4},
    ]
    with Image.open(io.BytesIO(first)) as result:
        result.load()
        assert result.format == "PNG"
        assert result.mode == mode
        assert result.size == (48, 32)
        assert result.getbbox() is not None


def test_very_small_grayscale_image_is_upscaled_without_sharpening():
    source = image_bytes("L", "PNG", size=(2, 2))
    enhanced, metadata = enhance_crop_bytes(source)
    with Image.open(io.BytesIO(enhanced)) as result:
        assert result.size == (4, 4)
        assert result.mode == "L"
    names = [step["name"] for step in metadata["steps"]]
    assert "resize_lanczos" in names
    assert "unsharp_skipped_tiny_image" in names
    assert "mild_unsharp_mask" not in names


def test_large_side_skips_upscale_when_doubled_output_exceeds_safety_cap():
    source = image_bytes("L", "PNG", size=(2100, 2))
    enhanced, metadata = enhance_crop_bytes(source)
    with Image.open(io.BytesIO(enhanced)) as result:
        result.load()
        assert result.size == (2100, 2)
    assert metadata["status"] == "enhanced"
    assert metadata["output_size"] == [2100, 2]
    assert metadata["steps"][0] == {
        "name": "resize_skipped_size_safety_limit", "size": [2100, 2],
    }
    assert "unsharp_skipped_tiny_image" in [step["name"] for step in metadata["steps"]]


def test_transparent_color_crop_keeps_alpha_channel_and_enhances_separately():
    image = Image.new("RGBA", (24, 16), (220, 40, 80, 0))
    draw = ImageDraw.Draw(image)
    draw.rectangle((3, 2, 14, 12), fill=(10, 120, 230, 255))
    draw.line((0, 15, 23, 0), fill=(30, 220, 90, 96), width=1)
    output = io.BytesIO()
    image.save(output, format="PNG")
    source = output.getvalue()
    source_before = bytes(source)
    source_hash = hashlib.sha256(source).hexdigest()

    enhanced, metadata = enhance_crop_bytes(source)

    with Image.open(io.BytesIO(enhanced)) as result:
        result.load()
        assert result.format == "PNG"
        assert result.size == (48, 32)
        assert result.mode == "RGBA"
        alpha = result.getchannel("A")
        assert alpha.getextrema() == (0, 255)
        assert any(0 < value < 255 for value in alpha.tobytes())
    with Image.open(io.BytesIO(source)) as original:
        expected_alpha = original.getchannel("A").resize((48, 32), Image.Resampling.LANCZOS)
    with Image.open(io.BytesIO(enhanced)) as result:
        assert result.getchannel("A").tobytes() == expected_alpha.tobytes()
    assert source == source_before
    assert metadata["source_sha256"] == source_hash
    assert metadata["status"] == "enhanced"
    assert metadata["output_size"] == [48, 32]


def test_disabled_and_invalid_input_return_exact_original_evidence():
    source = image_bytes("RGB", "PNG")
    unchanged, disabled = enhance_crop_bytes(source, enabled=False)
    assert unchanged == source
    assert disabled["status"] == "disabled"
    assert disabled["reader_input"] == "original"
    assert disabled["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert disabled["output_sha256"] == disabled["source_sha256"]
    assert disabled["steps"] == []

    invalid = b"not an image"
    fallback, failure = enhance_crop_bytes(invalid)
    assert fallback == invalid
    assert failure["status"] == "fallback"
    assert failure["reader_input"] == "original"
    assert failure["source_sha256"] == hashlib.sha256(invalid).hexdigest()
    assert failure["output_sha256"] == failure["source_sha256"]
    assert failure["fallback_reason"]
