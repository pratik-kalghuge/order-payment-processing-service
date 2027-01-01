"""The API and mock gateway share this signed raw-body wire format."""

import hashlib
import hmac
import re
import time

from app.errors import ServiceError


def sign(raw: bytes, timestamp: str, secret: str) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()


def verify(raw: bytes, timestamp: str | None, signature: str | None, secret: str) -> None:
    valid = False
    if timestamp and re.fullmatch(r"[0-9]{1,12}", timestamp) and signature and re.fullmatch(r"[0-9a-fA-F]{64}", signature):
        valid = abs(time.time() - int(timestamp)) <= 300 and hmac.compare_digest(
            sign(raw, timestamp, secret), signature.lower(),
        )
    if not valid:
        raise ServiceError("INVALID_SIGNATURE", "Invalid or expired webhook signature", 401)
