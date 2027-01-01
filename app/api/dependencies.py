from typing import Annotated

from fastapi import Depends, Header
from pydantic import AfterValidator, StringConstraints
from sqlalchemy.orm import Session

from app.db import get_db

CustomerId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Database = Annotated[Session, Depends(get_db)]


def get_customer_id(
    customer_id: Annotated[CustomerId, Header(alias="X-Customer-Id")],
) -> str:
    """Demonstration caller identity; this header is not real authentication."""
    return customer_id


Customer = Annotated[str, Depends(get_customer_id)]


def reject_blank_key(value: str) -> str:
    if not value.strip():
        raise ValueError("Idempotency-Key must not be blank")
    return value


IdempotencyHeader = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, description="Reuse for retries of the same order request."),
    AfterValidator(reject_blank_key),
]
