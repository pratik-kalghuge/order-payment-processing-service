# Phase 1 verification

**Status: complete.** The foundation builds, starts, and passes its acceptance checks. Product/order APIs and payment processing have not been implemented yet.

## Implemented

- API entry point and liveness endpoint.
- Environment-based, typed settings and lazy synchronous database sessions.
- Eight mapped tables and initial Alembic schema migration.
- Separate demo-data migration with five products and inventory.
- Dockerfile and Compose startup ordered through a one-shot migration service.
- Isolated PostgreSQL test service and temporary-schema fixtures.
- Unit and PostgreSQL tests for the Phase 1 acceptance gate.

## Verification results

- Python 3.12 virtual environment created; all 10 direct dependency versions are pinned in `requirements.txt` and installed successfully on Windows and Linux.
- `python -m pip check` passed in the host environment and built container.
- `alembic upgrade head --sql` generated both migrations successfully without a database connection.
- `docker compose config --quiet` validated the final Compose configuration.
- `docker compose up --build -d` built the image and started PostgreSQL 16, Redis 7, and the API using a new project database volume. The migration runner completed both revisions and exited with code 0 before API startup.
- `docker compose --profile test run --build --rm tests` passed **27 tests: 18 PostgreSQL integration tests and 9 unit tests**, with no skipped tests or warnings.
- Live `GET http://localhost:8000/health` returned HTTP 200 and `{"status":"ok"}`.
- Live `GET http://localhost:8000/docs` returned HTTP 200. OpenAPI lists `/health` as the only implemented application endpoint.
- Development PostgreSQL reports revision `0002_seed_demo_products`, five products, 195 available units, and zero reserved units after testing.

## Database checks covered

- All eight models agree with the migrated schema, and database sessions use `READ COMMITTED`.
- Repeating Alembic upgrade does not duplicate products or reset modified stock.
- Downgrade to base and upgrade back to head work on a disposable test schema.
- PostgreSQL rejects negative inventory, duplicate SKUs, invalid order/payment/outbox statuses, multiple payments for one order, duplicate gateway references, invalid foreign keys, nonpositive quantities, and nonpositive product prices.
- JSON payloads, server defaults, and timezone-aware timestamps round-trip correctly.
- Closing an unfinished request session rolls back its changes.
- Test configuration rejects non-test database names and the application's database target. Each integration test creates and drops only its own generated schema in `orders_test`.
- Liveness works with an unreachable database, and configuration rejects invalid TTL values, missing secrets, and the wrong PostgreSQL driver.

## Local runtime

The development API, PostgreSQL, and Redis are left running. The migration service is expected to show `Exited (0)`. The optional test database is stopped after verification and can be started again by the documented test command.

| Service | Local address |
| --- | --- |
| API health | http://localhost:8000/health |
| Swagger UI | http://localhost:8000/docs |
| Development PostgreSQL | localhost:55432, database `orders` |
| Test PostgreSQL, when running | localhost:55433, database `orders_test` |

Another project already occupies host port 5432. This project's untracked `.env` sets `POSTGRES_PORT=55432` and `TEST_POSTGRES_PORT=55433`. The internal database URLs still use port 5432. No existing project's containers or volumes were changed.

## Next milestone

Phase 2: product listing, order creation and reservation, owner-only lookup, validation, and consistent API errors. Future concurrency, idempotency, payment, and worker scenarios are not part of this Phase 1 test result.
