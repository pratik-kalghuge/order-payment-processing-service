"""Stock reservation. The caller must own the surrounding transaction."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import Inventory, OrderItem, Product
from app.schemas import OrderItemCreate, OrderItemResponse


def reserve_stock(db: Session, items: list[OrderItemCreate]) -> list[OrderItemResponse]:
    quantities = {item.product_id: item.quantity for item in items}
    product_ids = sorted(quantities)
    inventory = {
        row.product_id: row
        for row in db.scalars(
            select(Inventory)
            .where(Inventory.product_id.in_(product_ids))
            .order_by(Inventory.product_id)
            .with_for_update()
            # A reused session may already hold this row with stale quantities.
            # Refresh from the locked database row before validating stock.
            .execution_options(populate_existing=True)
        ).all()
    }
    prices = dict(db.execute(
        select(Product.id, Product.price_paise).where(Product.id.in_(product_ids))
    ).all())
    missing = [pid for pid in product_ids if pid not in inventory or pid not in prices]
    if missing:
        raise ServiceError(
            "PRODUCT_NOT_FOUND", "One or more products are unavailable", 404,
            {"product_ids": missing},
        )

    shortages = [
        {"product_id": pid, "requested": quantities[pid], "available": inventory[pid].available}
        for pid in product_ids if inventory[pid].available < quantities[pid]
    ]
    if shortages:
        raise ServiceError("INSUFFICIENT_STOCK", "Not enough stock for this order", 409, {"items": shortages})

    # Validate every row before changing any quantity. The lock order is stable.
    for pid in product_ids:
        inventory[pid].available -= quantities[pid]
        inventory[pid].reserved += quantities[pid]

    return [
        OrderItemResponse(product_id=pid, quantity=quantities[pid], unit_price_paise=prices[pid])
        for pid in product_ids
    ]


def settle_reservation(db: Session, order_id, *, release: bool) -> None:
    """Caller holds the order lock; lock inventory in product order next."""
    quantities = dict(db.execute(select(OrderItem.product_id, OrderItem.quantity).where(
        OrderItem.order_id == order_id,
    )).all())
    rows = db.scalars(select(Inventory).where(
        Inventory.product_id.in_(sorted(quantities)),
    ).order_by(Inventory.product_id).with_for_update().execution_options(populate_existing=True)).all()
    if len(rows) != len(quantities) or any(row.reserved < quantities[row.product_id] for row in rows):
        raise RuntimeError("Order reservation does not match inventory")
    for row in rows:
        quantity = quantities[row.product_id]
        row.reserved -= quantity
        if release:
            row.available += quantity
