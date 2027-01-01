import asyncio

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.main import create_app
from conftest import validate_test_database_url


def test_health_does_not_require_a_database(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "test-only-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://none:none@127.0.0.1:1/unreachable")
    get_settings.cache_clear()

    async def request_health():
        application = create_app()
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://test"
            ) as client:
                return await client.get("/health")

    try:
        response = asyncio.run(request_health())
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("ttl", [0, -1, "invalid"])
def test_settings_reject_invalid_order_ttl(ttl):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, webhook_secret="test", order_ttl_minutes=ttl)


def test_settings_require_webhook_secret(monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_reject_wrong_postgres_driver():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, webhook_secret="test", database_url="postgresql+asyncpg://app:app@db/orders")


@pytest.mark.parametrize(
    ("candidate", "application"),
    [
        ("postgresql+psycopg://app:app@db/orders", "postgresql+psycopg://app:app@db/orders"),
        ("postgresql+psycopg://app:app@db/orders_test", "postgresql+psycopg://other:other@db:5432/orders_test"),
        ("sqlite:///orders_test", "postgresql+psycopg://app:app@db/orders"),
    ],
)
def test_database_fixture_rejects_unsafe_target(candidate, application):
    with pytest.raises(ValueError):
        validate_test_database_url(candidate, application)
