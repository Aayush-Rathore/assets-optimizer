"""Dagflows workflow definition for the Foodazy two-node asset processing pipeline."""

from __future__ import annotations

from dagflows.authoring import Execution, Retry, RetryCategory, Workflow
from dagflows.runtime import Ctx

from nodes.process_and_upload_asset import process_and_upload_asset as _node1_process
from nodes.update_asset_configuration import update_asset_configuration as _node2_update
from shared.models import Node1BatchOutput, Node2BatchOutput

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

# Manual / empty-payload trigger: accepts empty POST or optional JSON.
asset_uploaded = wf.trigger("asset_uploaded")


@wf.node(
    depends=[asset_uploaded],
    execution=Execution(timeout_secs=300),
    retry=_RETRY_POLICY,
    env=[
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
        "CDN_BASE_URL",
    ],
)
def process_and_upload_asset(ctx: Ctx | None = None) -> Node1BatchOutput:
    """Node 1: Scan previews/ in R2, process assets sequentially, and upload variants to assets/."""
    return _node1_process(ctx=ctx)


@wf.node(
    depends=[process_and_upload_asset],
    execution=Execution(timeout_secs=180),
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
def update_asset_configuration(
    payload: Node1BatchOutput, ctx: Ctx | None = None
) -> Node2BatchOutput:
    """Node 2: Upsert public asset configs in D1 and delete processed previews from R2."""
    return _node2_update(payload, ctx=ctx)
