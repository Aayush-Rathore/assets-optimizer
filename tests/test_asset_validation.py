"""Validation tests for keys, filenames, buckets, R2 metadata, and node contracts."""

from __future__ import annotations

import pytest

from shared.errors import UnsupportedFormatError, ValidationError
from shared.validators import (
    parse_formats,
    parse_preview_source_key,
    parse_processing_metadata,
    validate_node1_output,
    validate_payload_event,
)


class TestPreviewKeyValidation:
    def test_valid_direct_preview_keys(self) -> None:
        assert parse_preview_source_key("previews/pizza.png") == ("pizza.png", "pizza", "png")
        assert parse_preview_source_key("previews/restaurant-logo.png") == (
            "restaurant-logo.png",
            "restaurant-logo",
            "png",
        )
        assert parse_preview_source_key("previews/burger.JPEG") == ("burger.JPEG", "burger", "jpeg")

    @pytest.mark.parametrize(
        "bad_key",
        [
            "",
            "assets/pizza.png",
            "previews/",
            "previews/nested/pizza.png",
            "previews/..%2fpizza.png",
            "previews/../pizza.png",
            "previews/..png",
            "previews/pizza",
            "previews/.hidden.png",
            "previews/pizza.png ",
            "previews/bad\\path.png",
        ],
    )
    def test_rejects_disallowed_or_traversal_keys(self, bad_key: str) -> None:
        with pytest.raises(ValidationError):
            parse_preview_source_key(bad_key)

    def test_rejects_unsupported_input_extension(self) -> None:
        with pytest.raises(UnsupportedFormatError):
            parse_preview_source_key("previews/pizza.gif")


class TestPayloadAndMetadataValidation:
    def test_rejects_bucket_mismatch(self) -> None:
        payload = {
            "eventId": "evt-1",
            "source": {"bucket": "evil-bucket", "key": "previews/pizza.png"},
        }
        with pytest.raises(ValidationError, match="does not match configured bucket"):
            validate_payload_event(payload, configured_bucket="foodazy")

    def test_parses_comma_and_json_array_formats(self) -> None:
        assert parse_formats("webp, avif") == ("webp", "avif")
        assert parse_formats('["WEBP", "png", "webp"]') == ("webp", "png")

    @pytest.mark.parametrize(
        "bad_formats",
        ["", "[]", "webp,", "webp,gif", '["webp", 123]', "[invalid-json"],
    )
    def test_rejects_invalid_formats(self, bad_formats: str) -> None:
        with pytest.raises(ValidationError):
            parse_formats(bad_formats)

    def test_missing_required_metadata_fails(self) -> None:
        with pytest.raises(ValidationError, match="Missing required R2 metadata: width"):
            parse_processing_metadata({"height": "64", "formats": "webp"})

        with pytest.raises(ValidationError, match="Missing required R2 metadata: compress"):
            parse_processing_metadata(
                {
                    "width": "64",
                    "height": "64",
                    "formats": "webp",
                }
            )

    @pytest.mark.parametrize(
        "bad_dims",
        [
            {"width": "0", "height": "64"},
            {"width": "-10", "height": "64"},
            {"width": "64.5", "height": "64"},
            {"width": "10001", "height": "64"},
            {"width": "abc", "height": "64"},
        ],
    )
    def test_rejects_invalid_dimensions(self, bad_dims: dict[str, str]) -> None:
        meta = {
            **bad_dims,
            "formats": "webp",
            "compress": "true",
            "remove-metadata": "true",
            "preserve-transparency": "true",
            "on-duplicate": "replace",
        }
        with pytest.raises(ValidationError):
            parse_processing_metadata(meta)

    def test_rejects_unsupported_on_duplicate(self) -> None:
        meta = {
            "width": "64",
            "height": "64",
            "formats": "webp",
            "compress": "true",
            "remove-metadata": "true",
            "preserve-transparency": "true",
            "on-duplicate": "skip",
        }
        with pytest.raises(ValidationError, match="on-duplicate"):
            parse_processing_metadata(meta)

    def test_validate_node1_output_rejects_invalid_source_key(self) -> None:
        bad = {
            "asset_name": "pizza",
            "original_filename": "pizza.png",
            "source_key": "assets/pizza.png",
            "source_etag": "abc",
            "variants": [
                {
                    "format": "webp",
                    "key": "assets/pizza.webp",
                    "url": "https://cdn.foodazy.com/assets/pizza.webp",
                    "width": 64,
                    "height": 64,
                    "content_type": "image/webp",
                }
            ],
        }
        with pytest.raises(ValidationError):
            validate_node1_output(bad)
