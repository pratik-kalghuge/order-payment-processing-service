"""Transactional event insertion and bounded, at-least-once delivery."""

from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Order, Outbox
from app.schemas import OrderItemResponse


def record_event(db: Session, event_type: str, order: Order, **details) -> None:
    db.add(Outbox(event_type=event_type, payload={
        "order_id": str(order.id), "customer_id": order.customer_id,
        "status": order.status, "total_paise": order.total_paise, **details,
    }))


def record_order_created(db: Session, order: Order, items: list[OrderItemResponse]) -> None:
    db.add(Outbox(
        event_type="order.created",
        payload={
            "order_id": str(order.id),
            "customer_id": order.customer_id,
            "status": order.status,
            "total_paise": order.total_paise,
            "expires_at": order.expires_at.isoformat(),
            "items": [item.model_dump(mode="json") for item in items],
        },
    ))


def deliver_due_events(
    db: Session, consumer_url: str, *, batch_size: int = 20,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, int]:
    if not 1 <= batch_size <= 20:
        raise ValueError("Outbox batches must contain 1 to 20 events")
    result = {"selected": 0, "sent": 0, "retried": 0, "dead": 0}
    with db.begin():
        rows = db.scalars(select(Outbox).where(
            Outbox.status == "PENDING", Outbox.next_attempt_at <= func.now(),
        ).order_by(Outbox.created_at, Outbox.id).limit(batch_size)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True)).all()
        result["selected"] = len(rows)
        if not rows:
            return result
        with httpx.Client(timeout=httpx.Timeout(3.0), transport=transport) as client:
            for event in rows:
                try:
                    response = client.post(consumer_url.rstrip("/") + "/events", json={
                        "id": str(event.id), "event_type": event.event_type,
                        "payload": event.payload, "created_at": event.created_at.isoformat(),
                    })
                    response.raise_for_status()
                except httpx.HTTPError:
                    event.attempts += 1
                    if event.attempts >= 8:
                        event.status = "DEAD"
                        result["dead"] += 1
                    else:
                        event.next_attempt_at = datetime.now(UTC) + timedelta(seconds=2 ** event.attempts)
                        result["retried"] += 1
                else:
                    event.status, event.sent_at = "SENT", datetime.now(UTC)
                    result["sent"] += 1
        db.flush()
    return result
