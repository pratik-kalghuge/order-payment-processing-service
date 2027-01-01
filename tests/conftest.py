"""Isolated PostgreSQL fixtures; never clean application tables or databases."""

import os
import json
import time
import socket
import threading
from contextlib import contextmanager
from collections.abc import Generator
from pathlib import Path
from uuid import uuid4
from threading import Lock

import pytest
import httpx
import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config import Settings, get_settings
from app.db import get_db
from app.main import create_app
from app.services.gateway import get_gateway
from app.services.signatures import sign

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def http_server(application):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(application, log_level="error", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started, "Local test server did not start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
        assert not thread.is_alive(), "Local test server did not shut down"


def validate_test_database_url(value: str, application_url: str) -> URL:
    """Require an explicitly named test database on a different DB target."""
    url = make_url(value)
    if url.drivername != "postgresql+psycopg":
        raise ValueError("TEST_DATABASE_URL must use postgresql+psycopg")
    if not url.database or not url.database.endswith("_test"):
        raise ValueError("TEST_DATABASE_URL database must end in _test")
    application = make_url(application_url)
    if (url.host, url.port or 5432, url.database) == (
        application.host, application.port or 5432, application.database
    ):
        raise ValueError("TEST_DATABASE_URL must differ from DATABASE_URL")
    return url


def migration_config(connection) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    return config


@pytest.fixture
def db_engine() -> Generator[Engine, None, None]:
    configured_url = os.getenv("TEST_DATABASE_URL")
    if not configured_url:
        if os.getenv("REQUIRE_DATABASE_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is required for this test run")
        pytest.skip("Set TEST_DATABASE_URL or use the Compose tests service")

    application_url = str(Settings().database_url)
    test_url = validate_test_database_url(configured_url, application_url)
    schema = "test_" + uuid4().hex
    admin_engine = create_engine(test_url, connect_args={"connect_timeout": 5})
    engine = None
    schema_created = False
    try:
        with admin_engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        schema_created = True
        engine = create_engine(
            test_url,
            isolation_level="READ COMMITTED",
            connect_args={"connect_timeout": 5, "options": f"-csearch_path={schema} -clock_timeout=5s -cstatement_timeout=10s"},
        )
        with engine.begin() as connection:
            command.upgrade(migration_config(connection), "head")
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if schema_created:
            with admin_engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
        admin_engine.dispose()


@pytest.fixture
def db_session(db_engine: Engine) -> Generator[Session, None, None]:
    with Session(db_engine, autoflush=False, expire_on_commit=False) as session:
        yield session
        session.rollback()


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeGateway:
    def __init__(self):
        self.mutex = Lock()
        self.calls = []
        self.charges = {}
        self.after_charge = None

    def charge(self, payment_id, amount_paise):
        with self.mutex:
            self.calls.append((payment_id, amount_paise))
            reference = self.charges.setdefault(payment_id, f"gw_{payment_id.hex}")
        if self.after_charge is not None:
            self.after_charge(payment_id, amount_paise, reference)
        return reference


def signed_payload(payload, *, raw=None, timestamp=None):
    raw = raw if raw is not None else json.dumps(payload, separators=(",", ":")).encode()
    timestamp = timestamp if timestamp is not None else str(int(time.time()))
    return raw, {"Content-Type": "application/json", "X-Timestamp": timestamp,
        "X-Signature": sign(raw, timestamp, get_settings().webhook_secret.get_secret_value())}


@pytest.fixture
def fake_gateway():
    return FakeGateway()


@pytest.fixture
def api_app(db_engine: Engine, fake_gateway):
    application = create_app()
    factory = sessionmaker(bind=db_engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with factory() as session:
            yield session

    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_gateway] = lambda: fake_gateway
    return application


@pytest.fixture
async def api_client(api_app):
    async with api_app.router.lifespan_context(api_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client
