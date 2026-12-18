"""Pillow image validation, transformation, metadata stripping, and multi-format encoding."""

from __future__ import annotations

import io
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError, features

from .config import DEFAULT_MAX_PIXELS
from .errors import (
    CorruptedImageError,
    EncoderUnavailableError,
    ImageProcessingError,
    UnsupportedFormatError,
    ValidationError,
)
from .models import ProcessingOptions
from .validators import FORMAT_CONTENT_TYPES

SUPPORTED_INPUT_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "WEBP", "AVIF"})
_OPAQUE_BACKGROUND = (255, 255, 255, 255)


@dataclass(frozen=True, slots=True)
class EncodedVariant:
    """Single encoded image variant ready for R2 upload."""

    format: str
    content_type: str
    width: int
    height: int
    data: bytes


@dataclass(frozen=True, slots=True)
class InspectedImage:
    """Inspection summary of a validated source image."""

    source_format: str
    source_width: int
    source_height: int
    has_alpha_channel: bool
    has_transparent_pixels: bool


def _ensure_avif_plugin_loaded() -> None:
    """Attempt to register pillow-avif-plugin if Pillow lacks native libavif."""
    if features.check("avif") and "AVIF" in Image.SAVE:
        return
    try:
        import pillow_avif  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return


def is_encoder_available(fmt: str) -> bool:
    """Check whether Pillow can encode the given output format in the current runtime."""
    Image.init()
    normalized = fmt.strip().lower()
    if normalized == "webp":
        return bool(features.check("webp")) and "WEBP" in Image.SAVE
    if normalized == "avif":
        _ensure_avif_plugin_loaded()
        Image.init()
        return bool(features.check("avif")) and "AVIF" in Image.SAVE
    if normalized == "png":
        return "PNG" in Image.SAVE
    if normalized == "jpeg":
        return bool(features.check("jpg")) and "JPEG" in Image.SAVE
    return False


def check_encoders_available(formats: Sequence[str]) -> None:
    """Fail fast if any requested output format encoder is missing in this runtime."""
    for fmt in formats:
        if not is_encoder_available(fmt):
            raise EncoderUnavailableError(
                f"Image encoder for format {fmt!r} is not available in the Python runtime",
                code="ENCODER_UNAVAILABLE",
            )


def _strip_orientation_from_exif(exif_bytes: bytes | None) -> bytes | None:
    """Return EXIF bytes with Orientation reset/removed after pixel transposition."""
    if not exif_bytes:
        return None
    try:
        exif = Image.Exif()
        exif.load(exif_bytes)
        exif.pop(0x0112, None)  # Orientation tag
        raw = exif.tobytes()
        return raw if raw else None
    except Exception:  # noqa: BLE001 - drop malformed EXIF rather than failing clean save
        return None


def _open_and_verify(
    source_path: Path,
    *,
    max_pixels: int,
) -> tuple[str, Image.Image, dict[str, Any]]:
    """Verify image integrity, format, animation status, and pixel limits."""
    if not source_path.is_file() or source_path.stat().st_size <= 0:
        raise CorruptedImageError("Source image file is empty or missing", code="EMPTY_IMAGE")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            with Image.open(source_path) as probe:
                source_format = (probe.format or "").upper()
                if source_format not in SUPPORTED_INPUT_IMAGE_FORMATS:
                    raise UnsupportedFormatError(
                        f"Unsupported source image content format: {source_format or 'unknown'}",
                        code="UNSUPPORTED_INPUT_FORMAT",
                    )

                if getattr(probe, "is_animated", False) or getattr(probe, "n_frames", 1) > 1:
                    raise UnsupportedFormatError(
                        "Animated images are not supported",
                        code="ANIMATED_IMAGE_UNSUPPORTED",
                    )

                if probe.width <= 0 or probe.height <= 0:
                    raise CorruptedImageError(
                        "Image has non-positive dimensions", code="CORRUPTED_IMAGE"
                    )

                if probe.width * probe.height > max_pixels:
                    raise ValidationError(
                        f"Source image {probe.width}x{probe.height} exceeds max pixel limit "
                        f"of {max_pixels}",
                        code="IMAGE_PIXEL_LIMIT_EXCEEDED",
                    )

                probe.verify()
        except (ValidationError, UnsupportedFormatError):
            raise
        except Image.DecompressionBombError as exc:
            raise CorruptedImageError(
                f"Image exceeds safe pixel decompression bounds: {exc}",
                code="IMAGE_DECOMPRESSION_BOMB",
            ) from exc
        except (UnidentifiedImageError, SyntaxError, OSError, ValueError) as exc:
            raise CorruptedImageError(
                f"Corrupted or unreadable image file: {exc}",
                code="CORRUPTED_IMAGE",
            ) from exc

        try:
            with Image.open(source_path) as opened:
                opened.load()
                if getattr(opened, "is_animated", False) or getattr(opened, "n_frames", 1) > 1:
                    raise UnsupportedFormatError(
                        "Animated images are not supported",
                        code="ANIMATED_IMAGE_UNSUPPORTED",
                    )
                transposed = ImageOps.exif_transpose(opened)
                preserved_info: dict[str, Any] = {
                    "icc_profile": transposed.info.get("icc_profile"),
                    "exif": _strip_orientation_from_exif(transposed.info.get("exif")),
                }
                # Detach a clean pixel copy before the file handle exits `with`.
                detached = transposed.copy()
                return source_format, detached, preserved_info
        except (ValidationError, UnsupportedFormatError):
            raise
        except Image.DecompressionBombError as exc:
            raise CorruptedImageError(
                f"Image exceeds safe pixel decompression bounds: {exc}",
                code="IMAGE_DECOMPRESSION_BOMB",
            ) from exc
        except (UnidentifiedImageError, SyntaxError, OSError, ValueError) as exc:
            raise CorruptedImageError(
                f"Failed to decode source image pixels: {exc}",
                code="CORRUPTED_IMAGE",
            ) from exc


