"""Node 2: Upsert public asset configuration in Cloudflare D1 and delete original preview."""

from __future__ import annotations

import logging
from typing import Any

from dagflows.runtime import Ctx

from shared.config import load_d1_config, load_r2_config
from shared.d1_client import D1Client
from shared.errors import ConfigurationError, PipelineError, StorageError
from shared.models import (
    AssetFailure,
    D1Variant,
    Node1BatchOutput,
    Node1Output,
    Node2BatchOutput,
    Node2Output,
    PreviewCleanupResult,
    SkippedPreview,
)
from shared.r2_client import R2Client
from shared.validators import validate_node1_output

_FALLBACK_LOGGER = logging.getLogger("foodazy.node2")


def _log(ctx: Ctx | None) -> logging.Logger:
    return ctx.log if ctx is not None else _FALLBACK_LOGGER


def execute_update_and_cleanup(
    payload: Node1Output | dict[str, Any],
    *,
    ctx: Ctx | None = None,
    d1_client: D1Client | None = None,
    r2_client: R2Client | None = None,
) -> Node2Output:
    """Execute Node 2 with injectable D1 and R2 clients for testing."""
    logger = _log(ctx)
    validated = validate_node1_output(payload)

    asset_name: str = validated["asset_name"]
    original_filename: str = validated["original_filename"]
    source_key: str = validated["source_key"]
    variants_in: list[dict[str, Any]] = validated["variants"]

    d1_variants: list[D1Variant] = [
        {
            "format": str(v["format"]),
            "url": str(v["url"]),
            "width": int(v["width"]),
            "height": int(v["height"]),
        }
        for v in variants_in
    ]
    primary_url = d1_variants[0]["url"]

    config_value: dict[str, Any] = {
        "url": primary_url,
        "original_filename": original_filename,
        "variants": d1_variants,
    }

    db = d1_client or D1Client(load_d1_config())
    db_result = db.upsert_asset_configuration(
        asset_name=asset_name,
        config_value=config_value,
        description=f"Optimized asset variants for {original_filename}",
    )
    logger.info(
        "d1_upserted config_key=%s is_public=1 primary_url=%s",
        db_result["config_key"],
        primary_url,
    )

    storage = r2_client or R2Client(load_r2_config())
    cleanup_result: PreviewCleanupResult
    try:
        storage.delete_object(source_key)
        cleanup_result = {
            "status": "deleted",
            "key": source_key,
        }
        logger.info("preview_deleted key=%s", source_key)
    except StorageError as exc:
        # D1 succeeded; report cleanup failure without losing the published asset.
        logger.warning(
            "preview_cleanup_failed key=%s error=%s",
            source_key,
            exc.message,
        )
        cleanup_result = {
            "status": "failed",
            "key": source_key,
            "error": exc.message,
        }

    return {
        "asset_name": asset_name,
        "primary_url": primary_url,
        "variants": d1_variants,
        "d1_status": "updated",
        "preview_cleanup_status": cleanup_result["status"],
        "preview_cleanup": cleanup_result,
    }


def execute_update_all_configurations(
    payload: Node1BatchOutput | dict[str, Any],
    *,
    ctx: Ctx | None = None,
    d1_client: D1Client | None = None,
    r2_client: R2Client | None = None,
) -> Node2BatchOutput:
    """Upsert D1 configs and delete original previews sequentially for a Node 1 batch."""
    logger = _log(ctx)

    processed_items = list(payload.get("processed") or [])
    prior_failures: list[AssetFailure] = list(payload.get("failed") or [])
    skipped: list[SkippedPreview] = list(payload.get("skipped") or [])
    total_found = int(
        payload.get("total_found", len(processed_items) + len(prior_failures) + len(skipped))
    )

    if not processed_items:
        logger.info(
            "node=update_asset_configuration no_assets_to_finalize total=%d failed=%d skipped=%d",
            total_found,
            len(prior_failures),
            len(skipped),
        )
        return {
            "total_found": total_found,
            "succeeded_count": 0,
            "failed_count": len(prior_failures),
            "skipped_count": len(skipped),
            "results": [],
            "failures": prior_failures,
            "skipped": skipped,
        }

    db = d1_client or D1Client(load_d1_config())
    storage = r2_client or R2Client(load_r2_config())

    results: list[Node2Output] = []
    failures: list[AssetFailure] = list(prior_failures)

    for item in processed_items:
        source_key = str(item.get("source_key", ""))
        try:
            res = execute_update_and_cleanup(
                item,
                ctx=ctx,
                d1_client=db,
                r2_client=storage,
            )
            results.append(res)
        except ConfigurationError:
            raise
        except PipelineError as exc:
            logger.warning(
                "asset_finalize_failed key=%s code=%s error=%s",
                source_key,
                exc.code,
                exc.message,
            )
            failures.append(
                {
                    "source_key": source_key,
                    "status": "failed",
                    "code": exc.code or "PIPELINE_ERROR",
                    "error": exc.message,
                }
            )

    logger.info(
        "batch_node2_complete total=%d succeeded=%d failed=%d skipped=%d",
        total_found,
        len(results),
        len(failures),
        len(skipped),
    )

    return {
        "total_found": total_found,
        "succeeded_count": len(results),
        "failed_count": len(failures),
        "skipped_count": len(skipped),
        "results": results,
        "failures": failures,
        "skipped": skipped,
    }


def update_asset_configuration(
    payload: Node1BatchOutput,
    ctx: Ctx | None = None,
) -> Node2BatchOutput:
    """Node 2 entrypoint: upsert D1 configs as public and delete processed previews from R2."""
    return execute_update_all_configurations(payload, ctx=ctx)
