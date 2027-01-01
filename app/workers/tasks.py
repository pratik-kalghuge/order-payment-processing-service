from app.config import get_settings
from app.db import get_session_factory
from app.services.expiry import expire_due_orders
from app.services.outbox import deliver_due_events


def deliver_outbox() -> dict[str, int]:
    with get_session_factory()() as db:
        return deliver_due_events(db, str(get_settings().consumer_url))


def expire_unpaid() -> dict[str, int]:
    with get_session_factory()() as db:
        return {"expired": expire_due_orders(db)}
