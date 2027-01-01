from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import Database
from app.config import Settings, get_settings
from app.schemas import ErrorResponse, PaymentWebhook
from app.services import signatures, webhooks

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/payment", responses={401: {"model": ErrorResponse}})
async def payment_webhook(
    request: Request, db: Database, settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, str]:
    raw = await request.body()
    signatures.verify(raw, request.headers.get("X-Timestamp"), request.headers.get("X-Signature"),
        settings.webhook_secret.get_secret_value())
    try:
        event = PaymentWebhook.model_validate_json(raw)
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise RequestValidationError(errors) from exc
    await run_in_threadpool(webhooks.process_event, db, event)
    return {"status": "ok"}
