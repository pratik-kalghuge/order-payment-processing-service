"""Durable payment initiation: transaction, network, transaction."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import IdempotencyKey, Payment
from app.schemas import PaymentStarted
from app.services import idempotency, orders
from app.services.gateway import GatewayClient


def load_key(db: Session, customer_id: str, endpoint: str, key: str, fingerprint: str):
    row = db.execute(select(
        IdempotencyKey.request_hash, IdempotencyKey.response_code, IdempotencyKey.response_body,
    ).where(
        IdempotencyKey.customer_id == customer_id, IdempotencyKey.endpoint == endpoint,
        IdempotencyKey.key == key,
    )).first()
    if row is not None and row.request_hash != fingerprint:
        raise ServiceError("IDEMPOTENCY_KEY_REUSED", "Idempotency key was already used for a different request", 422)
    return row


def payment_for_order(db: Session, order_id: UUID) -> Payment | None:
    return db.scalar(select(Payment).where(Payment.order_id == order_id).execution_options(populate_existing=True))


def payment_response(payment: Payment) -> idempotency.StoredResponse:
    body = PaymentStarted(
        payment_id=payment.id, order_id=payment.order_id, gateway_ref=payment.gateway_ref,
        status=payment.status, amount_paise=payment.amount_paise,
    ).model_dump(mode="json")
    return idempotency.StoredResponse(200, body)


def start_payment(
    db: Session, customer_id: str, order_id: UUID, key: str,
    body: dict, path: str, gateway: GatewayClient,
) -> idempotency.StoredResponse:
    endpoint = f"POST {path}"
    fingerprint = idempotency.request_hash(body, path)
    with db.begin():
        order = orders.lock_order(db, order_id, customer_id)
        existing = load_key(db, customer_id, endpoint, key, fingerprint)
        if existing is not None and existing.response_code is not None:
            return idempotency.StoredResponse(existing.response_code, existing.response_body)
        payment = payment_for_order(db, order.id)
        if existing is None:
            if payment is not None and payment.gateway_ref is not None:
                raise ServiceError("PAYMENT_ALREADY_STARTED", "Payment already started for this order", 409)
            if order.status != "PENDING_PAYMENT" or order.expires_at <= datetime.now(UTC):
                raise ServiceError("INVALID_STATE", "Order is not awaiting an unexpired payment", 409)
            if payment is None:
                payment = Payment(order_id=order.id, amount_paise=order.total_paise, status="INITIATED")
                db.add(payment)
            db.add(IdempotencyKey(
                customer_id=customer_id, endpoint=endpoint, key=key, request_hash=fingerprint,
            ))
            db.flush()
        if payment is None:
            raise RuntimeError("Payment claim has no associated payment")
        if payment.gateway_ref is not None:
            result = payment_response(payment)
            idempotency.save_response(db, customer_id, endpoint, key, result)
            return result
        payment_id, amount = payment.id, payment.amount_paise

    # No transaction or database lock is held while this call is in flight.
    reference = gateway.charge(payment_id, amount)

    with db.begin():
        orders.lock_order(db, order_id, customer_id)
        payment = payment_for_order(db, order_id)
        existing = load_key(db, customer_id, endpoint, key, fingerprint)
        if existing.response_code is not None:
            return idempotency.StoredResponse(existing.response_code, existing.response_body)
        if payment.gateway_ref is not None and payment.gateway_ref != reference:
            raise ServiceError("GATEWAY_UNAVAILABLE", "Gateway returned a conflicting payment reference", 502)
        payment.gateway_ref = reference
        # A webhook may already have set SUCCEEDED or FAILED. Preserve that state.
        result = payment_response(payment)
        idempotency.save_response(db, customer_id, endpoint, key, result)
    return result
