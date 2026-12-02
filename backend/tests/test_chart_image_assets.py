from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from backend.chart_image_assets import prepare_image_asset


def make_image(image_format: str, color: tuple[int, int, int] = (20, 80, 140)) -> bytes:
    stream = BytesIO()
    Image.new("RGB", (13, 7), color).save(stream, format=image_format)
    return stream.getvalue()


@pytest.mark.parametrize(
    ("image_format", "filename", "expected_extension"),
    [("PNG", "chart.png", ".png"), ("JPEG", "chart.jpeg", ".jpg")],
)
def test_valid_png_and_jpeg_are_saved_byte_for_byte(
    tmp_path: Path, image_format: str, filename: str, expected_extension: str
) -> None:
    payload = make_image(image_format)

    asset = prepare_image_asset(payload, filename, storage_root=tmp_path)

    assert asset.original_bytes == payload
    assert asset.original_path.read_bytes() == payload
    assert asset.original_path.parent.parent == tmp_path
    assert asset.original_path.suffix == expected_extension
    assert asset.image_format == image_format
    assert asset.metadata["format"] == image_format


@pytest.mark.parametrize(
    ("filename", "expected_name"),
    [("../../unsafe name.exe", "unsafe_name.png"), (r"C:\\temp\\..\\chart.PNG", "chart.png")],
)
def test_metadata_is_accurate_and_filename_is_safe(
    tmp_path: Path, filename: str, expected_name: str
) -> None:
    payload = make_image("PNG")

    asset = prepare_image_asset(payload, filename, storage_root=tmp_path)

    assert asset.safe_filename == expected_name
    assert asset.original_path.name == expected_name
    assert asset.width == 13
    assert asset.height == 7
    assert asset.byte_size == len(payload)
    assert asset.sha256 == sha256(payload).hexdigest()
    assert asset.metadata == {
        "asset_id": asset.asset_id,
        "safe_filename": expected_name,
        "width": 13,
        "height": 7,
        "byte_size": len(payload),
        "sha256": sha256(payload).hexdigest(),
        "format": "PNG",
    }
    assert len(asset.asset_id) == 36
    assert asset.original_path.parent.name == asset.asset_id


def test_detects_format_from_bytes_and_rejects_corrupt_image(tmp_path: Path) -> None:
    payload = make_image("PNG")
    asset = prepare_image_asset(payload, "picture.jpg", storage_root=tmp_path)
    assert asset.image_format == "PNG"
    assert asset.safe_filename == "picture.png"

    with pytest.raises(ValueError, match="valid PNG or JPEG"):
        prepare_image_asset(b"not actually an image", "bad.png", storage_root=tmp_path)

    assert len(list(tmp_path.iterdir())) == 1


def test_working_copies_are_fresh_and_never_mutate_original(tmp_path: Path) -> None:
    payload = make_image("PNG", (10, 20, 30))
    asset = prepare_image_asset(payload, "chart.png", storage_root=tmp_path)
    original_on_disk = asset.original_path.read_bytes()

    first = asset.create_working_copy()
    first.putpixel((0, 0), (255, 0, 0))
    second = asset.create_working_copy()

    assert first is not second
    assert second.getpixel((0, 0)) == (10, 20, 30)
    assert asset.original_bytes == payload
    assert asset.original_path.read_bytes() == original_on_disk == payload
    first.close()
    second.close()


def test_concurrent_same_name_uploads_never_overwrite(tmp_path: Path) -> None:
    payloads = [make_image("PNG", (i, i, i)) for i in range(12)]

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        assets = list(
            pool.map(
                lambda data: prepare_image_asset(data, "same.png", storage_root=tmp_path),
                payloads,
            )
        )

    assert len({asset.asset_id for asset in assets}) == len(assets)
    assert len({asset.original_path for asset in assets}) == len(assets)
    assert {asset.original_path.read_bytes() for asset in assets} == set(payloads)
    assert len(list(tmp_path.iterdir())) == len(payloads)
