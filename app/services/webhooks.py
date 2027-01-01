"""Signed events are deduplicated and applied in one PostgreSQL transaction."""

import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Payment, WebhookEvent
from app.schemas import PaymentWebhook
from app.services import inventory, orders, outbox, state

logger = logging.getLogger(__name__)


def process_event(db: Session, event: PaymentWebhook) -> None:
    with db.begin():
        claimed = db.execute(insert(WebhookEvent).values(
            event_id=event.event_id, payload=event.model_dump(mode="json"),
        ).on_conflict_do_nothing().returning(WebhookEvent.event_id)).first()
        if claimed is None:
            return
        order_id = db.scalar(select(Payment.order_id).where(Payment.id == event.payment_id))
        if order_id is None:
            logger.warning("Unknown payment callback: %s", event.event_id)
            return
        order = orders.lock_order(db, order_id)
        payment = db.scalar(select(Payment).where(Payment.id == event.payment_id).execution_options(populate_existing=True))
        conflicting_ref = db.scalar(select(Payment.id).where(
            Payment.gateway_ref == event.gateway_ref, Payment.id != payment.id,
        ))
        if payment.amount_paise != event.amount_paise or conflicting_ref is not None or (
            payment.gateway_ref is not None and payment.gateway_ref != event.gateway_ref
        ):
            logger.warning("Payment callback amount/reference mismatch: %s", event.event_id)
            return
        # A signed early callback may establish the reference before /pay finishes.
        payment.gateway_ref = event.gateway_ref
        orders.expire_if_due(db, order)
        succeeded = event.type == "payment.succeeded"
        if succeeded and order.status in {"CANCELLED", "EXPIRED", "PAYMENT_FAILED"}:
            payment.status = "SUCCEEDED"
            if not payment.refund_required:
                payment.refund_required = True
                outbox.record_event(db, "payment.needs_refund", order,
                    payment_id=str(payment.id), gateway_ref=event.gateway_ref, amount_paise=event.amount_paise)
            return
        if order.status != "PENDING_PAYMENT":
            logger.info("Stale payment callback: %s", event.event_id)
            return
        payment.status = "SUCCEEDED" if succeeded else "FAILED"
        state.transition(order, "PAID" if succeeded else "PAYMENT_FAILED")
        inventory.settle_reservation(db, order.id, release=not succeeded)
        outbox.record_event(db, "order.paid" if succeeded else "order.payment_failed", order, payment_id=str(payment.id))
