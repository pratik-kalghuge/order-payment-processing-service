"""Actual Redis messages execute real task entry points against isolated data."""

import os
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from celery.contrib.testing.worker import start_worker
from fastapi.responses import JSONResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import Inventory, Order, Outbox
from app.schemas import OrderCreate
from app.services.orders import create_order
from app.workers import tasks
from app.workers.celery_app import create_celery_app
from conftest import http_server
from mock_consumer.main import create_consumer_app

pytestmark = pytest.mark.integration


def wait_for(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail("Redis-backed worker did not produce the expected database state")


def test_redis_worker_delivers_retries_and_expires_orders(db_engine, monkeypatch):
    broker = os.getenv("TEST_REDIS_URL")
    if not broker:
        if os.getenv("REQUIRE_DATABASE_TESTS") == "1":
            pytest.fail("TEST_REDIS_URL is required for the full worker test")
        pytest.skip("Set TEST_REDIS_URL or run the Compose tests service")
    assert broker != str(get_settings().redis_url), "Use the dedicated test Redis service"
    consumer = create_consumer_app()
    consumer.state.unavailable = True

    @consumer.middleware("http")
    async def temporary_outage(request, call_next):
        if consumer.state.unavailable and request.method == "POST":
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return await call_next(request)

    factory = sessionmaker(db_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(tasks, "get_session_factory", lambda: factory)
    with Session(db_engine, autoflush=False) as session:
        created = create_order(session, "broker-test", OrderCreate(items=[{"product_id": 1, "quantity": 1}]), 15, str(uuid4()))
    order_id = UUID(created.body["id"])
    with db_engine.connect() as connection:
        event_id = connection.scalar(select(Outbox.id))

    def event_state():
        with db_engine.connect() as connection:
            return connection.execute(select(Outbox.status, Outbox.attempts).where(Outbox.id == event_id)).one()

    with http_server(consumer) as url:
        settings = get_settings().model_copy(update={"consumer_url": url})
        monkeypatch.setattr(tasks, "get_settings", lambda: settings)
        application = create_celery_app(settings, broker_url=broker)
        queue = "verification-" + uuid4().hex
        application.conf.task_default_queue = queue
        try:
            with start_worker(application, pool="solo", perform_ping_check=False, queues=[queue], shutdown_timeout=10):
                application.send_task("orders.deliver_outbox", queue=queue)
                wait_for(lambda: event_state() == ("PENDING", 1))
                consumer.state.unavailable = False
                with db_engine.begin() as connection:
                    connection.execute(update(Outbox).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
                application.send_task("orders.deliver_outbox", queue=queue)
                wait_for(lambda: event_state() == ("SENT", 1))
                with httpx.Client(base_url=url) as client:
                    assert client.get(f"/events/{event_id}").status_code == 200
                with db_engine.begin() as connection:
                    connection.execute(update(Order).where(Order.id == order_id).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
                application.send_task("orders.expire_unpaid", queue=queue)

                def expired():
                    with db_engine.connect() as connection:
                        return connection.scalar(select(Order.status).where(Order.id == order_id)) == "EXPIRED"

                wait_for(expired)
                application.send_task("orders.deliver_outbox", queue=queue)

                def all_sent():
                    with db_engine.connect() as connection:
                        return connection.scalars(select(Outbox.status)).all() == ["SENT", "SENT"]

                wait_for(all_sent)
                with db_engine.connect() as connection:
                    assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (20, 0)
                assert len(consumer.state.events) == 2
        finally:
            application.close()
