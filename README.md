# Order and Payment Processing Service

A backend for creating orders, reserving inventory, taking mock payments, and delivering business events safely under retries and concurrent requests.

**Stack:** Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2 · PostgreSQL 16 · Alembic · HTTPX · pytest · Docker Compose.

This project demonstrates PostgreSQL row locking, transaction boundaries, idempotent APIs, recovery across network failures, and signed callback handling. Its 155-test suite includes coordinated database races and real HTTP API/gateway scenarios.

```mermaid
flowchart LR
    Client -->|Orders and payments| API[FastAPI service]
    API --> DB[(PostgreSQL: orders, inventory, payments, outbox)]
    API -->|Idempotent charge| Gateway[Mock payment gateway]
    Gateway -->|Signed callback| API
    Gateway --> Store[(Persistent charge and callback store)]
```

**Implemented:** order reservations, retry-safe creation, payment recovery, cancellation, and signed/deduplicated callbacks. **Planned:** Celery event delivery, a mock consumer, scheduled expiry, and final project handover (Phases 6–7). Business events are currently recorded in the outbox for later delivery.

**Current milestone: Phase 5 complete; 155 tests passed.** Products, idempotent orders/payments, cancellation, and signed callbacks are implemented. Interactive documentation is available at `/docs`. Order creation and payment initiation require `Idempotency-Key`.

## Included in Phase 5

- Order state transitions enforced while holding the order row lock.
- `POST /orders/{id}/cancel` releases an unpaid reservation once.
- `POST /orders/{id}/pay` creates one durable payment attempt and recovers it after timeout or interruption.
- `POST /webhooks/payment` checks raw-body HMAC signatures and timestamps before payload parsing, then deduplicates callbacks transactionally.
- Payment success consumes reserved stock; failure releases it. Existing-order mutations lock the order before sorted inventory rows.
- Late successful payments preserve cancelled/expired/failed orders and emit one `payment.needs_refund` event per payment.
- A durable mock gateway supports success, fail, duplicate, and delayed stale callbacks, including callback recovery after restart.
- Migration `0003_payment_refund_tracking` adds `payments.refund_required` to prevent repeated refund-needed events across different callback IDs.

The gateway is a simulator and no real money moves. Refund-needed events record work for attention; refund execution is outside scope. Outbox delivery and automatic expiry workers arrive in Phase 6.

## Included in Phase 4

- Required nonblank `Idempotency-Key` for order creation, scoped by customer and endpoint.
- Canonical request hashing with the concrete path; matching retries replay the saved status code and JSON body.
- One transaction for the key claim, stock reservation, order, items, event, and saved response.
- `IDEMPOTENCY_KEY_REUSED` with HTTP 422 for a different valid request using a completed key.
- Failed transactions roll back the key too, allowing a corrected retry. Errors are not cached.
- Ten concurrent duplicates create one order/reservation/event; concurrent changed requests and waiting retries after rollback are also tested.

Keys are persisted in PostgreSQL, so replay works across application instances. Completed keys currently have no expiry or cleanup job. Use a new key for each intended new order and reuse that key for retries.

## Included in Phase 3

- Seven PostgreSQL concurrency and transaction regression cases with coordinated request starts, observed lock waits, and finite timeouts.
- Twenty requests contending for five units produce exactly five successful orders, fifteen stock errors, zero available units, and five reserved units.
- Opposite two-item request ordering completes under both limited and sufficient stock; a separate lock probe verifies ascending product lock order.
- A failed transaction releases stock and locks for a waiting buyer, leaving no failed order or event behind.
- A fix refreshes cached inventory from the locked database row when a SQLAlchemy session is reused across transactions.
- A transaction review confirms that the order service owns commits/rollbacks and request dependencies close sessions.

The test harness verifies distinct PostgreSQL backend PIDs for all 20 contenders, then inspects committed stock, line items, order totals, events, and lock release. These checks cover the tested schedules; they are not a proof against every possible deadlock.

## Included in Phase 2

- `GET /products`: public catalog with current prices, available stock, and reserved stock.
- `POST /orders`: validated requests, stored-price totals, sorted inventory row locks, and atomic stock reservation.
- `GET /orders/{id}`: owner-only lookup with line-item price snapshots.
- One transaction for inventory, the order, its line items, and a pending `order.created` outbox event.
- A shared error envelope for request validation, business errors, router errors, and unexpected failures.

Outbox delivery and automatic expiry workers arrive in Phase 6.

## Included in Phase 1

