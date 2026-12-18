"""Local web server and R2 uploader backend for the Foodazy Asset Uploader UI."""

from __future__ import annotations

import argparse
import base64
import json
import os
import tempfile
import webbrowser
from collections.abc import Mapping
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

from shared.config import (
    DEFAULT_MAX_DIMENSION,
    DEFAULT_MAX_PIXELS,
    DEFAULT_MAX_SOURCE_BYTES,
    R2Config,
    load_cdn_base_url,
    load_r2_config,
)
from shared.errors import ConfigurationError, PipelineError, StorageError, ValidationError
from shared.image_processor import validate_source_image
from shared.validators import (
    ASSETS_PREFIX,
    FORMAT_CONTENT_TYPES,
    PREVIEW_PREFIX,
    parse_preview_source_key,
    parse_processing_metadata,
)

UI_DIR = Path(__file__).resolve().parent / "uploader"

_STATIC_ROUTES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

_INPUT_CONTENT_TYPES: dict[str, str] = {
    **FORMAT_CONTENT_TYPES,
    "jpg": "image/jpeg",
}


def build_s3_client(config: R2Config) -> Any:
    """Create a boto3 S3-compatible client targeting Cloudflare R2."""
    return boto3.client(
        "s3",
        endpoint_url=config.endpoint_url,
        aws_access_key_id=config.access_key_id,
        aws_secret_access_key=config.secret_access_key,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            connect_timeout=config.connect_timeout_secs,
            read_timeout=config.read_timeout_secs,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _resolve_cdn_base_url() -> str:
    raw = os.environ.get("CDN_BASE_URL", "").strip()
    if not raw:
        return "https://cdn.foodazy.com"
    try:
        return load_cdn_base_url()
    except ConfigurationError:
        return "https://cdn.foodazy.com"


def _list_prefix_keys(s3_client: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    response = s3_client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=100)
    items: list[dict[str, Any]] = []
    for obj in response.get("Contents") or []:
        key = str(obj.get("Key", ""))
        if not key or key == prefix or key.endswith("/"):
            continue
        last_mod = obj.get("LastModified")
        items.append(
            {
                "key": key,
                "size": int(obj.get("Size", 0) or 0),
                "last_modified": last_mod.isoformat() if hasattr(last_mod, "isoformat") else None,
            }
        )
    return items


def get_r2_status(
    *,
    r2_config: R2Config | None = None,
    s3_client: Any | None = None,
) -> dict[str, Any]:
    """Check local R2 configuration and list existing previews/ and assets/ objects."""
    cdn_base_url = _resolve_cdn_base_url()
    try:
        config = r2_config or load_r2_config()
    except ConfigurationError as exc:
        return {
            "configured": False,
            "connected": False,
            "bucket": os.environ.get("R2_BUCKET_NAME", "foodazy").strip() or "foodazy",
            "cdn_base_url": cdn_base_url,
            "error": exc.message,
            "previews": [],
            "assets": [],
        }

    client = s3_client or build_s3_client(config)
    try:
        previews = _list_prefix_keys(client, config.bucket_name, PREVIEW_PREFIX)
        assets = _list_prefix_keys(client, config.bucket_name, ASSETS_PREFIX)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        msg = str(err.get("Message") or exc)
        return {
            "configured": True,
            "connected": False,
            "bucket": config.bucket_name,
            "cdn_base_url": cdn_base_url,
            "error": f"R2 connection check failed: {msg}",
            "previews": [],
            "assets": [],
        }
    except BotoCoreError as exc:
        return {
            "configured": True,
            "connected": False,
            "bucket": config.bucket_name,
            "cdn_base_url": cdn_base_url,
            "error": f"R2 transport error: {exc}",
            "previews": [],
            "assets": [],
        }

    return {
        "configured": True,
        "connected": True,
        "bucket": config.bucket_name,
        "cdn_base_url": cdn_base_url,
        "error": None,
        "previews": previews,
        "assets": assets,
    }


def _resolve_webhook_url(explicit: str | None = None) -> str:
    raw = (explicit if explicit is not None else os.environ.get("DAGFLOWS_WEBHOOK_URL", "")).strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return raw


def trigger_dagflows_webhook(
    webhook_url: str | None = None,
    *,
    session: Any | None = None,
    timeout_secs: float = 10.0,
) -> dict[str, Any]:
    """Send an empty JSON POST ``{}`` to the configured Dagflows webhook URL."""
    url = _resolve_webhook_url(webhook_url)
    if not url:
        return {
            "triggered": False,
            "status": "skipped",
            "reason": "DAGFLOWS_WEBHOOK_URL is not configured",
        }

    client = session or requests
    try:
        response = client.post(
            url,
            headers={"Content-Type": "application/json"},
            data=b"{}",
            timeout=timeout_secs,
        )
    except requests.RequestException as exc:
        return {
            "triggered": False,
            "status": "failed",
            "error": f"Webhook request failed: {exc}",
        }

    event_id: str | None = None
    deliveries: int | None = None
    try:
        body = response.json()
        if isinstance(body, Mapping):
            data = body.get("data")
            if isinstance(data, Mapping):
                raw_event_id = data.get("event_id")
                if isinstance(raw_event_id, str):
                    event_id = raw_event_id
                raw_deliveries = data.get("deliveries")
                if isinstance(raw_deliveries, int):
                    deliveries = raw_deliveries
    except ValueError:
        pass

    status_code = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status_code < 300:
        return {
            "triggered": True,
            "status": "triggered",
            "status_code": status_code,
            "event_id": event_id,
            "deliveries": deliveries,
        }

    detail = str(getattr(response, "text", "") or "").strip()[:200]
    return {
        "triggered": False,
        "status": "failed",
        "status_code": status_code,
        "error": detail or f"Webhook returned HTTP {status_code}",
    }


def upload_preview_asset(
    *,
    filename: str,
    image_bytes: bytes,
    raw_metadata: Mapping[str, Any],
    r2_config: R2Config | None = None,
    s3_client: Any | None = None,
    webhook_url: str | None = None,
    webhook_session: Any | None = None,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    max_pixels: int = DEFAULT_MAX_PIXELS,
) -> dict[str, Any]:
    """Validate an uploaded preview image + metadata and store it in R2 ``previews/``."""
    if not isinstance(filename, str) or not filename.strip():
        raise ValidationError("Filename is required", code="INVALID_FILENAME")

    key = f"{PREVIEW_PREFIX}{filename.strip()}"
    original_filename, asset_name, ext_lower = parse_preview_source_key(key)
    options = parse_processing_metadata(raw_metadata, max_dimension=max_dimension)

    if not image_bytes:
        raise ValidationError("Uploaded image file is empty (0 bytes)", code="EMPTY_IMAGE")
    if len(image_bytes) > max_source_bytes:
        raise ValidationError(
            f"Image size {len(image_bytes)} bytes exceeds limit {max_source_bytes} bytes",
            code="SOURCE_TOO_LARGE",
        )

    with tempfile.TemporaryDirectory(prefix="foodazy-upload-") as tmp_dir:
        tmp_path = Path(tmp_dir) / original_filename
        tmp_path.write_bytes(image_bytes)
        inspected = validate_source_image(tmp_path, options, max_pixels=max_pixels)

    r2_metadata: dict[str, str] = {
        "width": str(options.width),
        "height": str(options.height),
        "formats": ",".join(options.formats),
        "compress": "true" if options.compress else "false",
        "remove-metadata": "true" if options.remove_metadata else "false",
        "preserve-transparency": "true" if options.preserve_transparency else "false",
        "on-duplicate": options.on_duplicate,
    }
    content_type = _INPUT_CONTENT_TYPES[ext_lower]

    config = r2_config or load_r2_config()
    client = s3_client or build_s3_client(config)
    try:
        response = client.put_object(
            Bucket=config.bucket_name,
            Key=key,
            Body=image_bytes,
            ContentType=content_type,
            Metadata=r2_metadata,
        )
    except ClientError as exc:
        err = exc.response.get("Error", {})
        code = str(err.get("Code") or "R2Error")
        msg = str(err.get("Message") or exc)
        raise StorageError(
            f"R2 upload failed ({code}): {msg}",
            retryable=False,
            code="R2_PUT_OBJECT_FAILED",
        ) from exc
    except BotoCoreError as exc:
        raise StorageError(
            f"R2 upload transport error: {exc}",
            retryable=True,
            code="R2_PUT_OBJECT_FAILED",
        ) from exc

    etag = str(response.get("ETag", "")).strip('"')
    cdn_base_url = _resolve_cdn_base_url()
    webhook_result = trigger_dagflows_webhook(webhook_url, session=webhook_session)

    return {
        "ok": True,
        "bucket": config.bucket_name,
        "key": key,
        "asset_name": asset_name,
        "etag": etag,
        "size": len(image_bytes),
        "content_type": content_type,
        "source_width": inspected.source_width,
        "source_height": inspected.source_height,
        "source_format": inspected.source_format,
        "has_transparent_pixels": inspected.has_transparent_pixels,
        "metadata": r2_metadata,
        "webhook": webhook_result,
        "expected_outputs": [
            {
                "format": fmt,
                "key": f"{ASSETS_PREFIX}{asset_name}.{fmt}",
                "url": f"{cdn_base_url}/{ASSETS_PREFIX}{asset_name}.{fmt}",
            }
            for fmt in options.formats
        ],
    }


def _decode_upload_config(header_value: str | None) -> tuple[str, Mapping[str, Any]]:
    if not header_value or not header_value.strip():
        raise ValidationError("Missing X-Asset-Config header", code="MISSING_CONFIG")
    try:
        raw_bytes = base64.b64decode(header_value.strip(), validate=True)
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(
            f"Malformed X-Asset-Config header: {exc}",
            code="INVALID_CONFIG_HEADER",
        ) from exc

    if not isinstance(parsed, Mapping):
        raise ValidationError("X-Asset-Config must decode to a JSON object", code="INVALID_CONFIG")

    filename = parsed.get("filename")
    metadata = parsed.get("metadata")
    if not isinstance(filename, str):
        raise ValidationError("Config field 'filename' must be a string", code="INVALID_FILENAME")
    if not isinstance(metadata, Mapping):
        raise ValidationError("Config field 'metadata' must be an object", code="MISSING_METADATA")
    return filename, metadata


class AssetUploaderHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the static uploader UI and JSON R2 upload API."""

    def __init__(
        self,
        *args: Any,
        ui_dir: Path = UI_DIR,
        r2_config: R2Config | None = None,
        s3_client: Any | None = None,
        webhook_url: str | None = None,
        webhook_session: Any | None = None,
        **kwargs: Any,
    ) -> None:
        self._ui_dir = ui_dir
        self._r2_config = r2_config
        self._s3_client = s3_client
        self._webhook_url = webhook_url
        self._webhook_session = webhook_session
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress noisy default stderr logging during tests; emit compact lines."""
        return

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/status":
            status_payload = get_r2_status(
                r2_config=self._r2_config,
                s3_client=self._s3_client,
            )
            self._send_json(HTTPStatus.OK, status_payload)
            return

        route = _STATIC_ROUTES.get(path)
        if route is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
            return

        file_name, content_type = route
        file_path = (self._ui_dir / file_name).resolve()
        if not file_path.is_file() or self._ui_dir.resolve() not in file_path.parents:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "UI asset missing"})
            return

        content = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/upload":
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
            return

        raw_length = self.headers.get("Content-Length", "").strip()
        try:
            content_length = int(raw_length)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "code": "INVALID_CONTENT_LENGTH", "error": "Missing Content-Length"},
            )
            return

        if content_length <= 0:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "code": "EMPTY_IMAGE", "error": "Request body is empty"},
            )
            return

        if content_length > DEFAULT_MAX_SOURCE_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {
                    "ok": False,
                    "code": "SOURCE_TOO_LARGE",
                    "error": f"Image exceeds maximum size of {DEFAULT_MAX_SOURCE_BYTES} bytes",
                },
            )
            return

        try:
            filename, metadata = _decode_upload_config(self.headers.get("X-Asset-Config"))
            image_bytes = self.rfile.read(content_length)
            result = upload_preview_asset(
                filename=filename,
                image_bytes=image_bytes,
                raw_metadata=metadata,
                r2_config=self._r2_config,
                s3_client=self._s3_client,
                webhook_url=self._webhook_url,
                webhook_session=self._webhook_session,
            )
            self._send_json(HTTPStatus.OK, result)
        except ConfigurationError as exc:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "code": exc.code, "error": exc.message},
            )
        except StorageError as exc:
            self._send_json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "code": exc.code, "error": exc.message},
            )
        except PipelineError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "code": exc.code,
                    "error": exc.message,
                    "details": exc.details,
                },
            )


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    ui_dir: Path = UI_DIR,
    r2_config: R2Config | None = None,
    s3_client: Any | None = None,
) -> ReusableThreadingHTTPServer:
    """Create the local Asset Uploader HTTP server."""
    handler = partial(
        AssetUploaderHandler,
        ui_dir=ui_dir,
        r2_config=r2_config,
        s3_client=s3_client,
    )
    return ReusableThreadingHTTPServer((host, port), handler)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for launching the local Foodazy Asset Uploader UI."""
    load_dotenv(override=False)

    parser = argparse.ArgumentParser(
        description="Launch the local Foodazy Asset Uploader UI (crops & uploads to R2 previews/)."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the uploader UI automatically in the default browser",
    )
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)
    bound_host, bound_port = server.server_address[:2]
    host_text = bound_host.decode("utf-8") if isinstance(bound_host, bytes) else bound_host
    url = f"http://{host_text}:{bound_port}"
    print(f"Foodazy Asset Uploader running at {url}")
    print("Press Ctrl+C to stop.")

    if args.open:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down uploader.")
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
