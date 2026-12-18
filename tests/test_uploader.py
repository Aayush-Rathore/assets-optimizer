"""Tests for the local R2 Asset Uploader UI server, validation, and S3 metadata writes."""

from __future__ import annotations

import base64
import io
import json
from typing import Any

import pytest

from shared.config import R2Config
from shared.errors import CorruptedImageError, ValidationError
from tests.conftest import FakeHTTPResponse, FakeS3Client, make_png_bytes
from upload_ui import (
    AssetUploaderHandler,
    get_r2_status,
    trigger_dagflows_webhook,
    upload_preview_asset,
)


class FakeUploaderS3Client(FakeS3Client):
    """Fake S3 client extending FakeS3Client with preview Metadata support."""

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str = "application/octet-stream",
        CacheControl: str | None = None,
        Metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        result = super().put_object(
            Bucket=Bucket,
            Key=Key,
            Body=Body,
            ContentType=ContentType,
            CacheControl=CacheControl,
        )
        if Metadata:
            self.objects[Key].metadata = dict(Metadata)
        return result


def _valid_meta(**overrides: str) -> dict[str, str]:
    base = {
        "width": "64",
        "height": "64",
        "formats": "webp,avif",
        "compress": "true",
        "remove-metadata": "true",
        "preserve-transparency": "true",
        "on-duplicate": "replace",
    }
    base.update(overrides)
    return base


def test_upload_preview_asset_stores_exact_r2_metadata(r2_config: R2Config) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")
    img_bytes = make_png_bytes(512, 512)

    result = upload_preview_asset(
        filename="pizza-hero.png",
        image_bytes=img_bytes,
        raw_metadata=_valid_meta(),
        r2_config=r2_config,
        s3_client=fake_s3,
    )

    assert result["ok"] is True
    assert result["key"] == "previews/pizza-hero.png"
    assert result["asset_name"] == "pizza-hero"
    assert result["source_width"] == 512
    assert result["source_height"] == 512
    assert "previews/pizza-hero.png" in fake_s3.objects
    stored = fake_s3.objects["previews/pizza-hero.png"]
    assert stored.content_type == "image/png"
    assert stored.metadata == {
        "width": "64",
        "height": "64",
        "formats": "webp,avif",
        "compress": "true",
        "remove-metadata": "true",
        "preserve-transparency": "true",
        "on-duplicate": "replace",
    }


def test_upload_preview_asset_rejects_aspect_ratio_mismatch(r2_config: R2Config) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")
    img_bytes = make_png_bytes(800, 400)

    with pytest.raises(ValidationError, match="Aspect ratio mismatch") as exc_info:
        upload_preview_asset(
            filename="banner.png",
            image_bytes=img_bytes,
            raw_metadata=_valid_meta(width="64", height="64"),
            r2_config=r2_config,
            s3_client=fake_s3,
        )

    assert exc_info.value.code == "ASPECT_RATIO_MISMATCH"
    assert fake_s3.objects == {}


def test_upload_preview_asset_rejects_invalid_filename(r2_config: R2Config) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")
    img_bytes = make_png_bytes(128, 128)

    with pytest.raises(ValidationError) as exc_info:
        upload_preview_asset(
            filename="Gemini_Generated_Image (1).png",
            image_bytes=img_bytes,
            raw_metadata=_valid_meta(),
            r2_config=r2_config,
            s3_client=fake_s3,
        )

    assert exc_info.value.code == "INVALID_ASSET_NAME"
    assert fake_s3.objects == {}


def test_upload_preview_asset_rejects_jpeg_transparency_conflict(r2_config: R2Config) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")
    img_bytes = make_png_bytes(128, 128, mode="RGBA", color=(10, 20, 30, 0))

    with pytest.raises(ValidationError) as exc_info:
        upload_preview_asset(
            filename="logo.png",
            image_bytes=img_bytes,
            raw_metadata=_valid_meta(formats="webp,jpeg", preserve_transparency="true"),
            r2_config=r2_config,
            s3_client=fake_s3,
        )

    assert exc_info.value.code == "JPEG_TRANSPARENCY_CONFLICT"
    assert fake_s3.objects == {}