- Python 3.12, FastAPI, Pydantic settings, synchronous SQLAlchemy 2.0, and psycopg 3.
- Eight PostgreSQL tables with foreign keys, unique constraints, check constraints, and query indexes.
- Alembic schema and demo-seed migrations; five sample products with inventory.
- Docker Compose services for PostgreSQL 16, Redis 7, a one-shot migration runner, and the API.
- A separate PostgreSQL test service with temporary schemas for migration and constraint tests.
- Exact pins for the direct Python dependencies in `requirements.txt`.

## Start with Docker Compose

Prerequisites: Docker Desktop running with Linux containers and Docker Compose available. Run commands from this project folder.

Clone the repository for a fresh setup:

```powershell
git clone https://github.com/pratik-kalghuge/order-payment-processing-service.git
Set-Location order-payment-processing-service
```

PowerShell:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up --build -d
docker compose ps -a
Invoke-RestMethod http://localhost:8000/health
```

Expected health response:

```json
{"status":"ok"}
```

Open [Swagger UI](http://localhost:8000/docs). `/health` is process liveness and deliberately does not query PostgreSQL or Redis.

Compose waits for the database health check, runs `alembic upgrade head` once, then starts the API after migrations complete and Redis is healthy. The mock gateway starts once the API is healthy. The migration container exiting with code 0 is expected. Redis is provisioned for Celery in Phase 6; no Celery worker is started yet.

The default API port is 8000. PostgreSQL is exposed on loopback port 5432. If a port is occupied, set `API_PORT` or `POSTGRES_PORT` in `.env`; the internal database address remains `db:5432`. The demo database credentials are `app` / `app`, database `orders`. API and gateway must share `WEBHOOK_SECRET` from the untracked `.env`. Fresh copies should replace the example placeholder. `.env` is excluded from Git and Docker build context.

**This working copy uses PostgreSQL host port 55432 and test port 55433**, configured in its local `.env`, because another project owns port 5432. The API is running on port 8000. Use these alternate database ports in the optional host commands below; fresh copies default to 5432 and 5433.

Useful commands:

```powershell
docker compose logs api migrate
docker compose exec db psql -U app -d orders -c "SELECT p.sku, p.price_paise, i.available, i.reserved FROM products p JOIN inventory i ON i.product_id = p.id ORDER BY p.id;"
docker compose run --rm migrate
docker compose down
```

`docker compose down` preserves the named development database and gateway volumes. Seed migrations do not reset inventory when startup or migration upgrade is repeated.

## Run the tests

Run the full suite against the separate PostgreSQL test service:

```powershell
docker compose --profile test run --build --rm tests
```

This starts `test-db` with an in-memory data directory and database `orders_test`. Each database test creates a unique schema, applies the real migrations, and removes only that schema afterward. No test truncates application tables, drops a database, or touches the development volume. The Compose test command fails if database configuration is missing or PostgreSQL is unreachable.

Coverage includes the foundation checks, product/order flows, concurrency, strict validation, ownership, price snapshots, and atomic rollback. Idempotency checks cover canonical JSON, customer/endpoint isolation, replay across app instances and later business changes, concurrent duplicates, changed requests, and failures after saving the response. A failed transaction leaves no key, order, line item, event, or stock change.

Payment tests additionally cover durable unfinished claims, lost gateway responses, app interruption, early callbacks, invalid signatures/payloads, duplicate/out-of-order callbacks, amount/reference mismatches, late-success refunds, and cancellation races. Five tests run real HTTP between API and gateway Uvicorn servers using isolated PostgreSQL schemas and temporary gateway files, including all four modes and restart recovery.

To run the concurrency checks, including duplicate requests:

```powershell
docker compose --profile test run --build --rm tests python -m pytest tests/concurrency -v
```

To run the focused hashing/header and sequential idempotency checks:

```powershell
docker compose --profile test run --build --rm tests python -m pytest tests/unit/test_idempotency.py tests/integration/test_idempotency_api.py -v
```

To run the focused payment, signature, and real HTTP gateway checks:

```powershell
docker compose --profile test run --build --rm tests python -m pytest tests/unit/test_payments.py tests/integration/test_payments_api.py tests/integration/test_gateway_http.py -v
```

Concurrency tests reserve up to 24 connections in their own test engine so 20 requests, a controlling transaction, and an observer can overlap. They bound pool acquisition to 3 seconds, connection establishment to 5 seconds, lock waits to 15 seconds, SQL statements to 20 seconds, and request joining to 25 seconds. Readiness checks have an 8-second deadline. These settings apply to the test engine; the development API pool is unchanged.

## Try the order API

Run these commands in PowerShell while the API is running:

```powershell
Invoke-RestMethod http://localhost:8000/products
$customerHeaders = @{ 'X-Customer-Id' = 'demo-customer' }
$createHeaders = @{ 'X-Customer-Id' = 'demo-customer'; 'Idempotency-Key' = [guid]::NewGuid().ToString() }
$orderBody = '{"items":[{"product_id":2,"quantity":2}]}'
$order = Invoke-RestMethod -Method Post -Uri http://localhost:8000/orders -Headers $createHeaders -ContentType 'application/json' -Body $orderBody
$order
$replay = Invoke-RestMethod -Method Post -Uri http://localhost:8000/orders -Headers $createHeaders -ContentType 'application/json' -Body $orderBody
$replay.id -eq $order.id
Invoke-RestMethod -Uri "http://localhost:8000/orders/$($order.id)" -Headers $customerHeaders
```

The second create call replays the original HTTP 201 response without reserving more stock. Generate the key once per intended order, keep it with the request, and reuse it after a timeout or lost response. Changing the body while retaining that completed key returns HTTP 422. JSON whitespace and object property ordering are ignored during hashing; array ordering is preserved, so reordering items is a changed request. Keys are case-sensitive. Missing, empty, and whitespace-only keys fail validation.

The key scope is `(customer_id, endpoint, key)`, where the current endpoint is `POST /orders`. A different customer or endpoint can use the same key independently. A different key creates a new order. The saved create response remains the original response even when catalog prices, available stock, or order status later change; use order lookup for current status.

With unchanged demo prices, two mice cost `99800` paise. Creation returns HTTP 201 with `id`, `status` (`PENDING_PAYMENT`), `total_paise`, and a timezone-aware `expires_at`. Lookup also returns `customer_id`, `created_at`, and sorted line items containing `product_id`, `quantity`, and `unit_price_paise`. Future catalog price changes do not change these snapshots.

All customer order endpoints require a nonblank `X-Customer-Id`. Whitespace around the header is trimmed. Products and health are public. A missing order and another customer's order both return `ORDER_NOT_FOUND` with HTTP 404. The demo caller header is not real authentication.

## Start a mock payment

After creating `$order` in the example above, start payment with its own key:

```powershell
$paymentHeaders = @{ 'X-Customer-Id' = 'demo-customer'; 'Idempotency-Key' = [guid]::NewGuid().ToString() }
$payment = Invoke-RestMethod -Method Post -Uri "http://localhost:8000/orders/$($order.id)/pay" -Headers $paymentHeaders
$payment
Start-Sleep -Seconds 3
Invoke-RestMethod -Uri "http://localhost:8000/orders/$($order.id)" -Headers $customerHeaders
```

Payment initiation returns HTTP 200 with `payment_id`, `order_id`, `gateway_ref`, `amount_paise`, and a payment-status snapshot. The default gateway sends a signed success callback after about two seconds; order lookup then reports `PAID`. A callback can arrive before initiation finishes, so the initial payment response can already show `SUCCEEDED` or `FAILED`. Retry the initiation call using the same payment key after a lost response. A completed key replays its original response; use GET for the latest order status.

The pay body may be omitted or `{}`; unknown fields are rejected. Caller ownership is required. Starting a new payment for a nonpending or overdue order is rejected. Each order has one payment attempt; after failure, create a new order. Once a gateway reference exists, a different start key returns `PAYMENT_ALREADY_STARTED`.

Cancellation uses `POST /orders/{id}/cancel` with `X-Customer-Id` and no idempotency key. It returns the order in `CANCELLED` state and releases its stock. Repeating cancellation or cancelling a paid order returns `INVALID_STATE` (409). An in-flight charge can finish after cancellation; its successful callback records `payment.needs_refund` and preserves the released inventory.

### Payment recovery contract

1. Lock the order, create/reuse its single payment, and commit the request hash/key with an unfinished response.
2. Release database locks and call the gateway using the payment ID as its idempotency key. HTTPX has 5-second connect/read/write/pool timeouts.
3. Lock the order again, preserve callback-updated payment state, save the reference, and complete the replayable response.

Unlike failed order creation, an interrupted payment keeps its claim and payment ID because a charge may already exist outside the database. Retry the same key. Before a reference is known, concurrent keys can recover the same attempt; the gateway deduplicates them by payment ID. After a reference is recorded, another key is rejected. A matching unfinished claim may finish after the order becomes terminal; a late successful charge is handled by the refund-needed path.

### Gateway modes and persistence

Set `GATEWAY_MODE=success|fail|duplicate|stale` in `.env`, then apply it with `docker compose up -d gateway`. The new mode applies to newly created charges; existing charges retain their original mode and event ID.

| Mode | Callback behavior |
| --- | --- |
| `success` | One signed success callback |
| `fail` | One signed failure callback |
| `duplicate` | Sends the same signed success event twice |
| `stale` | Delays a valid success callback, giving time to cancel the order first |

`GATEWAY_CALLBACK_DELAY_SECONDS` defaults to 2; `GATEWAY_STALE_DELAY_SECONDS` defaults to 5. To exercise a late success, use stale mode and cancel promptly after starting payment. Old-signature rejection is a separate timestamp check.

The gateway runs internally at `http://gateway:9000` with no published host port. It persists charges and pending callbacks in its own SQLite file at `/data/charges.sqlite3`, backed by the named `gateway_data` volume. PostgreSQL remains the source of truth for all business data and locking tests. Gateway restarts reuse charges and resume pending callback delivery. Failed delivery retries with the same event ID and a fresh signature. Preserving that volume is part of its deduplication guarantee; the simulator is intended for one gateway service instance.

