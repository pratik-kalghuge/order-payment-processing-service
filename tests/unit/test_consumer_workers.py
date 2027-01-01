from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.workers.celery_app import create_celery_app
from mock_consumer.main import create_consumer_app


@pytest.mark.anyio
async def test_consumer_deduplicates_preserves_original_event_and_filters_orders():
    application = create_consumer_app()
    order_id, event_id = uuid4(), uuid4()
    event = {"id": str(event_id), "event_type": "order.created",
        "payload": {"order_id": str(order_id)}, "created_at": datetime.now(UTC).isoformat()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://consumer") as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.post("/events", json=event)).json()["duplicate"] is False
        repeated = await client.post("/events", json={**event, "event_type": "changed"})
        assert repeated.json()["duplicate"] is True
        assert (await client.get(f"/events/{event_id}")).json()["event_type"] == "order.created"
        assert len((await client.get("/events", params={"order_id": str(order_id)})).json()) == 1
        assert (await client.get("/events", params={"order_id": str(uuid4())})).json() == []
        assert (await client.get(f"/events/{uuid4()}")).json()["error"]["code"] == "NOT_FOUND"
        invalid = await client.post("/events", json={**event, "created_at": "2026-01-01T00:00:00"})
        assert invalid.status_code == 422
    assert len(application.state.events) == 1
    assert create_consumer_app().state.events == {}  # Demo deduplication resets on restart.


@pytest.mark.parametrize("field", ["outbox_poll_interval_seconds", "expiry_sweep_interval_seconds"])
@pytest.mark.parametrize("value", [0, -1, float("inf")])
def test_worker_intervals_are_positive_and_finite(field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, webhook_secret="test", **{field: value})


def test_worker_tasks_and_periodic_schedule_are_registered():
    settings = Settings(_env_file=None, webhook_secret="test",
        outbox_poll_interval_seconds=0.3, expiry_sweep_interval_seconds=4)
    application = create_celery_app(settings, broker_url="memory://")
    try:
        assert {"orders.deliver_outbox", "orders.expire_unpaid"} <= set(application.tasks)
        assert application.conf.beat_schedule["deliver-pending-events"]["schedule"] == 0.3
        assert application.conf.beat_schedule["expire-unpaid-orders"]["schedule"] == 4
        assert application.conf.task_acks_late and application.conf.task_reject_on_worker_lost
        assert application.conf.accept_content == ["json"]
    finally:
        application.close()
