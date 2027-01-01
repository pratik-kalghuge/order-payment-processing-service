import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import Inventory, Order, Outbox
from app.schemas import OrderCreate
from app.services import expiry, orders, outbox
from conftest import http_server, signed_payload
from mock_consumer.main import create_consumer_app

pytestmark = pytest.mark.integration


def seed_events(engine, count=1):
    with Session(engine, expire_on_commit=False) as session, session.begin():
        rows = [Outbox(event_type="order.created", payload={"order_id": str(uuid4())}) for _ in range(count)]
        session.add_all(rows)
        session.flush()
        return [row.id for row in rows]


def deliver(engine, transport=None, **kwargs):
    with Session(engine, autoflush=False) as session:
        return outbox.deliver_due_events(session, "http://consumer", transport=transport, **kwargs)


def make_pending(engine, count=1):
    ids = []
    with Session(engine, autoflush=False, expire_on_commit=False) as session:
        for index in range(count):
            result = orders.create_order(session, f"expiry-{index}", OrderCreate(items=[{"product_id": 1, "quantity": 1}]), 15, str(uuid4()))
            ids.append(UUID(result.body["id"]))
    return ids


def backdate(engine, identifiers):
    with engine.begin() as connection:
        for index, identifier in enumerate(identifiers):
            connection.execute(update(Order).where(Order.id == identifier).values(
                expires_at=datetime.now(UTC) - timedelta(minutes=10-index),
            ))


def test_outbox_selects_only_due_pending_events_and_limits_batch(db_engine):
    due = set(seed_events(db_engine, 25))
    with Session(db_engine) as session, session.begin():
        session.add_all([
            Outbox(event_type="future", payload={}, next_attempt_at=datetime.now(UTC) + timedelta(hours=1)),
            Outbox(event_type="sent", payload={}, status="SENT", sent_at=datetime.now(UTC)),
            Outbox(event_type="dead", payload={}, status="DEAD", attempts=8),
        ])
    received = []

    def consumer(request):
        assert request.url.path == "/events"
        assert all(value == 3 for value in request.extensions["timeout"].values())
        received.append(json.loads(request.content))
        return httpx.Response(200)

    result = deliver(db_engine, httpx.MockTransport(consumer))
    assert result == {"selected": 20, "sent": 20, "retried": 0, "dead": 0}
    assert len({UUID(event["id"]) for event in received}) == 20
    assert {UUID(event["id"]) for event in received} <= due
    assert all(event["event_type"] == "order.created" for event in received)
    with db_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "SENT")) == 21
        assert connection.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "PENDING")) == 6


