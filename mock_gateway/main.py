import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, HttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import IdempotencyHeader
from app.errors import ServiceError, register_error_handlers
from app.schemas import MAX_BIGINT, ErrorResponse
from app.services.signatures import sign
from mock_gateway.store import ChargeStore

logger = logging.getLogger(__name__)


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    webhook_secret: SecretStr
    webhook_url: HttpUrl = "http://api:8000/webhooks/payment"
    gateway_db_path: Path = Path("gateway-data/charges.sqlite3")
    mode: Literal["success", "fail", "duplicate", "stale"] = Field(
        default="success", validation_alias=AliasChoices("MODE", "GATEWAY_MODE", "mode"),
    )
    gateway_callback_delay_seconds: float = Field(default=2, ge=0)
    gateway_stale_delay_seconds: float = Field(default=5, ge=0)


class ChargeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_id: UUID
    amount_paise: int = Field(strict=True, gt=0, le=MAX_BIGINT)


async def deliver_callbacks(store: ChargeStore, settings: GatewaySettings) -> None:
    async with httpx.AsyncClient(timeout=5) as client:
        while True:
            for charge in await run_in_threadpool(store.due):
                raw = json.dumps({
                    "event_id": charge["event_id"], "payment_id": charge["payment_id"],
                    "gateway_ref": charge["gateway_ref"], "amount_paise": charge["amount_paise"],
                    "type": "payment.failed" if charge["mode"] == "fail" else "payment.succeeded",
                }, separators=(",", ":")).encode()
                try:
                    for _ in range(2 if charge["mode"] == "duplicate" else 1):
                        timestamp = str(int(time.time()))
                        response = await client.post(str(settings.webhook_url), content=raw, headers={
                            "Content-Type": "application/json", "X-Timestamp": timestamp,
                            "X-Signature": sign(raw, timestamp, settings.webhook_secret.get_secret_value()),
                        })
                        response.raise_for_status()
                    await run_in_threadpool(store.delivered, charge["payment_id"])
                except httpx.HTTPError:
                    logger.warning("Callback delivery failed; retained for retry: %s", charge["payment_id"])
                    await run_in_threadpool(store.retry, charge["payment_id"])
            await asyncio.sleep(0.1)


def create_gateway_app(settings: GatewaySettings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        configured = settings or GatewaySettings()
        store = ChargeStore(configured.gateway_db_path)
        await run_in_threadpool(store.initialize)
        application.state.settings, application.state.store = configured, store
        worker = asyncio.create_task(deliver_callbacks(store, configured))
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    application = FastAPI(title="Mock payment gateway", lifespan=lifespan, responses={422: {"model": ErrorResponse}})
    register_error_handlers(application)

    @application.get("/health")
    def health():
        return {"status": "ok"}

    @application.post("/charges")
    def charge(payload: ChargeRequest, idempotency_key: IdempotencyHeader):
        if idempotency_key != str(payload.payment_id):
            raise ServiceError("VALIDATION_ERROR", "Gateway key must equal payment_id", 422)
        configured = application.state.settings
        delay = configured.gateway_stale_delay_seconds if configured.mode == "stale" else configured.gateway_callback_delay_seconds
        row = application.state.store.create(payload.payment_id, payload.amount_paise, configured.mode, delay)
        return {"gateway_ref": row["gateway_ref"]}

    return application


app = create_gateway_app()
