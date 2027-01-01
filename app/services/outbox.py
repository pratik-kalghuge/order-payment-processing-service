"""Transactional event insertion. Background delivery is introduced in Phase 6."""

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
