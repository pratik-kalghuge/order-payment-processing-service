from fastapi import APIRouter

from app.api.dependencies import Database
from app.schemas import ProductResponse
from app.services import products

router = APIRouter(prefix="/products", tags=["products"])


@router.get("", response_model=list[ProductResponse])
def list_products(db: Database) -> list[ProductResponse]:
    return products.list_products(db)