def _detect_transparency(image: Image.Image) -> tuple[bool, bool]:
    """Return ``(has_alpha_data, has_transparent_pixels)``."""
    has_alpha_data = bool(image.has_transparency_data)
    if not has_alpha_data:
        return False, False

    rgba = image if image.mode == "RGBA" else image.convert("RGBA")
    extrema = rgba.getchannel("A").getextrema()
    alpha_min = extrema[0] if isinstance(extrema, tuple) else extrema
    if isinstance(alpha_min, tuple):
        alpha_min = alpha_min[0]
    return True, float(alpha_min) < 255


def _prepare_working_image(
    image: Image.Image,
    *,
    has_alpha_data: bool,
    has_transparent_pixels: bool,
    preserve_transparency: bool,
    formats: Sequence[str],
) -> Image.Image:
    """Normalize color mode and transparency explicitly without silent alpha loss."""
    if has_alpha_data:
        if has_transparent_pixels and preserve_transparency and "jpeg" in formats:
            raise ValidationError(
                "Cannot encode an image with transparency to JPEG when preserve-transparency=true; "
                "remove 'jpeg' from formats or set preserve-transparency=false",
                code="JPEG_TRANSPARENCY_CONFLICT",
            )

        rgba = image if image.mode == "RGBA" else image.convert("RGBA")
        if preserve_transparency and (has_transparent_pixels or "jpeg" not in formats):
            return rgba

        background = Image.new("RGBA", rgba.size, _OPAQUE_BACKGROUND)
        flattened = Image.alpha_composite(background, rgba)
        return flattened.convert("RGB")

    if image.mode in {"RGB", "L"}:
        return image
    if image.mode == "1":
        return image.convert("L")
    return image.convert("RGB")


def _build_clean_image(image: Image.Image) -> Image.Image:
    """Construct a fresh Image from raw pixel bytes so no source metadata leaks."""
    return Image.frombytes(image.mode, image.size, image.tobytes())


