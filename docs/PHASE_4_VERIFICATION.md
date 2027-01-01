# Phase 4 verification

**Status: complete.** All 88 tests passed against PostgreSQL 16, with no skipped tests or warnings. The tested image is running locally, and live rollout checks passed.

## Implemented

- Required nonblank `Idempotency-Key` on `POST /orders`.
- Customer/endpoint/key scope using the existing composite primary key.
- SHA-256 fingerprints of canonical JSON containing the validated request and concrete path.
- Transactional claims using PostgreSQL `ON CONFLICT DO NOTHING`, followed by response replay for an existing matching request.
- Original status and JSON response saved atomically with inventory, order, line items, and outbox changes.
- HTTP 422 `IDEMPOTENCY_KEY_REUSED` for a changed valid request using a completed key.
- Rollback of failed claims, so errors do not consume a key or cache an error response.
- Application version `0.4.0`; updated Swagger requirements and PowerShell examples.

No dependency changes or database migrations were needed. The idempotency table was created in Phase 1.

## Verification executed

```powershell
docker compose --profile test run --build --rm tests
```

**88 passed:** ten concurrency/transaction tests, eighteen foundation database tests, twelve idempotency API tests, thirty-three existing order API tests, and fifteen unit tests. This adds nineteen tests to the Phase 3 suite and updates existing requests to supply the now-required header.

## Acceptance evidence

| Scenario | Observed result |
| --- | --- |
| Ten identical concurrent requests with one customer/key | Ten HTTP 201 responses with identical JSON; one order, one reservation, one event, and one completed key |
| Concurrent requests with the same key and different quantities | One HTTP 201 and one HTTP 422 `IDEMPOTENCY_KEY_REUSED`; one set of business writes |
| Original request rolls back while a duplicate waits | Original returns generic HTTP 500; waiting duplicate claims the rolled-back key and succeeds once |
| Same request after a new application instance starts | Original stored response is replayed from PostgreSQL |
| Catalog price, stock, and order state changed after creation | Replay preserves original response; GET returns current order state |
| JSON object property order or whitespace changes | Original response is replayed; no new writes |
| Quantity or array order changes with the same completed key | HTTP 422; the original saved response and business data remain intact |
| Same key for another customer or endpoint | Independent claim; no cross-customer response replay |
| Identical body with a different key | New order and reservation |
| Missing, empty, or whitespace-only key | Standard HTTP 422 validation envelope; no writes |
| Business failure followed by a corrected request with the same key | Failed claim disappears; corrected request succeeds |
| Failure after saving the response but before commit | Key and all business writes roll back; corrected retry succeeds |

The concurrent tests use independent physical connections and observed PostgreSQL lock waits before releasing the controlling transaction. They preserve the Phase 3 finite connection, lock, statement, and task-join limits. Every database test uses a generated schema in the separate `orders_test` database; successful create tests do not write development orders.

## Request contract

Generate a new key once per intended order and reuse it for matching retries. Key values are case-sensitive. Completed keys are retained without an expiry job. Validated JSON object key order and whitespace do not affect the fingerprint; array order does. The concrete request path is part of the fingerprint, and the stored endpoint includes the HTTP method and path.

GET order lookup, product listing, and health do not require an idempotency key. The existing demo `X-Customer-Id` header remains required for order ownership and is not real authentication.

## Live runtime

- `docker compose up -d --no-build` restarted the API with the tested image. The migration runner completed with exit code 0.
- `/health`, `/products`, `/docs`, and `/openapi.json` returned HTTP 200.
- OpenAPI reports version `0.4.0` and marks `Idempotency-Key` as required for order creation.
- A live request without a key returned the standard 422 validation envelope.
- A live keyed request for a missing product returned 404 and rolled back its key claim.
- Development PostgreSQL still contains zero orders, events, and idempotency records, with the original 195 available units and zero reserved units.
- Post-test inspection found zero generated test schemas and zero other connections to `orders_test`.
- API, development PostgreSQL, and Redis are healthy and left running. The disposable test database is stopped.

The API remains on port 8000, development PostgreSQL on 55432, and the disposable test database on 55433 while running.

## Next milestone

Phase 5: the state machine, cancellation, payments, mock gateway, and signed webhooks. Payment initiation crosses a network boundary and needs durable recovery across multiple transactions; it cannot simply wrap a gateway call in this database-only transaction helper. Outbox delivery and automatic order expiry remain in Phase 6.