### Callback policy

`X-Timestamp` is Unix seconds. `X-Signature` is HMAC-SHA256 of `timestamp + '.' + raw_body`. Missing, malformed, incorrect, or more-than-five-minute-old/future signatures return 401 before parsing. Signed invalid payloads return the shared 422 envelope. The async route passes validated database work to the thread pool.

Unknown payment IDs and amount/reference mismatches are retained in `webhook_events`, logged, and acknowledged with HTTP 200 without business changes. Repeated event IDs are acknowledged without processing again. A signed early callback may establish an unassigned gateway reference, provided it is not owned by another payment. Subsequent references must match.

Success after cancellation, expiry, or payment failure sets the payment to `SUCCEEDED` with `refund_required=true` and emits one `payment.needs_refund`, even across different callback IDs. Failure after success leaves the paid order unchanged. A callback for an overdue pending order expires it and releases stock before handling the event. The scheduled expiry sweep remains Phase 6 work, so abandoned orders without callbacks are not yet expired automatically.

Order input requires at least one item, positive integer product IDs, integer quantities from 1 through 100, and no repeated products. Unknown fields, including caller-supplied prices/totals, are rejected. Boolean, string, and fractional quantities are rejected rather than converted. `ORDER_TTL_MINUTES` defaults to 15.

