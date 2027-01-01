"""FastAPI entry point, routes, and shared error handlers."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel

from app.api import orders, payments, products, webhooks
from app.config import get_settings
from app.db import get_engine
from app.errors import register_error_handlers
from app.schemas import ErrorResponse


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    get_settings()  # Fail early for invalid settings; liveness needs no DB query.
    yield
    if get_engine.cache_info().currsize:
        get_engine().dispose()


class HealthResponse(BaseModel):
    status: str


def create_app() -> FastAPI:
    application = FastAPI(
        title="Order and Payment Processing Service",
        version="0.5.0",
        description=(
            "Products and order reservations. X-Customer-Id is a demo identity header, "
            "not real authentication. Order creation requires Idempotency-Key for safe retries."
        ),
        lifespan=lifespan,
        responses={422: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
    )
    register_error_handlers(application)
    application.include_router(products.router)
    application.include_router(orders.router)
    application.include_router(payments.router)
    application.include_router(webhooks.router)

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        """Process liveness; does not claim database or broker readiness."""
        return HealthResponse(status="ok")

    return application


app = create_app()