def test_upload_preview_asset_rejects_corrupted_or_oversized_image(r2_config: R2Config) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")

    with pytest.raises(CorruptedImageError):
        upload_preview_asset(
            filename="bad.png",
            image_bytes=b"not-a-png",
            raw_metadata=_valid_meta(),
            r2_config=r2_config,
            s3_client=fake_s3,
        )

    with pytest.raises(ValidationError, match="exceeds limit"):
        upload_preview_asset(
            filename="big.png",
            image_bytes=make_png_bytes(128, 128),
            raw_metadata=_valid_meta(),
            r2_config=r2_config,
            s3_client=fake_s3,
            max_source_bytes=64,
        )


def test_get_r2_status_handles_missing_env_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"):
        monkeypatch.delenv(var, raising=False)

    status = get_r2_status()
    assert status["configured"] is False
    assert status["connected"] is False
    assert "R2_ACCOUNT_ID" in str(status["error"])


class _FakeSocket:
    """In-memory socket-compatible transport for exercising AssetUploaderHandler."""

    def __init__(self, raw_request: bytes) -> None:
        self._rfile = io.BytesIO(raw_request)
        self.wfile = io.BytesIO()

    def makefile(self, mode: str, *_args: Any, **_kwargs: Any) -> io.BytesIO:
        return self._rfile if "r" in mode else self.wfile

    def sendall(self, data: bytes) -> None:
        self.wfile.write(data)

    def close(self) -> None:
        return


def _dispatch_http(
    *,
    method: str,
    path: str,
    r2_config: R2Config,
    s3_client: FakeUploaderS3Client,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"Host": "127.0.0.1:8787"}
    if headers:
        hdrs.update(headers)
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
    sock = _FakeSocket((head + "\r\n").encode("latin-1") + body)
    AssetUploaderHandler(
        sock,
        ("127.0.0.1", 12345),
        None,
        r2_config=r2_config,
        s3_client=s3_client,
    )
    raw_resp = sock.wfile.getvalue()
    raw_head, _, resp_body = raw_resp.partition(b"\r\n\r\n")
    lines = raw_head.decode("latin-1").split("\r\n")
    status_code = int(lines[0].split(" ", 2)[1])
    resp_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


def test_http_handler_serves_ui_status_and_uploads(r2_config: R2Config) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")
    fake_s3.seed("assets/existing.webp", b"webp-bytes")
    fake_s3.seed("previews/", b"")

    status, _, body = _dispatch_http(method="GET", path="/", r2_config=r2_config, s3_client=fake_s3)
    assert status == 200
    assert '<dialog id="crop-dialog"' in body.decode("utf-8")

    status, _, body = _dispatch_http(
        method="GET", path="/styles.css", r2_config=r2_config, s3_client=fake_s3
    )
    assert status == 200
    assert "overscroll-behavior: contain" in body.decode("utf-8")

    status, _, body = _dispatch_http(
        method="GET", path="/app.js", r2_config=r2_config, s3_client=fake_s3
    )
    assert status == 200
    assert "isAspectRatioMatch" in body.decode("utf-8")

    status, _, body = _dispatch_http(
        method="GET", path="/api/status", r2_config=r2_config, s3_client=fake_s3
    )
    assert status == 200
    status_json = json.loads(body.decode("utf-8"))
    assert status_json["connected"] is True
    assert [o["key"] for o in status_json["assets"]] == ["assets/existing.webp"]
    assert status_json["previews"] == []

    # Reject mismatched aspect ratio via HTTP 400
    bad_cfg = base64.b64encode(
        json.dumps({"filename": "wide.png", "metadata": _valid_meta()}).encode("utf-8")
    ).decode("ascii")
    status, _, body = _dispatch_http(
        method="POST",
        path="/api/upload",
        r2_config=r2_config,
        s3_client=fake_s3,
        headers={"X-Asset-Config": bad_cfg, "Content-Type": "image/png"},
        body=make_png_bytes(400, 200),
    )
    assert status == 400
    assert json.loads(body.decode("utf-8"))["code"] == "ASPECT_RATIO_MISMATCH"

    # Upload valid matching-aspect-ratio asset
    ok_cfg = base64.b64encode(
        json.dumps({"filename": "pizza.png", "metadata": _valid_meta()}).encode("utf-8")
    ).decode("ascii")
    status, _, body = _dispatch_http(
        method="POST",
        path="/api/upload",
        r2_config=r2_config,
        s3_client=fake_s3,
        headers={"X-Asset-Config": ok_cfg, "Content-Type": "image/png"},
        body=make_png_bytes(256, 256),
    )
    assert status == 200
    ok_json = json.loads(body.decode("utf-8"))
    assert ok_json["ok"] is True
    assert ok_json["key"] == "previews/pizza.png"
    assert fake_s3.objects["previews/pizza.png"].metadata["formats"] == "webp,avif"

    # Unknown route returns 404
    status, _, _ = _dispatch_http(
        method="GET", path="/nonexistent", r2_config=r2_config, s3_client=fake_s3
    )
    assert status == 404


