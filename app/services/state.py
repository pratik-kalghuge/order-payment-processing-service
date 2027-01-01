"""Call transition only after acquiring the order's FOR UPDATE lock."""

from app.errors import ServiceError
from app.models import Order

ALLOWED = {
    "PENDING_PAYMENT": {"PAID", "PAYMENT_FAILED", "CANCELLED", "EXPIRED"},
    "PAID": {"FULFILLED"},
}


def transition(order: Order, new_status: str) -> None:
    if new_status not in ALLOWED.get(order.status, set()):
        raise ServiceError("INVALID_STATE", f"Cannot change order from {order.status} to {new_status}", 409)
    order.status = new_status
