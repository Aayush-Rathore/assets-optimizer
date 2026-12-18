"""Dagflows workflow definition for the Foodazy two-node asset processing pipeline."""

from __future__ import annotations

from dagflows.authoring import Execution, Retry, RetryCategory, Workflow
from dagflows.runtime import Ctx

from nodes.process_and_upload_asset import process_and_upload_asset as _node1_process
from nodes.update_asset_configuration import update_asset_configuration as _node2_update
from shared.models import AssetUploadEvent, Node1Output, Node2Output

_RETRY_POLICY = Retry(
    max_attempts=3,
    initial_backoff_ms=2_000,
    max_backoff_ms=30_000,
    retry_on=[RetryCategory.INFRASTRUCTURE, RetryCategory.TIMEOUT],
)

wf = Workflow(
    "foodazy-asset-pipeline",
    version="3.12",
    max_concurrent_nodes=1,
    retry=_RETRY_POLICY,
)

asset_uploaded = wf.trigger("asset_uploaded", event=AssetUploadEvent)


@wf.node(
    depends=[asset_uploaded],
    execution=Execution(timeout_secs=120),
    retry=_RETRY_POLICY,
    env=[
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
        "CDN_BASE_URL",
    ],
)
def process_and_upload_asset(payload: AssetUploadEvent, ctx: Ctx | None = None) -> Node1Output:
    """Node 1: Fetch source preview from R2, validate, process, and upload variants to assets/."""
    return _node1_process(payload, ctx=ctx)


@wf.node(
    depends=[process_and_upload_asset],
    execution=Execution(timeout_secs=60),
    retry=_RETRY_POLICY,
    env=[
        "CLOUDFLARE_ACCOUNT_ID",
        "D1_DATABASE_ID",
        "CLOUDFLARE_API_TOKEN",
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
    ],
)
def update_asset_configuration(payload: Node1Output, ctx: Ctx | None = None) -> Node2Output:
    """Node 2: Upsert public asset configuration in D1 and delete the original preview from R2."""
    return _node2_update(payload, ctx=ctx)