class _FakeWebhookSession:
    def __init__(self, response: FakeHTTPResponse) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        data: bytes,
        timeout: float,
    ) -> FakeHTTPResponse:
        self.calls.append({"url": url, "headers": headers, "data": data, "timeout": timeout})
        return self.response


def test_trigger_dagflows_webhook_posts_empty_json_object(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DAGFLOWS_WEBHOOK_URL", raising=False)
    skipped = trigger_dagflows_webhook()
    assert skipped["triggered"] is False
    assert skipped["status"] == "skipped"

    session = _FakeWebhookSession(
        FakeHTTPResponse(
            202,
            {"data": {"event_id": "evt-123", "deliveries": 1, "duplicate": False}},
        )
    )
    triggered = trigger_dagflows_webhook(
        "https://hooks.dagflows.com/hooks/test",
        session=session,
    )
    assert triggered == {
        "triggered": True,
        "status": "triggered",
        "status_code": 202,
        "event_id": "evt-123",
        "deliveries": 1,
    }
    assert session.calls == [
        {
            "url": "https://hooks.dagflows.com/hooks/test",
            "headers": {"Content-Type": "application/json"},
            "data": b"{}",
            "timeout": 10.0,
        }
    ]


def test_upload_preview_asset_fires_webhook_and_preserves_upload_on_webhook_error(
    r2_config: R2Config,
) -> None:
    fake_s3 = FakeUploaderS3Client(bucket_name="foodazy")
    ok_session = _FakeWebhookSession(
        FakeHTTPResponse(200, {"data": {"event_id": "evt-ok", "deliveries": 1}})
    )
    result = upload_preview_asset(
        filename="samosa.png",
        image_bytes=make_png_bytes(128, 128),
        raw_metadata=_valid_meta(),
        r2_config=r2_config,
        s3_client=fake_s3,
        webhook_url="https://hooks.dagflows.com/hooks/test",
        webhook_session=ok_session,
    )
    assert result["ok"] is True
    assert result["webhook"]["triggered"] is True
    assert result["webhook"]["event_id"] == "evt-ok"
    assert len(ok_session.calls) == 1

    fail_session = _FakeWebhookSession(FakeHTTPResponse(500, "boom"))
    result_fail = upload_preview_asset(
        filename="jalebi.png",
        image_bytes=make_png_bytes(128, 128),
        raw_metadata=_valid_meta(),
        r2_config=r2_config,
        s3_client=fake_s3,
        webhook_url="https://hooks.dagflows.com/hooks/test",
        webhook_session=fail_session,
    )
    assert result_fail["ok"] is True
    assert "previews/jalebi.png" in fake_s3.objects
    assert result_fail["webhook"]["triggered"] is False
    assert result_fail["webhook"]["status"] == "failed"
