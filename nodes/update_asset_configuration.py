"""Node 2: Upsert public asset configuration in Cloudflare D1 and delete original preview."""

from __future__ import annotations

import logging
from typing import Any

from dagflows.runtime import Ctx

from shared.config import load_d1_config, load_r2_config
from shared.d1_client import D1Client
from shared.errors import StorageError
from shared.models import D1Variant, Node1Output, Node2Output, PreviewCleanupResult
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


def update_asset_configuration(
    payload: Node1Output,
    ctx: Ctx | None = None,
) -> Node2Output:
    """Node 2 entrypoint: upsert D1 configuration as public and delete original R2 preview."""
    return execute_update_and_cleanup(payload, ctx=ctx)
