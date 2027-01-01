from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.dependencies import Customer, Database, IdempotencyHeader
from app.schemas import ErrorResponse, PaymentStart, PaymentStarted
from app.services.gateway import GatewayClient, get_gateway
from app.services.payments import start_payment

router = APIRouter(tags=["payments"])


@router.post("/orders/{order_id}/pay", response_model=PaymentStarted, responses={
    404: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
    502: {"model": ErrorResponse}, 504: {"model": ErrorResponse},
})
def pay(
    order_id: UUID, customer_id: Customer, db: Database, idempotency_key: IdempotencyHeader,
    http_request: Request, gateway: Annotated[GatewayClient, Depends(get_gateway)],
    payload: PaymentStart | None = None,
) -> JSONResponse:
    result = start_payment(db, customer_id, order_id, idempotency_key,
        (payload or PaymentStart()).model_dump(mode="json"), http_request.url.path, gateway)
    return JSONResponse(status_code=result.status_code, content=result.body)