All API errors use this envelope:

```json
{"error":{"code":"INSUFFICIENT_STOCK","message":"Not enough stock for this order","details":{"items":[{"product_id":2,"requested":51,"available":50}]}}}
```

| Error code | HTTP | Meaning |
| --- | --- | --- |
| `VALIDATION_ERROR` | 422 | Invalid body, header, path value, or unsupported order total |
| `PRODUCT_NOT_FOUND` | 404 | A requested product or its inventory record is missing |
| `ORDER_NOT_FOUND` | 404 | Order absent or outside the caller's ownership |
| `INSUFFICIENT_STOCK` | 409 | At least one requested quantity exceeds available stock |
| `IDEMPOTENCY_KEY_REUSED` | 422 | A completed key was reused with a different valid request |
| `INVALID_STATE` | 409 | Order cannot make the requested transition or begin a new payment |
| `PAYMENT_ALREADY_STARTED` | 409 | Another key attempted to start a payment after its reference was recorded |
| `INVALID_SIGNATURE` | 401 | Missing, invalid, or out-of-window callback signature |
| `GATEWAY_TIMEOUT` | 504 | Gateway response timed out; retry the same payment key |
| `GATEWAY_UNAVAILABLE` | 502 | Gateway response/connection failed; retry the same payment key |
| `NOT_FOUND` / `METHOD_NOT_ALLOWED` | 404 / 405 | Router-level errors |
| `INTERNAL_SERVER_ERROR` | 500 | Unexpected failure; internal details stay out of the response |

Validation details contain an `errors` list with locations, messages, and error types. Errors do not echo the original request body. Error schemas are also shown in Swagger UI.

## Optional: run Python on the host

