"""Cloudflare R2 S3-compatible storage client wrapper."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import R2Config
from .errors import SourceNotFoundError, StorageError, ValidationError
from .validators import ASSETS_PREFIX, PREVIEW_PREFIX

_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_DEFAULT_CACHE_CONTROL = "public, max-age=3600, must-revalidate"


@dataclass(frozen=True, slots=True)
class R2ObjectMetadata:
    """Head metadata retrieved from R2 for a source preview object."""

    key: str
    etag: str
    size: int
    content_type: str | None
    custom_metadata: dict[str, str]


def _classify_client_error(exc: ClientError, operation: str, key: str) -> StorageError:
    error = exc.response.get("Error", {})
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = str(error.get("Code", ""))
    message = str(error.get("Message", exc))

    non_retryable = status in {400, 401, 403} or code in {
        "AccessDenied",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "InvalidBucketName",
        "NoSuchBucket",
    }
    return StorageError(
        f"R2 {operation} failed for {key!r} ({code or status or 'error'}): {message}",
        retryable=not non_retryable,
        code=f"R2_{operation.upper()}_FAILED",
    )


def _is_not_found(exc: ClientError) -> bool:
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return status == 404 or code in {"404", "NoSuchKey", "NotFound"}


class R2Client:
    """Typed S3-compatible Cloudflare R2 client for Node 1 and Node 2."""

    def __init__(self, config: R2Config, *, s3_client: Any | None = None) -> None:
        self._config = config
        self._bucket = config.bucket_name
        self._client = s3_client or boto3.client(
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

    @property
    def bucket_name(self) -> str:
        return self._bucket

    def list_preview_objects(self, *, prefix: str = PREVIEW_PREFIX) -> list[str]:
        """List all object keys under ``previews/``, excluding folder placeholders."""
        keys: list[str] = []
        continuation_token: str | None = None

        while True:
            params: dict[str, Any] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "MaxKeys": 1000,
            }
            if continuation_token is not None:
                params["ContinuationToken"] = continuation_token

            try:
                response = self._client.list_objects_v2(**params)
            except ClientError as exc:
                raise _classify_client_error(exc, "list_objects_v2", prefix) from exc
            except BotoCoreError as exc:
                raise StorageError(
                    f"R2 list_objects_v2 transport failure for {prefix!r}: {exc}",
                    retryable=True,
                    code="R2_LIST_OBJECTS_FAILED",
                ) from exc

            for obj in response.get("Contents") or []:
                key = str(obj.get("Key", ""))
                if not key or key == prefix or key.endswith("/"):
                    continue
                keys.append(key)

            if not response.get("IsTruncated"):
                break
            next_token = response.get("NextContinuationToken")
            if not next_token:
                break
            continuation_token = str(next_token)

        keys.sort()
        return keys

    def head_object(self, key: str) -> R2ObjectMetadata:
        """Retrieve object metadata from R2 via ``head_object``."""
        try:
            response = self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                raise SourceNotFoundError(
                    f"Source object not found in R2: {key!r}",
                    code="SOURCE_NOT_FOUND",
                ) from exc
            raise _classify_client_error(exc, "head_object", key) from exc
        except BotoCoreError as exc:
            raise StorageError(
                f"R2 head_object transport failure for {key!r}: {exc}",
                retryable=True,
                code="R2_HEAD_OBJECT_FAILED",
            ) from exc

        raw_meta = response.get("Metadata") or {}
        custom_metadata = {str(k).strip().lower(): str(v).strip() for k, v in raw_meta.items()}
        etag = str(response.get("ETag", "")).strip('"')
        size = int(response.get("ContentLength", 0) or 0)
        content_type = response.get("ContentType")

        return R2ObjectMetadata(
            key=key,
            etag=etag,
            size=size,
            content_type=str(content_type) if content_type else None,
            custom_metadata=custom_metadata,
        )

    def download_object(self, key: str, destination: Path, *, max_bytes: int) -> R2ObjectMetadata:
        """Stream an R2 object into ``destination`` while enforcing ``max_bytes``."""
        if not key.startswith(PREVIEW_PREFIX):
            raise ValidationError(
                f"Refusing to download key outside '{PREVIEW_PREFIX}': {key!r}",
                code="INVALID_SOURCE_PREFIX",
            )

        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                raise SourceNotFoundError(
                    f"Source object not found in R2 during download: {key!r}",
                    code="SOURCE_NOT_FOUND",
                ) from exc
            raise _classify_client_error(exc, "get_object", key) from exc
        except BotoCoreError as exc:
            raise StorageError(
                f"R2 get_object transport failure for {key!r}: {exc}",
                retryable=True,
                code="R2_GET_OBJECT_FAILED",
            ) from exc

        content_length = int(response.get("ContentLength", 0) or 0)
        if content_length > max_bytes:
            raise ValidationError(
                f"Source object size {content_length} bytes exceeds limit {max_bytes} bytes",
                code="SOURCE_TOO_LARGE",
            )

        body = response["Body"]
        total_read = 0
        try:
            with destination.open("wb") as handle:
                while True:
                    chunk = body.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise ValidationError(
                            f"Source object exceeded maximum allowed size of {max_bytes} bytes",
                            code="SOURCE_TOO_LARGE",
                        )
                    handle.write(chunk)
        except ValidationError:
            raise
        except BotoCoreError as exc:
            raise StorageError(
                f"R2 stream read failed for {key!r}: {exc}",
                retryable=True,
                code="R2_DOWNLOAD_FAILED",
            ) from exc
        except OSError as exc:
            raise StorageError(
                f"Failed writing temporary source image for {key!r}: {exc}",
                retryable=False,
                code="TEMP_WRITE_FAILED",
            ) from exc
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

        if total_read <= 0:
            raise ValidationError(f"Source object {key!r} is empty (0 bytes)", code="EMPTY_IMAGE")

        raw_meta = response.get("Metadata") or {}
        custom_metadata = {str(k).strip().lower(): str(v).strip() for k, v in raw_meta.items()}
        etag = str(response.get("ETag", "")).strip('"')
        content_type = response.get("ContentType")

        return R2ObjectMetadata(
            key=key,
            etag=etag,
            size=total_read,
            content_type=str(content_type) if content_type else None,
            custom_metadata=custom_metadata,
        )

    def put_object(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str,
        cache_control: str = _DEFAULT_CACHE_CONTROL,
    ) -> str:
        """Upload processed variant bytes to ``assets/`` in R2."""
        if not key.startswith(ASSETS_PREFIX) or "/" in key[len(ASSETS_PREFIX) :]:
            raise ValidationError(
                f"Output key must be a direct child of '{ASSETS_PREFIX}': {key!r}",
                code="INVALID_OUTPUT_KEY",
            )

        try:
            response = self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                CacheControl=cache_control,
            )
        except ClientError as exc:
            raise _classify_client_error(exc, "put_object", key) from exc
        except BotoCoreError as exc:
            raise StorageError(
                f"R2 put_object transport failure for {key!r}: {exc}",
                retryable=True,
                code="R2_PUT_OBJECT_FAILED",
            ) from exc

        return str(response.get("ETag", "")).strip('"')

    def delete_object(self, key: str) -> None:
        """Delete the original preview object from ``previews/``."""
        if not key.startswith(PREVIEW_PREFIX) or "/" in key[len(PREVIEW_PREFIX) :]:
            raise ValidationError(
                f"Refusing to delete key outside direct children of '{PREVIEW_PREFIX}': {key!r}",
                code="INVALID_DELETE_KEY",
            )

        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            raise _classify_client_error(exc, "delete_object", key) from exc
        except BotoCoreError as exc:
            raise StorageError(
                f"R2 delete_object transport failure for {key!r}: {exc}",
                retryable=True,
                code="R2_DELETE_OBJECT_FAILED",
            ) from exc