def _encode_variant(
    image: Image.Image,
    *,
    fmt: str,
    options: ProcessingOptions,
    preserved_info: dict[str, Any],
) -> EncodedVariant:
    """Encode a resized clean image into the requested output format."""
    target = image
    save_kwargs: dict[str, Any] = {}

    if not options.remove_metadata:
        if preserved_info.get("icc_profile"):
            save_kwargs["icc_profile"] = preserved_info["icc_profile"]
        if preserved_info.get("exif"):
            save_kwargs["exif"] = preserved_info["exif"]

    if fmt == "webp":
        save_kwargs["format"] = "WEBP"
        save_kwargs["lossless"] = not options.compress
        save_kwargs["quality"] = 82 if options.compress else 100
        save_kwargs["method"] = 6 if options.compress else 4
        if target.mode == "RGBA":
            save_kwargs["alpha_quality"] = 90 if options.compress else 100

    elif fmt == "avif":
        save_kwargs["format"] = "AVIF"
        save_kwargs["quality"] = 65 if options.compress else 95
        save_kwargs["speed"] = 6

    elif fmt == "png":
        save_kwargs["format"] = "PNG"
        save_kwargs["optimize"] = options.compress
        save_kwargs["compress_level"] = 9 if options.compress else 1

    elif fmt == "jpeg":
        if target.mode not in {"RGB", "L"}:
            raise ValidationError(
                f"JPEG cannot encode mode {target.mode!r} without explicit alpha handling",
                code="JPEG_TRANSPARENCY_CONFLICT",
            )
        save_kwargs["format"] = "JPEG"
        save_kwargs["quality"] = 82 if options.compress else 95
        save_kwargs["optimize"] = options.compress
        save_kwargs["progressive"] = options.compress
        if not options.compress:
            save_kwargs["subsampling"] = 0

    else:
        raise UnsupportedFormatError(f"Unsupported output format: {fmt!r}")

    buffer = io.BytesIO()
    try:
        target.save(buffer, **save_kwargs)
    except Exception as exc:  # noqa: BLE001
        raise ImageProcessingError(
            f"Failed to encode image as {fmt}: {exc}",
            code="IMAGE_ENCODING_FAILED",
        ) from exc

    encoded_bytes = buffer.getvalue()
    if not encoded_bytes:
        raise ImageProcessingError(
            f"Encoder produced empty output for format {fmt}",
            code="IMAGE_ENCODING_FAILED",
        )

    return EncodedVariant(
        format=fmt,
        content_type=FORMAT_CONTENT_TYPES[fmt],
        width=options.width,
        height=options.height,
        data=encoded_bytes,
    )


def _prepare_validated_source(
    source_path: Path,
    options: ProcessingOptions,
    *,
    max_pixels: int = DEFAULT_MAX_PIXELS,
) -> tuple[InspectedImage, Image.Image, dict[str, Any]]:
    """Verify source image, aspect ratio, and color/alpha compatibility for ``options``."""
    source_format, transposed, preserved_info = _open_and_verify(source_path, max_pixels=max_pixels)
    source_width, source_height = transposed.size

    # Exact aspect ratio policy: no cropping, stretching, or padding.
    if source_width * options.height != source_height * options.width:
        raise ValidationError(
            f"Aspect ratio mismatch: source {source_width}x{source_height} cannot scale "
            f"proportionally to {options.width}x{options.height}",
            code="ASPECT_RATIO_MISMATCH",
            details={
                "source_width": source_width,
                "source_height": source_height,
                "target_width": options.width,
                "target_height": options.height,
            },
        )

    has_alpha_data, has_transparent_pixels = _detect_transparency(transposed)
    working = _prepare_working_image(
        transposed,
        has_alpha_data=has_alpha_data,
        has_transparent_pixels=has_transparent_pixels,
        preserve_transparency=options.preserve_transparency,
        formats=options.formats,
    )
    inspected = InspectedImage(
        source_format=source_format,
        source_width=source_width,
        source_height=source_height,
        has_alpha_channel=has_alpha_data,
        has_transparent_pixels=has_transparent_pixels,
    )
    return inspected, working, preserved_info


def validate_source_image(
    source_path: Path,
    options: ProcessingOptions,
    *,
    max_pixels: int = DEFAULT_MAX_PIXELS,
) -> InspectedImage:
    """Validate source image integrity, aspect ratio, and options without encoding."""
    inspected, working, _ = _prepare_validated_source(
        source_path,
        options,
        max_pixels=max_pixels,
    )
    working.close()
    return inspected


def process_image_file(
    source_path: Path,
    options: ProcessingOptions,
    *,
    max_pixels: int = DEFAULT_MAX_PIXELS,
) -> tuple[InspectedImage, list[EncodedVariant]]:
    """Validate, inspect, resize, strip metadata, and encode all requested image variants."""
    check_encoders_available(options.formats)

    inspected, working, preserved_info = _prepare_validated_source(
        source_path,
        options,
        max_pixels=max_pixels,
    )

    if working.size != (options.width, options.height):
        resized = working.resize((options.width, options.height), Image.Resampling.LANCZOS)
    else:
        resized = working

    clean = _build_clean_image(resized)

    variants = [
        _encode_variant(
            clean,
            fmt=fmt,
            options=options,
            preserved_info=preserved_info,
        )
        for fmt in options.formats
    ]

    return inspected, variants
