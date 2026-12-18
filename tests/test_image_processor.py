"""Image processing tests covering formats, transparency, EXIF, aspect ratio, and errors."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from shared.errors import (
    CorruptedImageError,
    EncoderUnavailableError,
    UnsupportedFormatError,
    ValidationError,
)
from shared.image_processor import check_encoders_available, process_image_file
from shared.models import ProcessingOptions
from tests.conftest import make_animated_png_bytes, make_jpeg_bytes, make_png_bytes


def _opts(
    *,
    width: int = 64,
    height: int = 64,
    formats: tuple[str, ...] = ("webp",),
    compress: bool = True,
    remove_metadata: bool = True,
    preserve_transparency: bool = True,
) -> ProcessingOptions:
    return ProcessingOptions(
        width=width,
        height=height,
        formats=formats,
        compress=compress,
        remove_metadata=remove_metadata,
        preserve_transparency=preserve_transparency,
        on_duplicate="replace",
    )


def test_512_png_to_64_webp(tmp_path: Path) -> None:
    src = tmp_path / "pizza.png"
    src.write_bytes(make_png_bytes(512, 512))

    inspected, variants = process_image_file(src, _opts(width=64, height=64, formats=("webp",)))
    assert inspected.source_width == 512
    assert inspected.source_height == 512
    assert len(variants) == 1
    assert variants[0].format == "webp"
    assert variants[0].content_type == "image/webp"

    with Image.open(io.BytesIO(variants[0].data)) as out:
        assert out.format == "WEBP"
        assert out.size == (64, 64)


def test_transparent_png_to_transparent_webp(tmp_path: Path) -> None:
    src = tmp_path / "logo.png"
    src.write_bytes(make_png_bytes(256, 256, mode="RGBA", color=(10, 200, 100, 0)))

    inspected, variants = process_image_file(
        src, _opts(width=64, height=64, formats=("webp",), preserve_transparency=True)
    )
    assert inspected.has_transparent_pixels is True

    with Image.open(io.BytesIO(variants[0].data)) as out:
        assert out.format == "WEBP"
        assert out.size == (64, 64)
        assert out.has_transparency_data
        pixel = out.convert("RGBA").getpixel((0, 0))
        assert isinstance(pixel, tuple)
        assert pixel[3] == 0


def test_transparent_png_rejects_jpeg_when_preserving_transparency(tmp_path: Path) -> None:
    src = tmp_path / "logo.png"
    src.write_bytes(make_png_bytes(128, 128, mode="RGBA", color=(255, 0, 0, 128)))

    with pytest.raises(ValidationError, match="Cannot encode an image with transparency to JPEG"):
        process_image_file(
            src,
            _opts(width=64, height=64, formats=("webp", "jpeg"), preserve_transparency=True),
        )


def test_transparent_png_flattens_explicitly_for_jpeg_when_disabled(tmp_path: Path) -> None:
    src = tmp_path / "logo.png"
    src.write_bytes(make_png_bytes(128, 128, mode="RGBA", color=(255, 0, 0, 0)))

    _, variants = process_image_file(
        src,
        _opts(width=64, height=64, formats=("jpeg",), preserve_transparency=False),
    )
    with Image.open(io.BytesIO(variants[0].data)) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        # Transparent pixel composited onto opaque white (255, 255, 255)
        assert out.getpixel((0, 0)) == (255, 255, 255)


def test_jpeg_with_exif_orientation_to_webp_and_metadata_stripped(tmp_path: Path) -> None:
    # Raw pixels 400x800 with EXIF Orientation=6 (rotate 90 deg) -> visual dimensions 800x400
    src = tmp_path / "burger.jpg"
    src.write_bytes(make_jpeg_bytes(400, 800, orientation=6, with_exif_artist="SecretPhotographer"))

    inspected, variants = process_image_file(
        src,
        _opts(width=400, height=200, formats=("webp",), remove_metadata=True),
    )
    assert (inspected.source_width, inspected.source_height) == (800, 400)

    with Image.open(io.BytesIO(variants[0].data)) as out:
        assert out.format == "WEBP"
        assert out.size == (400, 200)
        assert not out.info.get("exif")
        assert not out.info.get("icc_profile")


def test_multiple_output_formats_and_png_metadata_stripping(tmp_path: Path) -> None:
    src = tmp_path / "dish.png"
    src.write_bytes(make_png_bytes(1200, 800, with_metadata=True))

    _, variants = process_image_file(
        src,
        _opts(width=300, height=200, formats=("webp", "avif", "png"), remove_metadata=True),
    )
    assert [v.format for v in variants] == ["webp", "avif", "png"]

    for variant, expected_fmt in zip(variants, ["WEBP", "AVIF", "PNG"], strict=True):
        with Image.open(io.BytesIO(variant.data)) as out:
            assert out.format == expected_fmt
            assert out.size == (300, 200)
            assert "Software" not in out.info
            assert "Author" not in out.info


def test_aspect_ratio_mismatch_rejected(tmp_path: Path) -> None:
    src = tmp_path / "wide.png"
    src.write_bytes(make_png_bytes(800, 400))

    with pytest.raises(ValidationError, match="Aspect ratio mismatch"):
        process_image_file(src, _opts(width=64, height=64, formats=("webp",)))


def test_corrupted_and_animated_and_disguised_images_rejected(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not-a-valid-image-at-all")
    with pytest.raises(CorruptedImageError):
        process_image_file(corrupt, _opts())

    disguised_gif = tmp_path / "fake.png"
    gif_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (0, 0, 0)).save(gif_buf, format="GIF")
    disguised_gif.write_bytes(gif_buf.getvalue())
    with pytest.raises(UnsupportedFormatError, match="GIF"):
        process_image_file(disguised_gif, _opts())

    animated_png = tmp_path / "anim.png"
    animated_png.write_bytes(make_animated_png_bytes(64, 64))
    with pytest.raises(UnsupportedFormatError, match="Animated"):
        process_image_file(animated_png, _opts())


def test_missing_encoder_fails_clearly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shared.image_processor.is_encoder_available", lambda fmt: fmt != "avif")
    with pytest.raises(EncoderUnavailableError, match="avif"):
        check_encoders_available(["webp", "avif"])
