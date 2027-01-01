"""Request and response contracts. Money is expressed in integer paise."""

from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_BIGINT = 2**63 - 1
ProductId = Annotated[int, Field(strict=True, gt=0, le=MAX_BIGINT)]
Quantity = Annotated[int, Field(strict=True, ge=1, le=100)]
OrderStatus = Literal[
    "PENDING_PAYMENT", "PAID", "PAYMENT_FAILED", "CANCELLED", "EXPIRED", "FULFILLED"
]


class OrderItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: ProductId
    quantity: Quantity


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[OrderItemCreate] = Field(min_length=1)

    @model_validator(mode="after")
    def reject_repeated_products(self) -> Self:
        ids = [item.product_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("Each product_id must appear only once")
        return self


class ProductResponse(BaseModel):
    id: int
    sku: str
    name: str
    price_paise: int
    available: int
    reserved: int


class OrderCreated(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: OrderStatus
    total_paise: int
    expires_at: datetime


class OrderItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    product_id: int
    quantity: int
    unit_price_paise: int


class OrderDetail(OrderCreated):
    customer_id: str
    created_at: datetime
    items: list[OrderItemResponse]


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody


class PaymentStart(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PaymentStarted(BaseModel):
    payment_id: UUID
    order_id: UUID
    gateway_ref: str
    status: Literal["INITIATED", "SUCCEEDED", "FAILED"]
    amount_paise: int


class PaymentWebhook(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1)
    payment_id: UUID
    gateway_ref: str = Field(min_length=1)
    type: Literal["payment.succeeded", "payment.failed"]
    amount_paise: Annotated[int, Field(strict=True, gt=0, le=MAX_BIGINT)]
