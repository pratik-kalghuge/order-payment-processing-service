# Phase 3 verification

**Status: complete.** All 69 tests passed against PostgreSQL 16, including seven concurrency/transaction cases. The tested image is running locally, and live rollout checks passed.

## Changes

- Added `tests/concurrency/test_inventory_concurrency.py` and the `concurrency` pytest marker.
- Added a test-only engine and HTTP harness with independent connections, coordinated starts, observed PostgreSQL lock waits, and finite deadlines.
- Fixed stale ORM inventory values in reused sessions by adding `populate_existing=True` to the sorted locking read.
- Documented service transaction ownership and session reuse requirements.
- Advanced the application version to `0.3.0`. No routes, schema migrations, dependencies, or production pool limits were added.

## Results

| Scenario | Result |
| --- | --- |
| Twenty one-unit requests for stock of five | Exactly five HTTP 201 responses and fifteen `INSUFFICIENT_STOCK` HTTP 409 responses; final available 0, reserved 5 |
| Twenty opposite-order two-product requests, five units per product | Five complete orders and fifteen stock errors; no partial reservations or deadlock responses |
| Twenty opposite-order two-product requests, twenty units per product | All twenty orders succeed; both products end at available 0, reserved 20 |
| Reversed input while the higher product row is locked | A `NOWAIT` probe confirms the lower product row is held first; the order succeeds once the higher row is released |
| Failure after flushing an order and event, with a waiting buyer | Failed writer returns a generic 500 and rolls back; the waiting buyer succeeds using the released stock; no failed order/event remains |
| Reused session retaining old inventory after another request commits | Regression reproduced before the fix; refreshed locking read rejects the stale reservation and preserves committed stock |
| Reusing a session after a multi-item stock failure | Failed transaction ends cleanly; a subsequent valid order succeeds in the same session |

The first targeted run produced six passing cases and one failing stale-session regression. After the fix, the complete suite produced **69 passed**, with no skipped tests or warnings: seven concurrency/transaction cases, eighteen foundation database tests, thirty-three order API tests, and eleven unit tests.

Commands executed:

```powershell
docker compose --profile test run --build --rm tests python -m pytest tests/concurrency -v
docker compose --profile test run --build --rm tests
```

## How overlap and cleanup are checked

The twenty-request scenarios capture twenty distinct PostgreSQL backend PIDs and wait for PostgreSQL to report lock contention before releasing the controlling transaction. Requests go through the FastAPI ASGI application, including its synchronous thread-pool routes and error handling, with a separate session and physical connection per contender.

After completion, each scenario audits committed order IDs/customers/status, integer totals against line items, stock against reserved quantities, outbox event IDs/counts, and inventory lock release. Failed requests leave no rows or reservations behind. The rollback test also checks that another connection cannot see the failed writer's uncommitted changes.

All operations use a generated schema in the separate `orders_test` database. The root fixture drops only that generated schema after the test. Development data and the named development volume are unchanged.

## Finite limits

| Test mechanism | Limit |
| --- | --- |
| Pool acquisition | 3 seconds |
| Connection establishment | 5 seconds |
| Observing coordinated lock contention | 8 seconds |
| Injected writer synchronization | 5-second arrival wait; 10-second release wait |
| PostgreSQL lock acquisition | 15 seconds per attempt |
| PostgreSQL statement | 20 seconds per statement |
| Joining request tasks | 25 seconds |
| Idle transaction | 30 seconds |

Control locks and injected-writer signals are released in `finally`/context-manager cleanup before joining tasks. Test pool capacity is 24 connections; the development API pool is unchanged. These are bounded scenario checks, not a throughput benchmark or a proof of deadlock freedom for every workload.

## Transaction review

- `create_order` owns the transaction and requires a session without an active transaction.
- Inventory reservation and outbox insertion run inside that transaction and do not commit independently.
- Response validation occurs before commit, so validation failures cannot leave a committed partial order.
- Business errors and unexpected failures unwind the transaction; request dependencies close their sessions.
- Existing-order lookup is read-only. No existing-order mutation endpoint is implemented yet; future mutation flows must lock the order first and then sorted inventory rows.

## Live runtime

- `docker compose up -d --no-build` restarted the API using the tested image. The migration service completed with exit code 0.
- `/health` returned HTTP 200 with `{"status":"ok"}`; `/products` and Swagger UI loaded successfully.
- OpenAPI reports application version `0.3.0`.
- The development database still has zero orders/events, 195 available units, and zero reserved units. Concurrency requests ran only against isolated test schemas.
- Post-test inspection found zero generated test schemas and zero other connections to `orders_test` before shutdown.
- API, development PostgreSQL, and Redis are healthy and left running. The disposable test database is stopped after verification.

API port remains 8000; development PostgreSQL uses 55432. The disposable test database uses 55433 when running.

## Next milestone

Phase 4: transactional request idempotency and response replay. Repeated successful creation calls currently create separate orders. Payment and background worker flows remain in later phases.
