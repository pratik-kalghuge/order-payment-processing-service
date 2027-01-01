from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Inventory, Product
from app.schemas import ProductResponse


def list_products(db: Session) -> list[ProductResponse]:
    rows = db.execute(
        select(Product, Inventory).outerjoin(Inventory).order_by(Product.id)
    ).all()
    return [
        ProductResponse(
            id=product.id, sku=product.sku, name=product.name, price_paise=product.price_paise,
            available=inventory.available if inventory is not None else 0,
            reserved=inventory.reserved if inventory is not None else 0,
        )
        for product, inventory in rows
    ]
