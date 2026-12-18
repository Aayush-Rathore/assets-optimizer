"""Environment configuration loaders for Node 1 and Node 2."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse

from .errors import ConfigurationError

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_SAFE_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

DEFAULT_MAX_SOURCE_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_DIMENSION = 10_000
DEFAULT_MAX_PIXELS = 50_000_000
DEFAULT_R2_CONNECT_TIMEOUT_SECS = 10.0
DEFAULT_R2_READ_TIMEOUT_SECS = 30.0
DEFAULT_D1_TIMEOUT_SECS = 15.0


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"Missing required environment variable: {name}")
    return value


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {name} must be an integer") from exc
    if parsed <= 0:
        raise ConfigurationError(f"Environment variable {name} must be positive")
    return parsed


def _positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {name} must be a number") from exc
    if parsed <= 0:
        raise ConfigurationError(f"Environment variable {name} must be positive")
    return parsed


def _validate_identifier(name: str, value: str) -> str:
    if not _SAFE_ID_RE.fullmatch(value):
        raise ConfigurationError(f"Environment variable {name} contains invalid characters")
    return value


@dataclass(frozen=True, slots=True)
class R2Config:
    """Configuration for Cloudflare R2 S3-compatible client."""

    account_id: str
    access_key_id: str
    secret_access_key: str
    bucket_name: str
    connect_timeout_secs: float = DEFAULT_R2_CONNECT_TIMEOUT_SECS
    read_timeout_secs: float = DEFAULT_R2_READ_TIMEOUT_SECS

    @property
    def endpoint_url(self) -> str:
        return f"https://{self.account_id}.r2.cloudflarestorage.com"


@dataclass(frozen=True, slots=True)
class D1Config:
    """Configuration for Cloudflare D1 REST API client."""

    account_id: str
    database_id: str
    api_token: str
    timeout_secs: float = DEFAULT_D1_TIMEOUT_SECS

    @property
    def query_url(self) -> str:
        return (
            f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}"
            f"/d1/database/{self.database_id}/query"
        )


@dataclass(frozen=True, slots=True)
class PipelineSettings:
    """Processing bounds and CDN settings for Node 1."""

    cdn_base_url: str
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES
    max_dimension: int = DEFAULT_MAX_DIMENSION
    max_pixels: int = DEFAULT_MAX_PIXELS


def load_r2_config() -> R2Config:
    """Load and validate R2 credentials and bucket settings from environment."""
    account_id = _validate_identifier("R2_ACCOUNT_ID", _require_env("R2_ACCOUNT_ID"))
    access_key_id = _require_env("R2_ACCESS_KEY_ID")
    secret_access_key = _require_env("R2_SECRET_ACCESS_KEY")
    bucket_name = _require_env("R2_BUCKET_NAME")

    if not _SAFE_BUCKET_RE.fullmatch(bucket_name) or ".." in bucket_name:
        raise ConfigurationError("R2_BUCKET_NAME is not a valid R2 bucket name")

    return R2Config(
        account_id=account_id,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        bucket_name=bucket_name,
        connect_timeout_secs=_positive_float_env(
            "R2_CONNECT_TIMEOUT_SECS", DEFAULT_R2_CONNECT_TIMEOUT_SECS
        ),
        read_timeout_secs=_positive_float_env("R2_READ_TIMEOUT_SECS", DEFAULT_R2_READ_TIMEOUT_SECS),
    )


def load_d1_config() -> D1Config:
    """Load and validate Cloudflare D1 REST API configuration (Node 2 only)."""
    account_id = _validate_identifier(
        "CLOUDFLARE_ACCOUNT_ID", _require_env("CLOUDFLARE_ACCOUNT_ID")
    )
    database_id = _validate_identifier("D1_DATABASE_ID", _require_env("D1_DATABASE_ID"))
    api_token = _require_env("CLOUDFLARE_API_TOKEN")

    return D1Config(
        account_id=account_id,
        database_id=database_id,
        api_token=api_token,
        timeout_secs=_positive_float_env("D1_TIMEOUT_SECS", DEFAULT_D1_TIMEOUT_SECS),
    )


def load_cdn_base_url() -> str:
    """Load and validate public CDN base URL from CDN_BASE_URL."""
    raw = _require_env("CDN_BASE_URL").rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigurationError("CDN_BASE_URL must be an http:// or https:// URL with a host")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ConfigurationError("CDN_BASE_URL must not contain credentials, query, or fragment")
    return raw


def load_pipeline_settings() -> PipelineSettings:
    """Load Node 1 pipeline settings and safety bounds."""
    return PipelineSettings(
        cdn_base_url=load_cdn_base_url(),
        max_source_bytes=_positive_int_env("MAX_SOURCE_BYTES", DEFAULT_MAX_SOURCE_BYTES),
        max_dimension=_positive_int_env("MAX_IMAGE_DIMENSION", DEFAULT_MAX_DIMENSION),
        max_pixels=_positive_int_env("MAX_IMAGE_PIXELS", DEFAULT_MAX_PIXELS),
    )
