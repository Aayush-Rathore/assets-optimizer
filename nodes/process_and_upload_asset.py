"""Node 1: Fetch preview image from R2, validate, resize/encode, and upload variants."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any

from dagflows.runtime import Ctx

from shared.config import PipelineSettings, load_pipeline_settings, load_r2_config
from shared.image_processor import process_image_file
from shared.models import AssetUploadEvent, Node1Output, OutputVariant
from shared.r2_client import R2Client
from shared.validators import (
    ASSETS_PREFIX,
    parse_processing_metadata,
    validate_payload_event,
)

_FALLBACK_LOGGER = logging.getLogger("foodazy.node1")


def _log(ctx: Ctx | None) -> logging.Logger:
    return ctx.log if ctx is not None else _FALLBACK_LOGGER


def execute_process_and_upload(
    payload: AssetUploadEvent | dict[str, Any],
    *,
    ctx: Ctx | None = None,
    r2_client: R2Client | None = None,
    settings: PipelineSettings | None = None,
) -> Node1Output:
    """Execute Node 1 with injectable R2 client and pipeline settings for testing."""
    logger = _log(ctx)
    client = r2_client or R2Client(load_r2_config())
    cfg = settings or load_pipeline_settings()

    event = validate_payload_event(payload, configured_bucket=client.bucket_name)
    logger.info(
        "node=process_and_upload_asset event_id=%s source_key=%s asset_name=%s",
        event.event_id,
        event.source_key,
        event.asset_name,
    )

    head_meta = client.head_object(event.source_key)
    options = parse_processing_metadata(
        head_meta.custom_metadata,
        max_dimension=cfg.max_dimension,
    )

    with tempfile.TemporaryDirectory(prefix="foodazy-asset-") as tmp_dir:
        local_source = Path(tmp_dir) / event.original_filename
        downloaded_meta = client.download_object(
            event.source_key,
            local_source,
            max_bytes=cfg.max_source_bytes,
        )

        inspected, encoded_variants = process_image_file(
            local_source,
            options,
            max_pixels=cfg.max_pixels,
        )

    logger.info(
        "processed source_key=%s src=%dx%d (%s, alpha=%s) -> target=%dx%d formats=%s",
        event.source_key,
        inspected.source_width,
        inspected.source_height,
        inspected.source_format,
        inspected.has_transparent_pixels,
        options.width,
        options.height,
        ",".join(options.formats),
    )

    uploaded_variants: list[OutputVariant] = []
    for variant in encoded_variants:
        dest_key = f"{ASSETS_PREFIX}{event.asset_name}.{variant.format}"
        client.put_object(
            dest_key,
            variant.data,
            content_type=variant.content_type,
        )
        uploaded_variants.append(
            {
                "format": variant.format,
                "key": dest_key,
                "url": f"{cfg.cdn_base_url}/{dest_key}",
                "width": variant.width,
                "height": variant.height,
                "content_type": variant.content_type,
            }
        )

    source_etag = downloaded_meta.etag or head_meta.etag or (event.expected_etag or "")

    return {
        "asset_name": event.asset_name,
        "original_filename": event.original_filename,
        "source_key": event.source_key,
        "source_etag": source_etag,
        "variants": uploaded_variants,
    }


def process_and_upload_asset(
    payload: AssetUploadEvent,
    ctx: Ctx | None = None,
) -> Node1Output:
    """Node 1 entrypoint: fetch, validate, process, and upload all requested variants to R2."""
    return execute_process_and_upload(payload, ctx=ctx)
