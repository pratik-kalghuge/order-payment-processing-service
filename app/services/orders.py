from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import Order, OrderItem
from app.schemas import MAX_BIGINT, OrderCreate, OrderCreated, OrderDetail, OrderItemResponse
from app.services import idempotency, inventory, outbox, state


def create_order(
    db: Session, customer_id: str, request: OrderCreate, ttl_minutes: int,
    idempotency_key: str, *, path: str = "/orders",
) -> idempotency.StoredResponse:
    """Own one transaction; rollback releases reservations and locks on failure.

    Supply a session without an active transaction. It can be reused after this
    operation completes, including after an exception rolls the transaction back.
    """
    endpoint = f"POST {path}"
    fingerprint = idempotency.request_hash(request.model_dump(mode="json"), path)
    with db.begin():
        replay = idempotency.claim_or_replay(
            db, customer_id, endpoint, idempotency_key, fingerprint,
        )
        if replay is not None:
            return replay
        created = _create_order(db, customer_id, request, ttl_minutes)
        response = idempotency.StoredResponse(201, created.model_dump(mode="json"))
        idempotency.save_response(db, customer_id, endpoint, idempotency_key, response)
    return response


def _create_order(
    db: Session, customer_id: str, request: OrderCreate, ttl_minutes: int,
) -> OrderCreated:
    """Business changes run inside the same transaction as the idempotency claim."""
    items = inventory.reserve_stock(db, request.items)
    total = sum(item.unit_price_paise * item.quantity for item in items)
    if total > MAX_BIGINT:
        raise ServiceError("VALIDATION_ERROR", "Order total exceeds the supported amount", 422)
    order = Order(
        customer_id=customer_id,
        status="PENDING_PAYMENT",
        total_paise=total,
        expires_at=datetime.now(UTC) + timedelta(minutes=ttl_minutes),
    )
    db.add(order)
    db.flush()  # Obtain the UUID and server timestamp before inserting children.
    db.add_all([OrderItem(order_id=order.id, **item.model_dump()) for item in items])
    outbox.record_order_created(db, order, items)
    db.flush()
    return OrderCreated.model_validate(order)


def get_order(db: Session, customer_id: str, order_id: UUID) -> OrderDetail:
    order = db.scalar(select(Order).where(Order.id == order_id, Order.customer_id == customer_id))
    if order is None:
        raise ServiceError("ORDER_NOT_FOUND", "Order not found", 404)
    items = db.scalars(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.product_id)
    ).all()
    return OrderDetail(
        **OrderCreated.model_validate(order).model_dump(),
        customer_id=order.customer_id,
        created_at=order.created_at,
        items=[OrderItemResponse.model_validate(item) for item in items],
    )


def lock_order(db: Session, order_id: UUID, customer_id: str | None = None) -> Order:
    query = select(Order).where(Order.id == order_id)
    if customer_id is not None:
        query = query.where(Order.customer_id == customer_id)
    order = db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if order is None:
        raise ServiceError("ORDER_NOT_FOUND", "Order not found", 404)
    return order


def cancel_order(db: Session, customer_id: str, order_id: UUID) -> OrderCreated:
    with db.begin():
        order = lock_order(db, order_id, customer_id)
        state.transition(order, "CANCELLED")
        inventory.settle_reservation(db, order.id, release=True)
        outbox.record_event(db, "order.cancelled", order)
        response = OrderCreated.model_validate(order)
    return response


def expire_if_due(db: Session, order: Order, *, now: datetime | None = None) -> bool:
    """Caller holds the order lock; state, stock, and event commit together."""
    if order.status != "PENDING_PAYMENT" or order.expires_at > (now or datetime.now(UTC)):
        return False
    state.transition(order, "EXPIRED")
    inventory.settle_reservation(db, order.id, release=True)
    outbox.record_event(db, "order.expired", order)
    return True
