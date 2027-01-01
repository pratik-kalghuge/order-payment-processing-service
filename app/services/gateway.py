"""Bounded HTTP gateway calls; invoked after the database transaction commits."""

from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings, get_settings
from app.errors import ServiceError


class ChargeResponse(BaseModel):
    gateway_ref: str = Field(min_length=1)


class GatewayClient:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.transport = transport

    def charge(self, payment_id: UUID, amount_paise: int) -> str:
        try:
            with httpx.Client(timeout=httpx.Timeout(5.0), transport=self.transport) as client:
                response = client.post(
                    self.base_url + "/charges",
                    json={"payment_id": str(payment_id), "amount_paise": amount_paise},
                    headers={"Idempotency-Key": str(payment_id)},
                )
                response.raise_for_status()
                return ChargeResponse.model_validate_json(response.content).gateway_ref
        except httpx.TimeoutException as exc:
            raise ServiceError("GATEWAY_TIMEOUT", "Payment initiation timed out; retry with the same key", 504) from exc
        except (httpx.HTTPError, ValidationError) as exc:
            raise ServiceError("GATEWAY_UNAVAILABLE", "Payment gateway unavailable; retry with the same key", 502) from exc


def get_gateway(settings: Annotated[Settings, Depends(get_settings)]) -> GatewayClient:
    return GatewayClient(str(settings.gateway_url))
