"""SQLite belongs only to the mock gateway; business data stays in PostgreSQL."""

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from app.errors import ServiceError


class ChargeStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS charges (
                payment_id TEXT PRIMARY KEY, amount_paise INTEGER NOT NULL CHECK(amount_paise > 0),
                gateway_ref TEXT UNIQUE NOT NULL, event_id TEXT UNIQUE NOT NULL,
                mode TEXT NOT NULL, delivery_at REAL NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
            )""")

    def create(self, payment_id: UUID, amount: int, mode: str, delay: float) -> dict:
        identifier = str(payment_id)
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO charges (payment_id, amount_paise, gateway_ref, event_id, mode, delivery_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(payment_id) DO NOTHING",
                (identifier, amount, f"gw_{payment_id.hex}", f"evt_{payment_id.hex}", mode, time.time() + delay),
            )
            row = dict(connection.execute("SELECT * FROM charges WHERE payment_id = ?", (identifier,)).fetchone())
            if row["amount_paise"] != amount:
                raise ServiceError("IDEMPOTENCY_KEY_REUSED", "Payment ID already has a different amount", 422)
            return row

    def due(self) -> list[dict]:
        with self.connection() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM charges WHERE delivered = 0 AND delivery_at <= ? ORDER BY delivery_at LIMIT 10",
                (time.time(),),
            ).fetchall()]

    def delivered(self, payment_id: str) -> None:
        with self.connection() as connection:
            connection.execute("UPDATE charges SET delivered = 1 WHERE payment_id = ?", (payment_id,))

    def retry(self, payment_id: str) -> None:
        with self.connection() as connection:
            connection.execute("UPDATE charges SET delivery_at = ? WHERE payment_id = ?", (time.time() + 1, payment_id))
