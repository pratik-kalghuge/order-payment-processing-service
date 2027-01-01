# Phase 2 verification

**Status: complete.** The complete suite passes 62 tests: 18 foundation database tests, 33 order API integration tests, and 11 unit tests. The tested image is running locally, and live route checks also passed.

## Implemented

- Public `GET /products` with prices and current available/reserved stock.
- `POST /orders` with required demo caller identity and strict validated line items.
- `GET /orders/{id}` restricted to the caller, with stored line-item prices.
- Ascending inventory row locks, all-item stock validation, and atomic reservation.
- One transaction for order creation, line items, stock movement, and an `order.created` outbox event.
- Shared JSON errors, including FastAPI validation and router errors.
- UTC expiry using the configured TTL, with the default of 15 minutes.
- Updated API schemas and runnable PowerShell examples in the README.

No schema changes or dependency upgrades were needed.

## Automated verification

Commands executed:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit
docker compose --profile test run --build --rm tests
```

Results: **11 unit tests passed on Windows Python 3.12; all 62 tests passed in the Linux Python 3.12 image against PostgreSQL 16**, with no skipped tests or warnings.

Order API acceptance checks cover:

- A multi-item order returns HTTP 201, the correct integer total, pending state, and configured expiry.
- The committed order can be retrieved by its owner; stock and the outbox payload match its line items.
- The maximum allowed quantity can reserve all remaining stock.
- Catalog price changes leave existing order totals and unit prices unchanged.
- Insufficient stock or a missing product in a multi-item request leaves no order, items, event, or stock change.
- An injected failure after flushing the outbox insert rolls back all writes. A subsequent valid request succeeds.
- An order total beyond PostgreSQL's supported integer range returns 422 and rolls back.
- A different customer receives the same 404 envelope as a missing order.
- Empty items, duplicate products, unknown fields, malformed JSON, invalid IDs, invalid quantities, and missing/blank caller headers use the standard validation envelope.
- Boolean, fractional, and string quantities are rejected.
- Router errors retain the envelope and the HTTP `Allow` header; Swagger documents the shared validation error schema.

Every database test uses a generated schema in the separate `orders_test` database. Development data is not reset or used for test order creation.

## Live runtime checks

- `docker compose up -d --no-build` restarted the API using the tested image; the migration runner exited with code 0.
- `/health`, `/products`, `/docs`, and `/openapi.json` all returned HTTP 200.
- OpenAPI reports version `0.2.0` and documents `/health`, `/products`, `/orders`, and `/orders/{order_id}`.
- A live invalid create request returned 422 with `VALIDATION_ERROR`; a missing-order lookup returned 404 with `ORDER_NOT_FOUND`.
- The development database still contains zero orders/events and the original 195 available units with zero reserved. Successful creation tests ran only in isolated test schemas.
- API, PostgreSQL, and Redis are healthy and left running. The disposable test database is stopped after verification.

The API remains on port 8000, with development PostgreSQL on 55432 and test PostgreSQL on 55433 when running.

## Phase boundary

Sorted row locking is implemented now, while coordinated concurrency stress scenarios belong to Phase 3. Request idempotency is added in Phase 4. Payment/cancellation flows and background delivery/expiry remain in Phases 5 and 6. Outbox events currently remain pending, and repeated successful create requests make separate orders.
