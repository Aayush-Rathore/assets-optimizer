"""Domain exceptions backed by Dagflows Fail semantics."""

from __future__ import annotations

from typing import Any

from dagflows.failure import INFRASTRUCTURE, PERMANENT, Fail, FailureCategory


class PipelineError(Fail):
    """Base failure for the Foodazy asset pipeline."""

    def __init__(
        self,
        message: str,
        *,
        category: FailureCategory = PERMANENT,
        code: str = "PIPELINE_ERROR",
        abort: bool | None = None,
        retry_after_ms: int | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(
            message,
            category=category,
            abort=abort,
            retry_after_ms=retry_after_ms,
            code=code,
            details=details,
        )


class ConfigurationError(PipelineError):
    """Missing or malformed runtime configuration."""

    def __init__(self, message: str, *, code: str = "CONFIGURATION_ERROR") -> None:
        super().__init__(message, category=PERMANENT, code=code, abort=True)


class ValidationError(PipelineError):
    """Permanent validation error on payload, object key, metadata, or geometry."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "VALIDATION_ERROR",
        details: Any = None,
    ) -> None:
        super().__init__(message, category=PERMANENT, code=code, abort=True, details=details)


class CorruptedImageError(ValidationError):
    """Image file is unreadable, truncated, corrupted, or violates pixel bounds."""

    def __init__(self, message: str, *, code: str = "CORRUPTED_IMAGE") -> None:
        super().__init__(message, code=code)


class UnsupportedFormatError(ValidationError):
    """Unsupported input/output image format or animated image."""

    def __init__(self, message: str, *, code: str = "UNSUPPORTED_FORMAT") -> None:
        super().__init__(message, code=code)


class EncoderUnavailableError(PipelineError):
    """Required image encoder is not installed or compiled in this Python runtime."""

    def __init__(self, message: str, *, code: str = "ENCODER_UNAVAILABLE") -> None:
        super().__init__(message, category=PERMANENT, code=code, abort=True)


class ImageProcessingError(PipelineError):
    """Image resize or encoding failure."""

    def __init__(self, message: str, *, code: str = "IMAGE_PROCESSING_ERROR") -> None:
        super().__init__(message, category=PERMANENT, code=code, abort=True)


class SourceNotFoundError(PipelineError):
    """Expected source preview object does not exist in R2."""

    def __init__(self, message: str, *, code: str = "SOURCE_NOT_FOUND") -> None:
        super().__init__(message, category=PERMANENT, code=code, abort=True)


class StorageError(PipelineError):
    """Cloudflare R2 S3-compatible API failure."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        code: str = "R2_STORAGE_ERROR",
        details: Any = None,
    ) -> None:
        super().__init__(
            message,
            category=INFRASTRUCTURE if retryable else PERMANENT,
            abort=not retryable,
            code=code,
            details=details,
        )


class DatabaseError(PipelineError):
    """Cloudflare D1 REST API or SQL execution failure."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        code: str = "D1_DATABASE_ERROR",
        details: Any = None,
    ) -> None:
        super().__init__(
            message,
            category=INFRASTRUCTURE if retryable else PERMANENT,
            abort=not retryable,
            code=code,
            details=details,
        )
