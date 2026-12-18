"""Shared pytest fixtures: fake R2 S3 backend, real SQLite-backed D1 REST mock, and images."""

from __future__ import annotations

import io
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

import pytest
from botocore.exceptions import ClientError
from PIL import Image

from shared.config import D1Config, PipelineSettings, R2Config

D1_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS configurations (
    id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
    config_key TEXT NOT NULL,
    config_type TEXT NOT NULL DEFAULT 'json'
        CHECK (config_type IN ('string', 'number', 'boolean', 'json', 'asset')),
    config_value TEXT NOT NULL DEFAULT 'null'
        CHECK (json_valid(config_value)),
    scope TEXT NOT NULL DEFAULT 'global',
    description TEXT,
    is_public INTEGER NOT NULL DEFAULT 0
        CHECK (is_public IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(scope, config_key)
);
"""


class _BodyStream:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        return self._buf.read(amt)

    def close(self) -> None:
        self.closed = True
        self._buf.close()


@dataclass
class StoredR2Object:
    body: bytes
    content_type: str = "application/octet-stream"
    metadata: dict[str, str] = field(default_factory=dict)
    etag: str = "etag-initial"
    cache_control: str | None = None


class FakeS3Client:
    """In-memory S3-compatible mock mimicking Cloudflare R2 behavior and errors."""

    def __init__(self, bucket_name: str = "foodazy") -> None:
        self.bucket_name = bucket_name
        self.objects: dict[str, StoredR2Object] = {}
        self.fail_put_keys: set[str] = set()
        self.fail_delete_keys: set[str] = set()
        self.put_calls: list[str] = []
        self.delete_calls: list[str] = []
        self._counter = 0

    def seed(
        self,
        key: str,
        body: bytes,
        *,
        metadata: dict[str, str] | None = None,
        content_type: str = "image/png",
        etag: str = "source-etag",
    ) -> None:
        self.objects[key] = StoredR2Object(
            body=body,
            content_type=content_type,
            metadata=dict(metadata or {}),
            etag=etag,
        )

    def _client_error(self, code: str, message: str, status: int) -> ClientError:
        return ClientError(
            {
                "Error": {"Code": code, "Message": message},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            "S3Operation",
        )

    def _require_bucket(self, Bucket: str) -> None:
        if Bucket != self.bucket_name:
            raise self._client_error("NoSuchBucket", f"No such bucket: {Bucket}", 404)

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str = "",
        MaxKeys: int = 1000,
        ContinuationToken: str | None = None,
    ) -> dict[str, Any]:
        self._require_bucket(Bucket)
        matching = [
            {"Key": key, "Size": len(obj.body)}
            for key, obj in sorted(self.objects.items())
            if key.startswith(Prefix)
        ]
        start = int(ContinuationToken) if ContinuationToken is not None else 0
        page = matching[start : start + MaxKeys]
        next_index = start + MaxKeys
        is_truncated = next_index < len(matching)
        result: dict[str, Any] = {
            "Contents": page,
            "IsTruncated": is_truncated,
        }
        if is_truncated:
            result["NextContinuationToken"] = str(next_index)
        return result

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._require_bucket(Bucket)
        obj = self.objects.get(Key)
        if obj is None:
            raise self._client_error("404", "Not Found", 404)
        return {
            "ETag": f'"{obj.etag}"',
            "ContentLength": len(obj.body),
            "ContentType": obj.content_type,
            "Metadata": dict(obj.metadata),
        }

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._require_bucket(Bucket)
        obj = self.objects.get(Key)
        if obj is None:
            raise self._client_error("NoSuchKey", "The specified key does not exist.", 404)
        return {
            "ETag": f'"{obj.etag}"',
            "ContentLength": len(obj.body),
            "ContentType": obj.content_type,
            "Metadata": dict(obj.metadata),
            "Body": _BodyStream(obj.body),
        }

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str = "application/octet-stream",
        CacheControl: str | None = None,
    ) -> dict[str, Any]:
        self._require_bucket(Bucket)
        self.put_calls.append(Key)
        if Key in self.fail_put_keys:
            raise self._client_error("InternalError", "Simulated R2 upload failure", 500)
        self._counter += 1
        etag = f"etag-put-{self._counter}"
        self.objects[Key] = StoredR2Object(
            body=Body,
            content_type=ContentType,
            metadata={},
            etag=etag,
            cache_control=CacheControl,
        )
        return {"ETag": f'"{etag}"'}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._require_bucket(Bucket)
        self.delete_calls.append(Key)
        if Key in self.fail_delete_keys:
            raise self._client_error("InternalError", "Simulated R2 delete failure", 500)
        self.objects.pop(Key, None)
        return {"DeleteMarker": True}


class FakeHTTPResponse:
    """Minimal requests.Response-compatible test double."""

    def __init__(self, status_code: int, body: Any, reason: str = "OK") -> None:
        self.status_code = status_code
        self._body = body
        self.reason = reason
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> Any:
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


class FakeD1Session:
    """Fake requests.Session backed by an in-memory SQLite DB matching Foodazy D1 schema."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(D1_SCHEMA_SQL)
        self.requests_log: list[dict[str, Any]] = []
        self.forced_response: FakeHTTPResponse | Exception | None = None

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: tuple[float, float] | float,
    ) -> FakeHTTPResponse:
        self.requests_log.append(
            {
                "url": url,
                "headers": dict(headers),
                "json": dict(json),
                "timeout": timeout,
            }
        )
        if isinstance(self.forced_response, Exception):
            raise self.forced_response
        if self.forced_response is not None:
            return self.forced_response

        sql = json["sql"]
        params = json.get("params") or []
        try:
            cursor = self.conn.execute(sql, params)
            self.conn.commit()
        except sqlite3.Error as exc:
            return FakeHTTPResponse(
                400,
                {
                    "success": False,
                    "errors": [{"code": 7500, "message": str(exc)}],
                    "result": [],
                },
                reason="Bad Request",
            )

        return FakeHTTPResponse(
            200,
            {
                "success": True,
                "errors": [],
                "messages": [],
                "result": [
                    {
                        "success": True,
                        "results": [],
                        "meta": {"changes": cursor.rowcount, "rows_written": cursor.rowcount},
                    }
                ],
            },
        )

    def fetch_all_configs(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM configurations ORDER BY config_key").fetchall()
        return [dict(row) for row in rows]


def make_png_bytes(
    width: int,
    height: int,
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (220, 60, 40),
    with_metadata: bool = False,
) -> bytes:
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    if with_metadata:
        from PIL.PngImagePlugin import PngInfo

        info = PngInfo()
        info.add_text("Software", "SecretInternalTool")
        info.add_text("Author", "FoodazyTest")
        img.save(buf, format="PNG", pnginfo=info)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


def make_jpeg_bytes(
    width: int,
    height: int,
    *,
    orientation: int | None = None,
    with_exif_artist: str | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), (40, 140, 220))
    save_kwargs: dict[str, Any] = {"format": "JPEG", "quality": 90}
    if orientation is not None or with_exif_artist is not None:
        exif = Image.Exif()
        if orientation is not None:
            exif[0x0112] = orientation
        if with_exif_artist is not None:
            exif[0x013B] = with_exif_artist
        save_kwargs["exif"] = exif.tobytes()
    buf = io.BytesIO()
    img.save(buf, **save_kwargs)
    return buf.getvalue()


def make_animated_png_bytes(width: int = 64, height: int = 64) -> bytes:
    f1 = Image.new("RGBA", (width, height), (255, 0, 0, 255))
    f2 = Image.new("RGBA", (width, height), (0, 255, 0, 255))
    buf = io.BytesIO()
    f1.save(buf, format="PNG", save_all=True, append_images=[f2], duration=100)
    return buf.getvalue()


@pytest.fixture
def r2_config() -> R2Config:
    return R2Config(
        account_id="test-r2-account",
        access_key_id="test-r2-access-key",
        secret_access_key="test-r2-secret-key",
        bucket_name="foodazy",
    )


@pytest.fixture
def d1_config() -> D1Config:
    return D1Config(
        account_id="test-cf-account",
        database_id="test-d1-db-id",
        api_token="super-secret-cf-api-token",
    )


@pytest.fixture
def pipeline_settings() -> PipelineSettings:
    return PipelineSettings(cdn_base_url="https://cdn.foodazy.com")


@pytest.fixture
def fake_s3() -> FakeS3Client:
    return FakeS3Client(bucket_name="foodazy")


@pytest.fixture
def fake_d1_session() -> FakeD1Session:
    return FakeD1Session()