Use Python 3.12. A `.venv` is already created in this working copy; for a fresh copy, create and install it as follows:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up -d db redis
$env:DATABASE_URL = 'postgresql+psycopg://app:app@localhost:5432/orders'
$env:REDIS_URL = 'redis://localhost:6379/0'
$env:GATEWAY_URL = 'http://localhost:9000'
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Wait until `docker compose ps` reports a healthy database before running host migrations. If you changed `POSTGRES_PORT`, use that host port in `DATABASE_URL` too. Do not run host Uvicorn on port 8000 while the API container already occupies it.

For host-run payments, start the gateway in a second terminal from the same folder so both processes read the same `.env` secret:

```powershell
$env:WEBHOOK_URL = 'http://localhost:8000/webhooks/payment'
.\.venv\Scripts\python.exe -m uvicorn mock_gateway.main:app --port 9000
```

In another PowerShell session, unit-only checks need no database or running Docker engine:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit
```

For the full host test suite:

```powershell
docker compose --profile test up -d --wait test-db
$env:TEST_DATABASE_URL = 'postgresql+psycopg://test:test@localhost:5433/orders_test'
$env:REQUIRE_DATABASE_TESTS = '1'
.\.venv\Scripts\python.exe -m pytest
```

Use the configured `TEST_POSTGRES_PORT` if it differs from 5433. Tests refuse a database name that does not end in `_test` or a test URL with the same host/port/database as the application URL. Without `TEST_DATABASE_URL`, a host pytest run skips database tests explicitly; use `REQUIRE_DATABASE_TESTS=1` to require them.

## Schema and demo data

Tables: `products`, `inventory`, `orders`, `order_items`, `payments`, `idempotency_keys`, `webhook_events`, and `outbox`. Prices and totals are integer paise. Timestamps are timezone-aware, and the application uses PostgreSQL `READ COMMITTED` isolation.

| SKU | Price (paise) | Initial available stock |
| --- | --- | --- |
| DEMO-KEYBOARD | 249900 | 20 |
| DEMO-MOUSE | 49900 | 50 |
| DEMO-HEADPHONES | 149900 | 15 |
| DEMO-CABLE | 29900 | 100 |
| DEMO-STAND | 99900 | 10 |

Migrations, rather than `metadata.create_all()`, own schema changes. Request-scoped sessions close and roll back unfinished work; the order creation service owns its transaction and commit. Its locking inventory query uses `populate_existing=True` to refresh retained ORM objects before checking quantities. The schema additionally enforces positive order/payment/item amounts and valid outbox statuses/attempt counts. Phase 5 adds `payments.refund_required` through migration `0003_payment_refund_tracking`; existing rows default to false. Payment recovery uses the existing idempotency table's unfinished response fields.

## Project documents and remaining phases

- [Implementation plan](PROJECT_PLAN.md): phase tasks and acceptance gates.
- [Architecture](docs/ARCHITECTURE.md): transaction, locking, payment recovery, and event-delivery rules.
- [Phase 1 verification record](docs/PHASE_1_VERIFICATION.md): checks performed and any environment limits.
- [Phase 2 verification record](docs/PHASE_2_VERIFICATION.md): order API acceptance results.
- [Phase 3 verification record](docs/PHASE_3_VERIFICATION.md): concurrency results and the stale inventory fix.
- [Phase 4 verification record](docs/PHASE_4_VERIFICATION.md): request replay, isolation, and duplicate-request results.
- [Phase 5 verification record](docs/PHASE_5_VERIFICATION.md): payment recovery, callback policies, gateway persistence, and race results.
- [Original supplied guide](docs/order-payment-service.md): unchanged requirements.

| Phase | Result | Status |
| --- | --- | --- |
| 0 | Planning and folder scaffold | Complete |
| 1 | Infrastructure, settings, schema, seeds, health endpoint, test fixtures | Complete; 27 tests passed |
| 2 | Order and product routes, validation, consistent errors | Complete; 62 tests at this milestone |
| 3 | Inventory concurrency verification | Complete; 69 tests at this milestone |
| 4 | Order idempotency | Complete; 88 tests at this milestone |
| 5 | Payments, gateway, callbacks, cancellation | Complete; full suite now 155 tests |
| 6 | Outbox delivery, consumer, expiry | Not started |
| 7 | Full-flow verification and operational handover | Not started |

The `X-Customer-Id` header is a demo caller identifier, **not real authentication**. Real payments, signup, a frontend, and actual refund execution remain outside the first version. Phase 6, outbox delivery, the mock consumer, and automatic order expiry, is the next implementation milestone.
