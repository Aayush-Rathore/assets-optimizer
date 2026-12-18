"""Typed data contracts for Dagflows triggers, Node 1, and Node 2."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypedDict


class _SourceObjectRequired(TypedDict):
    bucket: str
    key: str


class SourceObject(_SourceObjectRequired, total=False):
    """Incoming R2 source object descriptor."""

    eTag: str
    size: int
    contentType: str | None


class _AssetUploadEventRequired(TypedDict):
    eventId: str
    source: SourceObject


class AssetUploadEvent(_AssetUploadEventRequired, total=False):
    """Trigger payload sent by the queue consumer into Node 1."""

    asset: dict[str, Any]
    output: dict[str, Any]


class OutputVariant(TypedDict):
    """Single uploaded variant metadata returned by Node 1."""

    format: str
    key: str
    url: str
    width: int
    height: int
    content_type: str


class Node1Output(TypedDict):
    """Structured JSON-compatible output returned by Node 1."""

    asset_name: str
    original_filename: str
    source_key: str
    source_etag: str
    variants: list[OutputVariant]


class D1Variant(TypedDict):
    """Variant entry stored inside D1 configurations.config_value."""

    format: str
    url: str
    width: int
    height: int


class _PreviewCleanupRequired(TypedDict):
    status: str
    key: str


class PreviewCleanupResult(_PreviewCleanupRequired, total=False):
    """Preview cleanup status details returned by Node 2."""

    error: str | None


class Node2Output(TypedDict):
    """Final workflow result returned by Node 2."""

    asset_name: str
    primary_url: str
    variants: list[D1Variant]
    d1_status: str
    preview_cleanup_status: str
    preview_cleanup: PreviewCleanupResult


class AssetFailure(TypedDict):
    """Failure entry recorded for a single preview object during batch execution."""

    source_key: str
    status: str
    code: str
    error: str


class SkippedPreview(TypedDict):
    """Entry recorded for a preview object skipped during batch scan."""

    source_key: str
    reason: str


class Node1BatchOutput(TypedDict):
    """Structured JSON-compatible batch output returned by Node 1."""

    total_found: int
    processed_count: int
    failed_count: int
    skipped_count: int
    processed: list[Node1Output]
    failed: list[AssetFailure]
    skipped: list[SkippedPreview]


class Node2BatchOutput(TypedDict):
    """Final batch workflow result returned by Node 2."""

    total_found: int
    succeeded_count: int
    failed_count: int
    skipped_count: int
    results: list[Node2Output]
    failures: list[AssetFailure]
    skipped: list[SkippedPreview]


@dataclass(frozen=True, slots=True)
class ProcessingOptions:
    """Validated image processing instructions extracted from R2 custom metadata."""

    width: int
    height: int
    formats: tuple[str, ...]
    compress: bool
    remove_metadata: bool
    preserve_transparency: bool
    on_duplicate: str


@dataclass(frozen=True, slots=True)
class ValidatedEvent:
    """Validated trigger event fields extracted from Node 1 payload."""

    event_id: str
    bucket: str
    source_key: str
    original_filename: str
    asset_name: str
    input_extension: str
    expected_etag: str | None
    expected_size: int | None
