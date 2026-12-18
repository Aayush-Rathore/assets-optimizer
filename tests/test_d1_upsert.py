"""Cloudflare D1 parameterized upsert and error-handling tests."""

from __future__ import annotations

import json

import pytest
import requests

from shared.config import D1Config
from shared.d1_client import D1Client
from shared.errors import DatabaseError
from tests.conftest import FakeD1Session, FakeHTTPResponse


def test_d1_upsert_inserts_and_updates_idempotently(
    d1_config: D1Config, fake_d1_session: FakeD1Session
) -> None:
    client = D1Client(d1_config, session=fake_d1_session)  # type: ignore[arg-type]

    first_value = {
        "url": "https://cdn.foodazy.com/assets/pizza.webp",
        "original_filename": "pizza.png",
        "variants": [
            {
                "format": "webp",
                "url": "https://cdn.foodazy.com/assets/pizza.webp",
                "width": 64,
                "height": 64,
            }
        ],
    }
    res1 = client.upsert_asset_configuration(
        asset_name="pizza",
        config_value=first_value,
        description="Optimized asset variants for pizza.png",
    )
    assert res1["config_key"] == "assets.pizza"
    assert res1["is_public"] == 1

    # Verify Bearer auth header and parameterized SQL
    req = fake_d1_session.requests_log[0]
    assert req["headers"]["Authorization"] == f"Bearer {d1_config.api_token}"
    assert "ON CONFLICT(scope, config_key) DO UPDATE" in req["json"]["sql"]
    assert req["json"]["params"][0] == "assets.pizza"

    # Replace existing asset -> must keep a single row (UNIQUE(scope, config_key))
    second_value = {
        "url": "https://cdn.foodazy.com/assets/pizza.avif",
        "original_filename": "pizza.png",
        "variants": [
            {
                "format": "avif",
                "url": "https://cdn.foodazy.com/assets/pizza.avif",
                "width": 64,
                "height": 64,
            }
        ],
    }
    client.upsert_asset_configuration(
        asset_name="pizza",
        config_value=second_value,
        description="Replaced pizza asset",
    )

    rows = fake_d1_session.fetch_all_configs()
    assert len(rows) == 1
    assert rows[0]["config_key"] == "assets.pizza"
    assert rows[0]["config_type"] == "asset"
    assert rows[0]["scope"] == "global"
    assert rows[0]["is_public"] == 1
    assert json.loads(rows[0]["config_value"]) == second_value


def test_d1_classifies_http_and_timeout_failures_without_leaking_token(
    d1_config: D1Config, fake_d1_session: FakeD1Session
) -> None:
    client = D1Client(d1_config, session=fake_d1_session)  # type: ignore[arg-type]

    fake_d1_session.forced_response = FakeHTTPResponse(
        401, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}
    )
    with pytest.raises(DatabaseError) as exc_auth:
        client.upsert_asset_configuration(
            asset_name="pizza",
            config_value={"url": "https://cdn.foodazy.com/assets/pizza.webp"},
            description="test",
        )
    assert exc_auth.value.category == "permanent"
    assert d1_config.api_token not in exc_auth.value.message

    fake_d1_session.forced_response = FakeHTTPResponse(
        503, {"success": False, "errors": [{"code": 5000, "message": "Service unavailable"}]}
    )
    with pytest.raises(DatabaseError) as exc_503:
        client.upsert_asset_configuration(
            asset_name="pizza",
            config_value={"url": "https://cdn.foodazy.com/assets/pizza.webp"},
            description="test",
        )
    assert exc_503.value.category == "infrastructure"
    assert exc_503.value.abort is False

    fake_d1_session.forced_response = requests.Timeout("timed out")
    with pytest.raises(DatabaseError) as exc_timeout:
        client.upsert_asset_configuration(
            asset_name="pizza",
            config_value={"url": "https://cdn.foodazy.com/assets/pizza.webp"},
            description="test",
        )
    assert exc_timeout.value.category == "infrastructure"
    assert d1_config.api_token not in exc_timeout.value.message
