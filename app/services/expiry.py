"""Expire each order in its own transaction to keep inventory lock order global."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Order
from app.services.orders import expire_if_due


def expire_due_orders(db: Session, *, batch_size: int = 100) -> int:
    if not 1 <= batch_size <= 1000:
        raise ValueError("Expiry batches must contain 1 to 1000 orders")
    expired = 0
    for _ in range(batch_size):
        with db.begin():
            order = db.scalar(select(Order).where(
                Order.status == "PENDING_PAYMENT", Order.expires_at <= func.now(),
            ).order_by(Order.expires_at, Order.id).limit(1).with_for_update(skip_locked=True)
                .execution_options(populate_existing=True))
            if order is None:
                break
            # One database clock value for selection and deadline evaluation.
            if expire_if_due(db, order, now=db.scalar(select(func.now()))):
                expired += 1
        # Commit and release this order's inventory before selecting another.
    return expired