@pytest.mark.parametrize("failure", ["timeout", "connection", "http_503", "redirect"])
def test_delivery_failures_back_off_and_are_not_immediately_retried(db_engine, failure):
    event_id = seed_events(db_engine)[0]

    def unavailable(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("slow consumer", request=request)
        if failure == "connection":
            raise httpx.ConnectError("consumer down", request=request)
        return httpx.Response(503 if failure == "http_503" else 307)

    before = datetime.now(UTC)
    result = deliver(db_engine, httpx.MockTransport(unavailable))
    assert result["retried"] == 1
    with db_engine.connect() as connection:
        row = connection.execute(select(Outbox.__table__).where(Outbox.id == event_id)).mappings().one()
    assert row["attempts"] == 1 and row["status"] == "PENDING" and row["sent_at"] is None
    assert before + timedelta(seconds=2) <= row["next_attempt_at"] <= datetime.now(UTC) + timedelta(seconds=2)
    assert deliver(db_engine, httpx.MockTransport(unavailable))["selected"] == 0


def test_consumer_recovers_and_eighth_failure_is_dead(db_engine):
    event_id = seed_events(db_engine)[0]
    unavailable = httpx.MockTransport(lambda request: httpx.Response(503))
    for attempt in range(1, 9):
        with db_engine.begin() as connection:
            connection.execute(update(Outbox).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
        before = datetime.now(UTC)
        result = deliver(db_engine, unavailable)
        with db_engine.connect() as connection:
            row = connection.execute(select(Outbox.__table__).where(Outbox.id == event_id)).mappings().one()
        assert row["attempts"] == attempt
        if attempt < 8:
            assert row["status"] == "PENDING" and result["retried"] == 1
            assert before + timedelta(seconds=2**attempt) <= row["next_attempt_at"] <= datetime.now(UTC) + timedelta(seconds=2**attempt)
        else:
            assert row["status"] == "DEAD" and result["dead"] == 1
    assert deliver(db_engine, unavailable)["selected"] == 0
    recovery_id = seed_events(db_engine)[0]
    assert deliver(db_engine, unavailable)["retried"] == 1
    with db_engine.begin() as connection:
        connection.execute(update(Outbox).where(Outbox.id == recovery_id).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert deliver(db_engine, httpx.MockTransport(lambda request: httpx.Response(200)))["sent"] == 1
    with db_engine.connect() as connection:
        assert connection.scalar(select(Outbox.attempts).where(Outbox.id == recovery_id)) == 1


def test_send_then_rollback_replays_stable_id_without_reprocessing_consumer(db_engine, monkeypatch):
    event_id = seed_events(db_engine)[0]
    consumer = create_consumer_app()
    with http_server(consumer) as url:
        with Session(db_engine, autoflush=False) as session:
            with monkeypatch.context() as patch:
                patch.setattr(session, "flush", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("lost commit after HTTP receipt")))
                with pytest.raises(RuntimeError):
                    outbox.deliver_due_events(session, url)
        with db_engine.connect() as connection:
            assert connection.scalar(select(Outbox.status).where(Outbox.id == event_id)) == "PENDING"
        with Session(db_engine, autoflush=False) as session:
            assert outbox.deliver_due_events(session, url)["sent"] == 1
        with httpx.Client(base_url=url) as client:
            saved = client.get(f"/events/{event_id}")
            assert saved.status_code == 200 and saved.json()["id"] == str(event_id)
            assert len(client.get("/events").json()) == 1
    assert len(consumer.state.events) == 1


def test_expiry_is_bounded_repeatable_and_preserves_future_and_terminal_orders(db_engine):
    expired_ids = make_pending(db_engine, 3)
    future_id = make_pending(db_engine)[0]
    cancelled_id = make_pending(db_engine)[0]
    with Session(db_engine, expire_on_commit=False) as session:
        orders.cancel_order(session, "expiry-0", cancelled_id)
    backdate(db_engine, [*expired_ids, cancelled_id])
    with Session(db_engine, autoflush=False) as session:
        assert expiry.expire_due_orders(session, batch_size=2) == 2
        assert expiry.expire_due_orders(session) == 1
        assert expiry.expire_due_orders(session) == 0
    with db_engine.connect() as connection:
        assert connection.scalar(select(Order.status).where(Order.id == future_id)) == "PENDING_PAYMENT"
        assert connection.scalar(select(Order.status).where(Order.id == cancelled_id)) == "CANCELLED"
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (19, 1)
        assert connection.scalar(select(func.count()).select_from(Outbox).where(Outbox.event_type == "order.expired")) == 3


def test_expiry_skips_an_order_locked_by_another_transaction(db_engine):
    first, second = make_pending(db_engine, 2)
    backdate(db_engine, [first, second])
    with db_engine.begin() as blocker:
        blocker.execute(select(Order.id).where(Order.id == first).with_for_update())
        with Session(db_engine, autoflush=False) as session:
            assert expiry.expire_due_orders(session) == 1
        assert blocker.scalar(select(Order.status).where(Order.id == first)) == "PENDING_PAYMENT"
    with Session(db_engine, autoflush=False) as session:
        assert expiry.expire_due_orders(session) == 1


def test_failed_expiry_rolls_back_only_that_order_and_can_retry(db_engine, monkeypatch):
    first, second = make_pending(db_engine, 2)
    backdate(db_engine, [first, second])
    original = outbox.record_event

    def interrupt(db, kind, order, **details):
        original(db, kind, order, **details)
        if order.id == second:
            db.flush()
            raise RuntimeError("expiry interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "record_event", interrupt)
        with Session(db_engine, autoflush=False) as session, pytest.raises(RuntimeError):
            expiry.expire_due_orders(session)
    with db_engine.connect() as connection:
        assert connection.scalar(select(Order.status).where(Order.id == first)) == "EXPIRED"
        assert connection.scalar(select(Order.status).where(Order.id == second)) == "PENDING_PAYMENT"
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (19, 1)
    with Session(db_engine, autoflush=False) as session:
        assert expiry.expire_due_orders(session) == 1


@pytest.mark.anyio
async def test_expiry_does_not_change_paid_order_or_consumed_stock(api_client, db_engine):
    headers = {"X-Customer-Id": "paid-expiry", "Idempotency-Key": "create"}
    created = await api_client.post("/orders", headers=headers, json={"items": [{"product_id": 1, "quantity": 1}]})
    identifier = created.json()["id"]
    paid = await api_client.post(f"/orders/{identifier}/pay", headers={**headers, "Idempotency-Key": "pay"})
    payment = paid.json()
    raw, signed = signed_payload({"event_id": "paid-before-expiry", "payment_id": payment["payment_id"],
        "gateway_ref": payment["gateway_ref"], "amount_paise": payment["amount_paise"], "type": "payment.succeeded"})
    assert (await api_client.post("/webhooks/payment", content=raw, headers=signed)).status_code == 200
    backdate(db_engine, [UUID(identifier)])
    with Session(db_engine, autoflush=False) as session:
        assert expiry.expire_due_orders(session) == 0
    with db_engine.connect() as connection:
        assert connection.scalar(select(Order.status)) == "PAID"
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (19, 0)
