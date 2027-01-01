"""Transactional request claims and response replay for database-only use cases.

The caller owns the transaction. Payment initiation will need a separate durable
recovery lifecycle because its gateway call crosses a transaction boundary.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import IdempotencyKey


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]


def request_hash(body: dict[str, Any], path: str) -> str:
    """Canonical object keys/spacing; preserve array order and the concrete path."""
    canonical = json.dumps(
        {"path": path, "body": body}, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def claim_or_replay(
    db: Session, customer_id: str, endpoint: str, key: str, fingerprint: str,
) -> StoredResponse | None:
    claimed = db.execute(
        insert(IdempotencyKey)
        .values(customer_id=customer_id, endpoint=endpoint, key=key, request_hash=fingerprint)
        .on_conflict_do_nothing(index_elements=[
            IdempotencyKey.customer_id, IdempotencyKey.key, IdempotencyKey.endpoint,
        ])
        .returning(IdempotencyKey.key)
    ).first()
    if claimed is not None:
        return None

    # This separate SELECT gets a fresh READ COMMITTED snapshot after a competing
    # INSERT finishes. Read columns directly to avoid stale ORM identity-map data.
    existing = db.execute(select(
        IdempotencyKey.request_hash, IdempotencyKey.response_code, IdempotencyKey.response_body,
    ).where(
        IdempotencyKey.customer_id == customer_id,
        IdempotencyKey.endpoint == endpoint,
        IdempotencyKey.key == key,
    )).one()
    if existing.request_hash != fingerprint:
        raise ServiceError(
            "IDEMPOTENCY_KEY_REUSED", "Idempotency key was already used for a different request", 422,
        )
    if existing.response_code is None or existing.response_body is None:
        # Order creation never commits an unfinished claim. An incomplete record
        # must not be mistaken for permission to repeat business work.
        raise RuntimeError("Committed idempotency record has no completed response")
    return StoredResponse(existing.response_code, existing.response_body)


def save_response(
    db: Session, customer_id: str, endpoint: str, key: str, response: StoredResponse,
) -> None:
    result = db.execute(update(IdempotencyKey).where(
        IdempotencyKey.customer_id == customer_id,
        IdempotencyKey.endpoint == endpoint,
        IdempotencyKey.key == key,
    ).values(response_code=response.status_code, response_body=response.body))
    if result.rowcount != 1:
        raise RuntimeError("Idempotency claim disappeared before response storage")
