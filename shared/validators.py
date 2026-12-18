"""Input payload, object key, filename, and R2 custom metadata validators."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote

from .config import DEFAULT_MAX_DIMENSION
from .errors import UnsupportedFormatError, ValidationError
from .models import ProcessingOptions, ValidatedEvent

PREVIEW_PREFIX = "previews/"
ASSETS_PREFIX = "assets/"

SUPPORTED_INPUT_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "webp", "avif"})
SUPPORTED_OUTPUT_FORMATS = ("webp", "avif", "png", "jpeg")
SUPPORTED_OUTPUT_FORMAT_SET = frozenset(SUPPORTED_OUTPUT_FORMATS)

FORMAT_CONTENT_TYPES: dict[str, str] = {
    "webp": "image/webp",
    "avif": "image/avif",
    "png": "image/png",
    "jpeg": "image/jpeg",
}

ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STRICT_INT_RE = re.compile(r"^[0-9]+$")


def parse_preview_source_key(key: Any) -> tuple[str, str, str]:
    """Validate an R2 key as a direct child of ``previews/`` and extract filename parts.

    Returns ``(original_filename, asset_name, input_extension)``.
    """
    if not isinstance(key, str) or not key:
        raise ValidationError("Source object key is required", code="INVALID_SOURCE_KEY")

    if key != key.strip() or any(ord(ch) < 32 for ch in key) or "\\" in key:
        raise ValidationError(
            "Source object key contains invalid characters", code="INVALID_SOURCE_KEY"
        )

    decoded = unquote(key)
    if "\\" in decoded or ".." in decoded or any(ord(ch) < 32 for ch in decoded):
        raise ValidationError(
            "Source object key contains disallowed path sequences", code="INVALID_SOURCE_KEY"
        )

    if not key.startswith(PREVIEW_PREFIX):
        raise ValidationError(
            f"Only direct children of '{PREVIEW_PREFIX}' are permitted, got {key!r}",
            code="INVALID_SOURCE_PREFIX",
        )

    filename = key[len(PREVIEW_PREFIX) :]
    if not filename or "/" in filename:
        raise ValidationError(
            f"Nested paths or empty filenames inside '{PREVIEW_PREFIX}' are not permitted: {key!r}",
            code="INVALID_SOURCE_KEY",
        )

    if filename in {".", ".."} or ".." in filename:
        raise ValidationError(f"Invalid filename: {filename!r}", code="INVALID_FILENAME")

    asset_name, dot, ext = filename.rpartition(".")
    if not dot or not asset_name or not ext:
        raise ValidationError(
            f"Filename must include an asset name and extension: {filename!r}",
            code="INVALID_FILENAME",
        )

    validate_asset_name(asset_name)

    ext_lower = ext.lower()
    if ext_lower not in SUPPORTED_INPUT_EXTENSIONS:
        raise UnsupportedFormatError(
            f"Unsupported input file extension: {ext_lower!r}",
            code="UNSUPPORTED_INPUT_FORMAT",
        )

    return filename, asset_name, ext_lower


def validate_asset_name(asset_name: Any) -> str:
    """Validate that an asset name is safe for R2 object keys and D1 config keys."""
    if not isinstance(asset_name, str) or not asset_name:
        raise ValidationError("Asset name is required", code="INVALID_ASSET_NAME")
    if ".." in asset_name or asset_name.endswith(".") or not ASSET_NAME_RE.fullmatch(asset_name):
        raise ValidationError(
            f"Invalid asset name {asset_name!r}; use 1-128 alphanumeric, '.', '_', '-' chars",
            code="INVALID_ASSET_NAME",
        )
    return asset_name


def validate_source_bucket(payload_bucket: Any, configured_bucket: str) -> str:
    """Ensure the payload bucket matches the configured R2 bucket name."""
    if not isinstance(payload_bucket, str) or not payload_bucket.strip():
        raise ValidationError("Source bucket is required", code="INVALID_BUCKET")
    bucket = payload_bucket.strip()
    if bucket != configured_bucket:
        raise ValidationError(
            f"Source bucket {bucket!r} does not match configured bucket {configured_bucket!r}",
            code="BUCKET_MISMATCH",
        )
    return bucket


def validate_payload_event(
    payload: Any,
    *,
    configured_bucket: str,
) -> ValidatedEvent:
    """Validate the incoming Node 1 payload from Dagflows / queue consumer."""
    if not isinstance(payload, Mapping):
        raise ValidationError("Workflow payload must be a JSON object", code="INVALID_PAYLOAD")

    raw_event_id = payload.get("eventId")
    if not isinstance(raw_event_id, str) or not raw_event_id.strip():
        raise ValidationError("Payload field 'eventId' is required", code="INVALID_EVENT_ID")
    event_id = raw_event_id.strip()

    source = payload.get("source")
    if not isinstance(source, Mapping):
        raise ValidationError("Payload field 'source' must be an object", code="INVALID_SOURCE")

    bucket = validate_source_bucket(source.get("bucket"), configured_bucket)
    raw_key = source.get("key")
    original_filename, asset_name, input_extension = parse_preview_source_key(raw_key)
    assert isinstance(raw_key, str)

    raw_etag = source.get("eTag")
    expected_etag: str | None = None
    if raw_etag is not None:
        if not isinstance(raw_etag, str) or not raw_etag.strip():
            raise ValidationError("Source 'eTag' must be a non-empty string", code="INVALID_ETAG")
        expected_etag = raw_etag.strip().strip('"')

    raw_size = source.get("size")
    expected_size: int | None = None
    if raw_size is not None:
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
            raise ValidationError(
                "Source 'size' must be a non-negative integer", code="INVALID_SIZE"
            )
        expected_size = raw_size

    return ValidatedEvent(
        event_id=event_id,
        bucket=bucket,
        source_key=raw_key,
        original_filename=original_filename,
        asset_name=asset_name,
        input_extension=input_extension,
        expected_etag=expected_etag,
        expected_size=expected_size,
    )


def _parse_positive_int(raw: Any, field: str, *, max_value: int) -> int:
    if raw is None:
        raise ValidationError(f"Missing required R2 metadata: {field}", code="MISSING_METADATA")
    text = str(raw).strip()
    if not text:
        raise ValidationError(f"Missing required R2 metadata: {field}", code="MISSING_METADATA")
    if not _STRICT_INT_RE.fullmatch(text):
        raise ValidationError(
            f"Invalid integer metadata for {field}: {text!r}", code="INVALID_DIMENSIONS"
        )
    value = int(text)
    if value <= 0 or value > max_value:
        raise ValidationError(
            f"Metadata {field}={value} must be between 1 and {max_value}",
            code="INVALID_DIMENSIONS",
        )
    return value


def _parse_bool(raw: Any, field: str) -> bool:
    if raw is None:
        raise ValidationError(f"Missing required R2 metadata: {field}", code="MISSING_METADATA")
    text = str(raw).strip().lower()
    if not text:
        raise ValidationError(f"Missing required R2 metadata: {field}", code="MISSING_METADATA")
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValidationError(
        f"Invalid boolean metadata for {field}: {text!r} (expected 'true' or 'false')",
        code="INVALID_METADATA",
    )


def parse_formats(raw: Any) -> tuple[str, ...]:
    """Parse ``formats`` metadata as a JSON array string or comma-separated string."""
    if raw is None:
        raise ValidationError("Missing required R2 metadata: formats", code="MISSING_METADATA")

    items: list[str]
    if isinstance(raw, list):
        if not all(isinstance(item, str) for item in raw):
            raise ValidationError(
                "Metadata 'formats' JSON array must contain strings only",
                code="INVALID_FORMATS",
            )
        items = [item.strip().lower() for item in raw]
    else:
        text = str(raw).strip()
        if not text:
            raise ValidationError("Missing required R2 metadata: formats", code="MISSING_METADATA")
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValidationError(
                    f"Malformed JSON array in 'formats' metadata: {exc}",
                    code="INVALID_FORMATS",
                ) from exc
            if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
                raise ValidationError(
                    "Metadata 'formats' JSON value must be an array of format strings",
                    code="INVALID_FORMATS",
                )
            items = [item.strip().lower() for item in parsed]
        else:
            raw_parts = text.split(",")
            items = [part.strip().lower() for part in raw_parts]
            if any(part == "" for part in items):
                raise ValidationError(
                    "Metadata 'formats' contains empty format entry", code="INVALID_FORMATS"
                )

    if not items:
        raise ValidationError("At least one output format is required", code="MISSING_METADATA")

    deduped: list[str] = []
    for fmt in items:
        if fmt not in SUPPORTED_OUTPUT_FORMAT_SET:
            raise UnsupportedFormatError(
                f"Unsupported output format: {fmt!r}. Supported formats: "
                f"{', '.join(SUPPORTED_OUTPUT_FORMATS)}",
                code="UNSUPPORTED_OUTPUT_FORMAT",
            )
        if fmt not in deduped:
            deduped.append(fmt)

    return tuple(deduped)


def parse_processing_metadata(
    raw_metadata: Mapping[str, Any],
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
) -> ProcessingOptions:
    """Validate and normalize R2 custom object metadata into ``ProcessingOptions``."""
    if not isinstance(raw_metadata, Mapping):
        raise ValidationError("Object custom metadata must be a mapping", code="MISSING_METADATA")

    normalized: dict[str, Any] = {
        str(k).strip().lower(): v for k, v in raw_metadata.items() if k is not None
    }

    width = _parse_positive_int(normalized.get("width"), "width", max_value=max_dimension)
    height = _parse_positive_int(normalized.get("height"), "height", max_value=max_dimension)
    formats = parse_formats(normalized.get("formats"))
    compress = _parse_bool(normalized.get("compress"), "compress")
    remove_metadata = _parse_bool(normalized.get("remove-metadata"), "remove-metadata")
    preserve_transparency = _parse_bool(
        normalized.get("preserve-transparency"), "preserve-transparency"
    )

    raw_on_dup = normalized.get("on-duplicate")
    on_duplicate = (
        "replace"
        if raw_on_dup is None or str(raw_on_dup).strip() == ""
        else str(raw_on_dup).strip().lower()
    )
    if on_duplicate != "replace":
        raise ValidationError(
            f"Unsupported on-duplicate policy: {on_duplicate!r} (only 'replace' is supported)",
            code="INVALID_ON_DUPLICATE",
        )

    return ProcessingOptions(
        width=width,
        height=height,
        formats=formats,
        compress=compress,
        remove_metadata=remove_metadata,
        preserve_transparency=preserve_transparency,
        on_duplicate=on_duplicate,
    )


def validate_node1_output(payload: Any) -> dict[str, Any]:
    """Validate Node 1 output payload passed into Node 2."""
    if not isinstance(payload, Mapping):
        raise ValidationError("Node 2 input must be a JSON object", code="INVALID_NODE1_OUTPUT")

    asset_name = validate_asset_name(payload.get("asset_name"))

    original_filename = payload.get("original_filename")
    if (
        not isinstance(original_filename, str)
        or not original_filename
        or "/" in original_filename
        or "\\" in original_filename
        or ".." in original_filename
    ):
        raise ValidationError(
            "Node 1 output 'original_filename' is invalid", code="INVALID_NODE1_OUTPUT"
        )

    source_key = payload.get("source_key")
    expected_source_key = f"{PREVIEW_PREFIX}{original_filename}"
    if source_key != expected_source_key:
        raise ValidationError(
            f"Node 1 output 'source_key' ({source_key!r}) does not match {expected_source_key!r}",
            code="INVALID_NODE1_OUTPUT",
        )
    # Re-validate source_key structure to enforce previews/ direct-child invariant.
    parse_preview_source_key(source_key)

    variants = payload.get("variants")
    if not isinstance(variants, list) or not variants:
        raise ValidationError(
            "Node 1 output must contain at least one generated variant",
            code="INVALID_NODE1_OUTPUT",
        )

    validated_variants: list[dict[str, Any]] = []
    for index, variant in enumerate(variants):
        if not isinstance(variant, Mapping):
            raise ValidationError(
                f"Variant at index {index} must be an object", code="INVALID_NODE1_OUTPUT"
            )
        fmt = variant.get("format")
        key = variant.get("key")
        url = variant.get("url")
        width = variant.get("width")
        height = variant.get("height")
        content_type = variant.get("content_type")

        if not isinstance(fmt, str) or fmt not in SUPPORTED_OUTPUT_FORMAT_SET:
            raise ValidationError(
                f"Variant {index} has invalid format {fmt!r}", code="INVALID_NODE1_OUTPUT"
            )
        expected_key = f"{ASSETS_PREFIX}{asset_name}.{fmt}"
        if key != expected_key:
            raise ValidationError(
                f"Variant {index} key {key!r} does not match expected {expected_key!r}",
                code="INVALID_NODE1_OUTPUT",
            )
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValidationError(
                f"Variant {index} has invalid url {url!r}", code="INVALID_NODE1_OUTPUT"
            )
        if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
            raise ValidationError(
                f"Variant {index} has invalid width {width!r}", code="INVALID_NODE1_OUTPUT"
            )
        if isinstance(height, bool) or not isinstance(height, int) or height <= 0:
            raise ValidationError(
                f"Variant {index} has invalid height {height!r}", code="INVALID_NODE1_OUTPUT"
            )
        if not isinstance(content_type, str) or content_type != FORMAT_CONTENT_TYPES[fmt]:
            raise ValidationError(
                f"Variant {index} has invalid content_type {content_type!r}",
                code="INVALID_NODE1_OUTPUT",
            )

        validated_variants.append(
            {
                "format": fmt,
                "key": key,
                "url": url,
                "width": width,
                "height": height,
                "content_type": content_type,
            }
        )

    return {
        "asset_name": asset_name,
        "original_filename": original_filename,
        "source_key": source_key,
        "source_etag": str(payload.get("source_etag") or ""),
        "variants": validated_variants,
    }
