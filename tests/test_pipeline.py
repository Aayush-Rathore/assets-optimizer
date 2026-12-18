"""End-to-end 2-node pipeline tests covering all 12 test scenarios and Dagflows CLI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from nodes.process_and_upload_asset import execute_process_and_upload
from nodes.update_asset_configuration import execute_update_and_cleanup
from shared.config import D1Config, PipelineSettings, R2Config
from shared.d1_client import D1Client
from shared.errors import (
    DatabaseError,
    SourceNotFoundError,
    StorageError,
    UnsupportedFormatError,
    ValidationError,
)
from shared.models import AssetUploadEvent, Node1Output, Node2Output
from shared.r2_client import R2Client
from tests.conftest import (
    FakeD1Session,
    FakeHTTPResponse,
    FakeS3Client,
    make_jpeg_bytes,
    make_png_bytes,
)
from workflow import process_and_upload_asset, update_asset_configuration, wf


def _run_two_nodes(
    payload: AssetUploadEvent,
    *,
    r2_config: R2Config,
    d1_config: D1Config,
    settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> tuple[Node1Output, Node2Output]:
    r2 = R2Client(r2_config, s3_client=fake_s3)
    d1 = D1Client(d1_config, session=fake_d1_session)  # type: ignore[arg-type]
    node1_out = execute_process_and_upload(payload, r2_client=r2, settings=settings)
    node2_out = execute_update_and_cleanup(node1_out, d1_client=d1, r2_client=r2)
    return node1_out, node2_out


def _event(key: str, *, bucket: str = "foodazy", event_id: str = "evt-1") -> AssetUploadEvent:
    return {
        "eventId": event_id,
        "source": {
            "bucket": bucket,
            "key": key,
            "eTag": "source-etag",
        },
    }


def _meta(
    *,
    width: str = "64",
    height: str = "64",
    formats: str = "webp",
    compress: str = "true",
    remove_metadata: str = "true",
    preserve_transparency: str = "true",
    on_duplicate: str = "replace",
) -> dict[str, str]:
    return {
        "width": width,
        "height": height,
        "formats": formats,
        "compress": compress,
        "remove-metadata": remove_metadata,
        "preserve-transparency": preserve_transparency,
        "on-duplicate": on_duplicate,
    }


def test_1_512_png_to_64_webp_and_12_successful_cleanup(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed("previews/pizza.png", make_png_bytes(512, 512), metadata=_meta())

    node1_out, node2_out = _run_two_nodes(
        _event("previews/pizza.png"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )

    assert node1_out["asset_name"] == "pizza"
    assert node1_out["variants"][0]["key"] == "assets/pizza.webp"
    assert "assets/pizza.webp" in fake_s3.objects
    assert "previews/pizza.png" not in fake_s3.objects
    assert node2_out["primary_url"] == "https://cdn.foodazy.com/assets/pizza.webp"
    assert node2_out["d1_status"] == "updated"
    assert node2_out["preview_cleanup_status"] == "deleted"

    rows = fake_d1_session.fetch_all_configs()
    assert len(rows) == 1
    assert rows[0]["config_key"] == "assets.pizza"
    assert rows[0]["is_public"] == 1


def test_2_transparent_png_to_transparent_webp(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed(
        "previews/restaurant-logo.png",
        make_png_bytes(256, 256, mode="RGBA", color=(0, 128, 255, 0)),
        metadata=_meta(preserve_transparency="true", formats="webp"),
    )

    _, node2_out = _run_two_nodes(
        _event("previews/restaurant-logo.png"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )
    assert node2_out["primary_url"] == "https://cdn.foodazy.com/assets/restaurant-logo.webp"
    with Image.open(io.BytesIO(fake_s3.objects["assets/restaurant-logo.webp"].body)) as img:
        assert img.has_transparency_data
        pixel = img.convert("RGBA").getpixel((0, 0))
        assert isinstance(pixel, tuple)
        assert pixel[3] == 0


def test_3_jpeg_to_webp(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed(
        "previews/burger.jpg",
        make_jpeg_bytes(256, 256, orientation=6),
        metadata=_meta(formats="webp", preserve_transparency="false"),
        content_type="image/jpeg",
    )

    _, node2_out = _run_two_nodes(
        _event("previews/burger.jpg"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )
    assert node2_out["asset_name"] == "burger"
    assert "assets/burger.webp" in fake_s3.objects
    assert "previews/burger.jpg" not in fake_s3.objects


def test_4_multiple_output_formats(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed(
        "previews/combo.png",
        make_png_bytes(512, 512, mode="RGBA", color=(255, 100, 0, 128)),
        metadata=_meta(formats='["webp", "avif", "png"]'),
    )

    node1_out, node2_out = _run_two_nodes(
        _event("previews/combo.png"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )
    assert [v["format"] for v in node1_out["variants"]] == ["webp", "avif", "png"]
    assert "assets/combo.webp" in fake_s3.objects
    assert "assets/combo.avif" in fake_s3.objects
    assert "assets/combo.png" in fake_s3.objects
    assert node2_out["primary_url"] == "https://cdn.foodazy.com/assets/combo.webp"


def test_5_aspect_ratio_mismatch_keeps_preview_and_skips_d1(
    r2_config: R2Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed(
        "previews/banner.png",
        make_png_bytes(800, 400),
        metadata=_meta(width="64", height="64"),
    )
    r2 = R2Client(r2_config, s3_client=fake_s3)

    with pytest.raises(ValidationError, match="Aspect ratio mismatch"):
        execute_process_and_upload(
            _event("previews/banner.png"), r2_client=r2, settings=pipeline_settings
        )

    assert "previews/banner.png" in fake_s3.objects
    assert fake_s3.put_calls == []
    assert fake_d1_session.requests_log == []


def test_6_missing_metadata_fails(
    r2_config: R2Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
) -> None:
    fake_s3.seed("previews/pizza.png", make_png_bytes(128, 128), metadata={"width": "64"})
    r2 = R2Client(r2_config, s3_client=fake_s3)

    with pytest.raises(ValidationError, match="Missing required R2 metadata"):
        execute_process_and_upload(
            _event("previews/pizza.png"), r2_client=r2, settings=pipeline_settings
        )
    assert "previews/pizza.png" in fake_s3.objects


def test_7_unsupported_format_fails(
    r2_config: R2Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
) -> None:
    fake_s3.seed(
        "previews/pizza.png",
        make_png_bytes(128, 128),
        metadata=_meta(formats="webp,tiff"),
    )
    r2 = R2Client(r2_config, s3_client=fake_s3)

    with pytest.raises(UnsupportedFormatError, match="tiff"):
        execute_process_and_upload(
            _event("previews/pizza.png"), r2_client=r2, settings=pipeline_settings
        )


def test_8_existing_asset_replacement(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed("previews/pizza.png", make_png_bytes(256, 256), metadata=_meta(formats="webp"))
    _run_two_nodes(
        _event("previews/pizza.png", event_id="evt-v1"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )
    first_bytes = fake_s3.objects["assets/pizza.webp"].body

    # Upload replacement preview with new dimensions & color -> deterministic keys replaced
    fake_s3.seed(
        "previews/pizza.png",
        make_png_bytes(256, 256, color=(0, 255, 0)),
        metadata=_meta(width="128", height="128", formats="webp,avif"),
        etag="source-etag-v2",
    )
    _, node2_v2 = _run_two_nodes(
        _event("previews/pizza.png", event_id="evt-v2"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )
    assert fake_s3.objects["assets/pizza.webp"].body != first_bytes
    assert "assets/pizza.avif" in fake_s3.objects
    rows = fake_d1_session.fetch_all_configs()
    assert len(rows) == 1
    assert json.loads(rows[0]["config_value"])["variants"][0]["width"] == 128
    assert node2_v2["preview_cleanup_status"] == "deleted"


def test_9_r2_upload_failure_aborts_node1_without_node2_or_preview_delete(
    r2_config: R2Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed(
        "previews/pizza.png",
        make_png_bytes(128, 128),
        metadata=_meta(formats="webp,avif"),
    )
    fake_s3.fail_put_keys.add("assets/pizza.avif")
    r2 = R2Client(r2_config, s3_client=fake_s3)

    with pytest.raises(StorageError) as exc:
        execute_process_and_upload(
            _event("previews/pizza.png"), r2_client=r2, settings=pipeline_settings
        )

    assert exc.value.category == "infrastructure"
    assert exc.value.abort is False
    assert "previews/pizza.png" in fake_s3.objects
    assert fake_d1_session.requests_log == []


def test_10_d1_failure_retains_preview(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed("previews/pizza.png", make_png_bytes(128, 128), metadata=_meta())
    fake_d1_session.forced_response = FakeHTTPResponse(
        500, {"success": False, "errors": [{"code": 500, "message": "D1 internal error"}]}
    )

    r2 = R2Client(r2_config, s3_client=fake_s3)
    d1 = D1Client(d1_config, session=fake_d1_session)  # type: ignore[arg-type]
    node1_out = execute_process_and_upload(
        _event("previews/pizza.png"), r2_client=r2, settings=pipeline_settings
    )

    with pytest.raises(DatabaseError) as exc:
        execute_update_and_cleanup(node1_out, d1_client=d1, r2_client=r2)

    assert exc.value.category == "infrastructure"
    assert "previews/pizza.png" in fake_s3.objects
    assert fake_s3.delete_calls == []


def test_11_duplicate_event_idempotency_and_missing_preview_after_cleanup(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed("previews/pizza.png", make_png_bytes(128, 128), metadata=_meta())

    # First delivery succeeds and deletes preview
    _run_two_nodes(
        _event("previews/pizza.png", event_id="evt-dup"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )
    assert "assets/pizza.webp" in fake_s3.objects
    assert "previews/pizza.png" not in fake_s3.objects

    # Re-delivering Node 2 alone is idempotent even when preview was already deleted
    r2 = R2Client(r2_config, s3_client=fake_s3)
    d1 = D1Client(d1_config, session=fake_d1_session)  # type: ignore[arg-type]
    node2_repeat = execute_update_and_cleanup(
        {
            "asset_name": "pizza",
            "original_filename": "pizza.png",
            "source_key": "previews/pizza.png",
            "source_etag": "source-etag",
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
        },
        d1_client=d1,
        r2_client=r2,
    )
    assert node2_repeat["d1_status"] == "updated"
    assert len(fake_d1_session.fetch_all_configs()) == 1

    # Re-running Node 1 after preview deletion fails cleanly as permanent SourceNotFoundError
    with pytest.raises(SourceNotFoundError):
        execute_process_and_upload(
            _event("previews/pizza.png", event_id="evt-dup"),
            r2_client=r2,
            settings=pipeline_settings,
        )
    assert "assets/pizza.webp" in fake_s3.objects


def test_12_preview_deletion_failure_reports_cleanup_failure_without_losing_asset(
    r2_config: R2Config,
    d1_config: D1Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    fake_s3.seed("previews/pizza.png", make_png_bytes(128, 128), metadata=_meta())
    fake_s3.fail_delete_keys.add("previews/pizza.png")

    _, node2_out = _run_two_nodes(
        _event("previews/pizza.png"),
        r2_config=r2_config,
        d1_config=d1_config,
        settings=pipeline_settings,
        fake_s3=fake_s3,
        fake_d1_session=fake_d1_session,
    )

    assert node2_out["d1_status"] == "updated"
    assert node2_out["preview_cleanup_status"] == "failed"
    assert node2_out["preview_cleanup"]["status"] == "failed"
    assert "assets/pizza.webp" in fake_s3.objects
    assert len(fake_d1_session.fetch_all_configs()) == 1


def test_node1_does_not_require_d1_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    r2_config: R2Config,
    pipeline_settings: PipelineSettings,
    fake_s3: FakeS3Client,
) -> None:
    for key in ("CLOUDFLARE_ACCOUNT_ID", "D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    fake_s3.seed("previews/pizza.png", make_png_bytes(128, 128), metadata=_meta())
    r2 = R2Client(r2_config, s3_client=fake_s3)

    out = execute_process_and_upload(
        _event("previews/pizza.png"),
        r2_client=r2,
        settings=pipeline_settings,
    )
    assert out["asset_name"] == "pizza"


def test_workflow_node_refs_execute_with_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    monkeypatch.setenv("R2_ACCOUNT_ID", "acc-123")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "r2-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "foodazy")
    monkeypatch.setenv("CDN_BASE_URL", "https://cdn.foodazy.com")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "cf-acc-123")
    monkeypatch.setenv("D1_DATABASE_ID", "db-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-123")

    fake_s3.seed("previews/", b"")
    fake_s3.seed(
        "previews/pizza.png",
        make_png_bytes(256, 256),
        metadata=_meta(formats="webp,avif"),
    )
    fake_s3.seed(
        "previews/burger.png",
        make_png_bytes(128, 128),
        metadata=_meta(formats="webp"),
    )
    monkeypatch.setattr("shared.r2_client.boto3.client", lambda *args, **kwargs: fake_s3)
    monkeypatch.setattr("shared.d1_client.requests.Session", lambda: fake_d1_session)

    node1_out = process_and_upload_asset()
    assert node1_out["total_found"] == 2
    assert node1_out["processed_count"] == 2
    assert node1_out["failed_count"] == 0

    node2_out = update_asset_configuration(node1_out)

    assert node2_out["total_found"] == 2
    assert node2_out["succeeded_count"] == 2
    assert node2_out["failed_count"] == 0
    assert node2_out["skipped_count"] == 0
    assert [r["asset_name"] for r in node2_out["results"]] == ["burger", "pizza"]
    assert "previews/pizza.png" not in fake_s3.objects
    assert "previews/burger.png" not in fake_s3.objects
    assert "assets/pizza.webp" in fake_s3.objects
    assert "assets/pizza.avif" in fake_s3.objects
    assert "assets/burger.webp" in fake_s3.objects


def test_manual_batch_empty_previews_is_clean_noop(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    monkeypatch.setenv("R2_ACCOUNT_ID", "acc-123")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "r2-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "foodazy")
    monkeypatch.setenv("CDN_BASE_URL", "https://cdn.foodazy.com")
    for key in ("CLOUDFLARE_ACCOUNT_ID", "D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN"):
        monkeypatch.delenv(key, raising=False)

    fake_s3.seed("previews/", b"")
    monkeypatch.setattr("shared.r2_client.boto3.client", lambda *args, **kwargs: fake_s3)

    node1_out = process_and_upload_asset()
    node2_out = update_asset_configuration(node1_out)

    assert node1_out["total_found"] == 0
    assert node1_out["processed_count"] == 0
    assert node2_out["succeeded_count"] == 0
    assert node2_out["failed_count"] == 0
    assert node2_out["results"] == []
    assert fake_d1_session.requests_log == []


def test_manual_batch_isolates_invalid_nested_and_missing_meta_assets(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: FakeS3Client,
    fake_d1_session: FakeD1Session,
) -> None:
    monkeypatch.setenv("R2_ACCOUNT_ID", "acc-123")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "r2-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "foodazy")
    monkeypatch.setenv("CDN_BASE_URL", "https://cdn.foodazy.com")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "cf-acc-123")
    monkeypatch.setenv("D1_DATABASE_ID", "db-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-123")

    fake_s3.seed("previews/", b"")
    fake_s3.seed("previews/pav_bhaji.png", make_png_bytes(128, 128), metadata=_meta())
    fake_s3.seed("previews/bad name (1).png", make_png_bytes(128, 128), metadata=_meta())
    fake_s3.seed("previews/no_meta.png", make_png_bytes(128, 128), metadata={})
    fake_s3.seed("previews/nested/skip.png", make_png_bytes(128, 128), metadata=_meta())

    monkeypatch.setattr("shared.r2_client.boto3.client", lambda *args, **kwargs: fake_s3)
    monkeypatch.setattr("shared.d1_client.requests.Session", lambda: fake_d1_session)

    node1_out = process_and_upload_asset()
    node2_out = update_asset_configuration(node1_out)

    assert node2_out["total_found"] == 4
    assert node2_out["succeeded_count"] == 1
    assert node2_out["failed_count"] == 2
    assert node2_out["skipped_count"] == 1
    assert [r["asset_name"] for r in node2_out["results"]] == ["pav_bhaji"]
    assert {f["source_key"] for f in node2_out["failures"]} == {
        "previews/bad name (1).png",
        "previews/no_meta.png",
    }
    assert node2_out["skipped"] == [
        {"source_key": "previews/nested/skip.png", "reason": "nested_preview"}
    ]
    # Valid preview deleted; invalid previews retained for inspection.
    assert "previews/pav_bhaji.png" not in fake_s3.objects
    assert "assets/pav_bhaji.webp" in fake_s3.objects
    assert "previews/bad name (1).png" in fake_s3.objects
    assert "previews/no_meta.png" in fake_s3.objects
    assert "previews/nested/skip.png" in fake_s3.objects


def test_dagflows_manifest_has_exactly_two_nodes() -> None:
    manifest = wf.manifest()
    assert len(manifest["nodes"]) == 2
    assert [n["key"] for n in manifest["nodes"]] == [
        "process_and_upload_asset",
        "update_asset_configuration",
    ]
    assert manifest["nodes"][0]["triggered_by"] == ["asset_uploaded"]
    assert manifest["nodes"][1]["depends"] == ["process_and_upload_asset"]
    assert "schema" not in manifest["triggers"][0]


def test_dagflows_dev_run_envelope_reports_structured_failure_on_missing_creds(
    tmp_path: Path,
) -> None:
    fixture_file = tmp_path / "event.json"
    fixture_file.write_text("{}", encoding="utf-8")

    env = dict(os.environ)
    for k in (
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
        "CDN_BASE_URL",
    ):
        env.pop(k, None)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "dagflows",
            "--json",
            "dev",
            "run",
            "workflow:process_and_upload_asset",
            "--input",
            f"asset_uploaded={fixture_file}",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 1
    result_envelope = json.loads(proc.stdout)["result"]
    assert result_envelope["status"] == "FAILED"
    assert result_envelope["error"]["category"] == "permanent"
    assert result_envelope["error"]["code"] == "CONFIGURATION_ERROR"
