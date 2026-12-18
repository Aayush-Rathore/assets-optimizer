"""Cloudflare D1 REST API client for asset configuration upserts."""

from __future__ import annotations

import json
from typing import Any

import requests

from .config import D1Config
from .errors import DatabaseError

UPSERT_ASSET_CONFIG_SQL = """
INSERT INTO configurations (
    config_key,
    config_type,
    config_value,
    scope,
    description,
    is_public
)
VALUES (?, 'asset', ?, 'global', ?, 1)
ON CONFLICT(scope, config_key) DO UPDATE SET
    config_type = excluded.config_type,
    config_value = excluded.config_value,
    description = excluded.description,
    is_public = 1,
    updated_at = CURRENT_TIMESTAMP;
""".strip()

_TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})


class D1Client:
    """Parameterized Cloudflare D1 HTTP API client."""

    def __init__(
        self,
        config: D1Config,
        *,
        session: requests.Session | None = None,
    ) -> None:
        self._config = config
        self._session = session or requests.Session()

    def upsert_asset_configuration(
        self,
        *,
        asset_name: str,
        config_value: dict[str, Any],
        description: str,
    ) -> dict[str, Any]:
        """Upsert a public asset record into D1 ``configurations``."""
        config_key = f"assets.{asset_name}"
        config_value_json = json.dumps(config_value, separators=(",", ":"), ensure_ascii=False)

        payload = {
            "sql": UPSERT_ASSET_CONFIG_SQL,
            "params": [config_key, config_value_json, description],
        }
        headers = {
            "Authorization": f"Bearer {self._config.api_token}",
            "Content-Type": "application/json",
        }

        try:
            response = self._session.post(
                self._config.query_url,
                headers=headers,
                json=payload,
                timeout=(5.0, self._config.timeout_secs),
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise DatabaseError(
                f"Cloudflare D1 request timed out or failed to connect: {type(exc).__name__}",
                retryable=True,
                code="D1_NETWORK_ERROR",
            ) from exc
        except requests.RequestException as exc:
            raise DatabaseError(
                f"Cloudflare D1 request failed: {type(exc).__name__}",
                retryable=True,
                code="D1_REQUEST_ERROR",
            ) from exc

        if response.status_code >= 400:
            retryable = response.status_code in _TRANSIENT_HTTP_CODES or response.status_code >= 500
            detail = _extract_error_summary(response)
            raise DatabaseError(
                f"Cloudflare D1 API returned HTTP {response.status_code}: {detail}",
                retryable=retryable,
                code=f"D1_HTTP_{response.status_code}",
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise DatabaseError(
                "Cloudflare D1 API returned invalid JSON",
                retryable=True,
                code="D1_INVALID_RESPONSE",
            ) from exc

        if not isinstance(body, dict) or body.get("success") is not True:
            errors = body.get("errors") if isinstance(body, dict) else None
            raise DatabaseError(
                f"Cloudflare D1 query failed: {_format_cf_errors(errors)}",
                retryable=_is_transient_cf_error(errors),
                code="D1_QUERY_FAILED",
            )

        results = body.get("result")
        if isinstance(results, list):
            for statement_result in results:
                if isinstance(statement_result, dict) and statement_result.get("success") is False:
                    raise DatabaseError(
                        "Cloudflare D1 statement execution reported failure",
                        retryable=False,
                        code="D1_STATEMENT_FAILED",
                    )

        return {
            "config_key": config_key,
            "scope": "global",
            "config_type": "asset",
            "is_public": 1,
            "meta": _first_meta(results),
        }


def _extract_error_summary(response: requests.Response) -> str:
    try:
        parsed = response.json()
    except ValueError:
        text = (response.text or "").strip()
        return text[:200] if text else response.reason or "unknown error"

    if isinstance(parsed, dict):
        return _format_cf_errors(parsed.get("errors"))
    return "unexpected error response"


def _format_cf_errors(errors: Any) -> str:
    if not isinstance(errors, list) or not errors:
        return "unknown Cloudflare D1 error"
    parts: list[str] = []
    for err in errors[:3]:
        if isinstance(err, dict):
            code = err.get("code")
            msg = str(err.get("message", "unknown"))
            parts.append(f"[{code}] {msg}" if code is not None else msg)
        else:
            parts.append(str(err))
    return "; ".join(parts)


def _is_transient_cf_error(errors: Any) -> bool:
    if not isinstance(errors, list):
        return False
    for err in errors:
        if not isinstance(err, dict):
            continue
        msg = str(err.get("message", "")).lower()
        transient_tokens = ("timeout", "busy", "locked", "overloaded", "unavailable")
        if any(token in msg for token in transient_tokens):
            return True
    return False


def _first_meta(results: Any) -> dict[str, Any]:
    if isinstance(results, list) and results and isinstance(results[0], dict):
        meta = results[0].get("meta")
        if isinstance(meta, dict):
            return {
                "changes": meta.get("changes"),
                "rows_written": meta.get("rows_written"),
                "duration": meta.get("duration"),
            }
    return {}
