"""Node 1: Fetch preview image from R2, validate, resize/encode, and upload variants."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any

from dagflows.runtime import Ctx

from shared.config import PipelineSettings, load_pipeline_settings, load_r2_config
from shared.errors import ConfigurationError, PipelineError
from shared.image_processor import process_image_file
from shared.models import (
    AssetFailure,
    AssetUploadEvent,
    Node1BatchOutput,
    Node1Output,
    OutputVariant,
    SkippedPreview,
)
from shared.r2_client import R2Client
from shared.validators import (
    ASSETS_PREFIX,
    PREVIEW_PREFIX,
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


def execute_process_all_previews(
    *,
    ctx: Ctx | None = None,
    r2_client: R2Client | None = None,
    settings: PipelineSettings | None = None,
) -> Node1BatchOutput:
    """Scan ``previews/`` and process every direct child asset sequentially."""
    logger = _log(ctx)
    client = r2_client or R2Client(load_r2_config())
    cfg = settings or load_pipeline_settings()

    keys = client.list_preview_objects(prefix=PREVIEW_PREFIX)
    logger.info("node=process_and_upload_asset mode=batch found=%d", len(keys))

    processed: list[Node1Output] = []
    failed: list[AssetFailure] = []
    skipped: list[SkippedPreview] = []

    for key in keys:
        filename = key[len(PREVIEW_PREFIX) :] if key.startswith(PREVIEW_PREFIX) else key
        if not filename or "/" in filename or "\\" in filename:
            logger.info("skipping nested preview key=%s", key)
            skipped.append({"source_key": key, "reason": "nested_preview"})
            continue

        event_payload: AssetUploadEvent = {
            "eventId": f"manual:{key}",
            "source": {
                "bucket": client.bucket_name,
                "key": key,
            },
        }
        try:
            item_output = execute_process_and_upload(
                event_payload,
                ctx=ctx,
                r2_client=client,
                settings=cfg,
            )
            processed.append(item_output)
        except ConfigurationError:
            raise
        except PipelineError as exc:
            logger.warning(
                "asset_processing_failed key=%s code=%s error=%s",
                key,
                exc.code,
                exc.message,
            )
            failed.append(
                {
                    "source_key": key,
                    "status": "failed",
                    "code": exc.code or "PIPELINE_ERROR",
                    "error": exc.message,
                }
            )

    logger.info(
        "batch_node1_complete total=%d processed=%d failed=%d skipped=%d",
        len(keys),
        len(processed),
        len(failed),
        len(skipped),
    )

    return {
        "total_found": len(keys),
        "processed_count": len(processed),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "processed": processed,
        "failed": failed,
        "skipped": skipped,
    }


def process_and_upload_asset(ctx: Ctx | None = None) -> Node1BatchOutput:
    """Node 1 entrypoint: scan ``previews/`` and process all pending assets sequentially."""
    return execute_process_all_previews(ctx=ctx)
