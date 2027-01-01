from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.dependencies import Customer, Database, IdempotencyHeader
from app.config import Settings, get_settings
from app.schemas import ErrorResponse, OrderCreate, OrderCreated, OrderDetail
from app.services import orders

router = APIRouter(prefix="/orders", tags=["orders"])


@router.post(
    "", response_model=OrderCreated, status_code=201,
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    description=(
        "Create an order and reserve stock. Matching Idempotency-Key retries replay "
        "the original response; a changed request with the same key returns 422."
    ),
)
def create_order(
    request: OrderCreate,
    customer_id: Customer,
    db: Database,
    settings: Annotated[Settings, Depends(get_settings)],
    idempotency_key: IdempotencyHeader,
    http_request: Request,
) -> JSONResponse:
    response = orders.create_order(
        db, customer_id, request, settings.order_ttl_minutes,
        idempotency_key, path=http_request.url.path,
    )
    return JSONResponse(status_code=response.status_code, content=response.body)


@router.get("/{order_id}", response_model=OrderDetail, responses={404: {"model": ErrorResponse}})
def get_order(order_id: UUID, customer_id: Customer, db: Database) -> OrderDetail:
    return orders.get_order(db, customer_id, order_id)


@router.post("/{order_id}/cancel", response_model=OrderCreated, responses={
    404: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
})
def cancel_order(order_id: UUID, customer_id: Customer, db: Database) -> OrderCreated:
    return orders.cancel_order(db, customer_id, order_id)
