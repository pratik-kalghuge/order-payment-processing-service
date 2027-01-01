# Order and Payment Processing Service

A backend demonstration of correct order reservations, retry-safe mock payments, signed webhooks, and reliable event delivery under concurrent requests and partial failures.

**Stack:** Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2 · PostgreSQL 16 · Redis · Celery · Alembic · HTTPX · pytest · Docker Compose.

**Status:** all seven phases are complete; **179 tests pass**. A clean checkout built and started successfully, and the full-stack smoke flow verified payment, cancellation, scheduled expiry, and delivered events. Payments and gateway behavior are simulated; no real money moves.

## What it demonstrates

- Atomic multi-product reservations with sorted PostgreSQL row locks and integer paise.
- Customer/endpoint-scoped idempotency for order creation, including concurrent duplicates and original-response replay.
- Durable payment recovery across database/network boundaries, without holding order locks during gateway calls.
- Raw-body HMAC verification, duplicate callback handling, state transitions, cancellation, and late-payment refund attention.
- A transactional outbox with stable event IDs, bounded batches, exponential retry, dead-letter state, and at-least-once delivery.
- Beat-driven order expiry that commits each order's state, stock release, and event atomically.
- Real PostgreSQL concurrency tests, Redis-backed Celery execution, real HTTP gateway/consumer tests, and a repeatable smoke script.

```mermaid
flowchart LR
    Client --> API[FastAPI]
    API --> DB[(PostgreSQL)]
    API --> Gateway[Mock payment gateway]
    Gateway -->|Signed callback| API
    Gateway --> ChargeStore[(Persistent mock charges)]
    Beat[Celery beat] --> Redis[(Redis broker)]
    Redis --> Worker[Celery worker]
    Worker --> DB
    Worker -->|Outbox events| Consumer[Deduplicating mock consumer]
```

## Quick start

Prerequisites: Docker Desktop with Linux containers and Docker Compose. In PowerShell:

```powershell
git clone https://github.com/pratik-kalghuge/order-payment-processing-service.git
Set-Location order-payment-processing-service
Copy-Item .env.example .env
docker compose up --build -d --wait
docker compose ps -a
Invoke-RestMethod http://localhost:8000/health
```

Expected health: `{"status":"ok"}`. Open [Swagger UI](http://localhost:8000/docs). The event consumer is available locally at [port 9001](http://localhost:9001/health); the gateway stays internal.

API, database, Redis, gateway, consumer, worker, and beat should be healthy. `migrate` should show `Exited (0)`: it completes before database-using services start. One beat scheduler runs per deployment, and the worker uses two processes.

The example credentials and webhook secret are local-demo values. API and gateway must share the secret in the untracked `.env`; replace the placeholder for any shared deployment. Existing working copies should preserve their `.env` instead of copying over it.

Ports are configurable through `API_PORT`, `POSTGRES_PORT`, `CONSUMER_PORT`, `TEST_POSTGRES_PORT`, and `TEST_REDIS_PORT`. This original working copy uses PostgreSQL 55432/55433; fresh copies default to 5432/5433. Internal service URLs remain unchanged.

## API

| Method | Path | Purpose | Headers |
| --- | --- | --- | --- |
| GET | `/health` | Process liveness | None |
| GET | `/products` | Catalog, prices, available/reserved stock | None |
| POST | `/orders` | Create order and reserve every item atomically | `X-Customer-Id`, `Idempotency-Key` |
| GET | `/orders/{id}` | Current order state and saved item prices | `X-Customer-Id` |
| POST | `/orders/{id}/pay` | Start/recover the order's mock payment | `X-Customer-Id`, `Idempotency-Key` |
| POST | `/orders/{id}/cancel` | Cancel an unpaid order and release stock | `X-Customer-Id` |
| POST | `/webhooks/payment` | Signed gateway callback | `X-Timestamp`, `X-Signature` |

`X-Customer-Id` is a demonstration caller identifier, **not authentication**. Missing orders and other customers' orders both return 404. Quantities must be integers from 1 to 100; duplicate products, unknown fields, and caller-supplied prices are rejected. Money uses integer paise; timestamps are timezone-aware.

## Try an order and payment

```powershell
$customerHeaders = @{ 'X-Customer-Id' = 'demo-customer' }
$createHeaders = @{ 'X-Customer-Id' = 'demo-customer'; 'Idempotency-Key' = [guid]::NewGuid().ToString() }
$body = '{"items":[{"product_id":2,"quantity":2}]}'
$order = Invoke-RestMethod -Method Post -Uri http://localhost:8000/orders -Headers $createHeaders -ContentType 'application/json' -Body $body
$replay = Invoke-RestMethod -Method Post -Uri http://localhost:8000/orders -Headers $createHeaders -ContentType 'application/json' -Body $body
$replay.id -eq $order.id
$payHeaders = @{ 'X-Customer-Id' = 'demo-customer'; 'Idempotency-Key' = [guid]::NewGuid().ToString() }
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/orders/$($order.id)/pay" -Headers $payHeaders
Start-Sleep -Seconds 3
Invoke-RestMethod "http://localhost:8000/orders/$($order.id)" -Headers $customerHeaders
Invoke-RestMethod "http://localhost:9001/events?order_id=$($order.id)"
```

With seeded prices, two mice cost `99800` paise. Creation returns HTTP 201 and `PENDING_PAYMENT`; default gateway success changes the order to `PAID`. Delivery happens asynchronously, so a receipt may take another polling interval to appear. For a separate unpaid order, POST to its `/cancel` endpoint to release stock. Repeating cancellation returns 409.

Use a new key once per intended order/payment request and reuse it after a timeout. A completed matching key replays the original status/body; a changed valid request returns `IDEMPOTENCY_KEY_REUSED` (422). Object-key order and JSON whitespace are canonicalized; array order is retained. Completed keys have no cleanup job. GET gives current state rather than the original create/start snapshot.

Payment initiation commits a payment ID and unfinished claim, calls the gateway outside database locks, then stores its reference/response. Interrupted attempts recover the same ID. A different key can recover that attempt before a reference is known; after a reference exists, another key returns `PAYMENT_ALREADY_STARTED`. Each order has one attempt. Late successes preserve cancelled/expired/failed orders and emit one refund-needed event; refund execution is outside scope.

## Worker behavior

| Setting | Default | Behavior |
| --- | --- | --- |
| `OUTBOX_POLL_INTERVAL_SECONDS` | 2 | Dispatch up to 20 due events using `FOR UPDATE SKIP LOCKED` |
| `EXPIRY_SWEEP_INTERVAL_SECONDS` | 60 | Expire up to 100 overdue pending orders, one transaction per order |
| `ORDER_TTL_MINUTES` | 15 | Payment deadline for a new order |

Event delivery uses a 3-second HTTP timeout. Failures back off by `2 ** attempts` seconds; the eighth failure marks DEAD. Delivery is **at least once** and ordering after retries is not guaranteed. The consumer deduplicates IDs in memory during its lifetime; a restart clears that history. Production consumer side effects would need durable deduplication.

The broker carries repeatable job notifications; PostgreSQL remains the source of business truth. The gateway separately keeps its charges and pending callbacks in the named `gateway_data` volume. Normal `docker compose down` preserves development volumes.

## Gateway modes and callback policy

Set `GATEWAY_MODE=success|fail|duplicate|stale` in `.env`, then apply it with `docker compose up -d gateway`. New charges retain their chosen mode even after settings change.

- `success`: one signed success after about two seconds.
- `fail`: one signed failure and stock release.
- `duplicate`: sends the same success event twice.
- `stale`: delays a valid success, giving time to cancel the order first.

`GATEWAY_CALLBACK_DELAY_SECONDS` defaults to 2 and `GATEWAY_STALE_DELAY_SECONDS` to 5. Gateway restarts reuse stored charge IDs and resume pending callbacks; preserving its volume is part of that guarantee.

Callbacks sign `timestamp + '.' + original_raw_body` with HMAC-SHA256. Invalid or out-of-window signatures return 401 before parsing; signed invalid payloads return 422. Unknown payments and amount/reference mismatches are audited and acknowledged without business changes. A signed early callback may establish an unclaimed reference; later references must match. `payments.refund_required` prevents repeated logical refund events from different callback IDs.

All API errors use `{"error":{"code":"...","message":"...","details":{}}}`. Important codes include `VALIDATION_ERROR`/`IDEMPOTENCY_KEY_REUSED` (422), not-found errors (404), `INSUFFICIENT_STOCK`/`INVALID_STATE`/`PAYMENT_ALREADY_STARTED` (409), `INVALID_SIGNATURE` (401), and gateway failure/timeout (502/504).

## Tests and smoke verification

```powershell
docker compose --profile test run --build --rm tests
docker compose exec -T api python scripts/smoke_test.py
```

The test profile uses dedicated PostgreSQL and Redis services. Each database test uses a generated schema in `orders_test`; no test cleans development tables or flushes a shared broker. The 179 tests include 20 coordinated concurrency/transaction cases and real broker/HTTP scenarios.

The smoke script checks order/payment replay, validation, ownership, callbacks, cancellation, and delivered events. It creates a unique demo customer and consumes one unit through a paid order. Use default gateway success mode.

For scheduled-expiry verification, set `ORDER_TTL_MINUTES=1` and optionally `EXPIRY_SWEEP_INTERVAL_SECONDS=1`, apply with `docker compose up -d`, then run:

```powershell
docker compose exec -T api python scripts/smoke_test.py --check-expiry --expiry-timeout 150
```

This waits for normal beat/worker expiry without changing a database deadline. The usual 15-minute TTL exceeds that demonstration timeout.

Host Python is optional. Use Python 3.12 and `requirements.txt`; for host tests set both `TEST_DATABASE_URL` and `TEST_REDIS_URL` to the dedicated test services, and `REQUIRE_DATABASE_TESTS=1`. Default test Redis host port is 56379. See the runbook for operations and data retention.

## Seeded products

| SKU | Price (paise) | Available units |
| --- | --- | --- |
| DEMO-KEYBOARD | 249900 | 20 |
| DEMO-MOUSE | 49900 | 50 |
| DEMO-HEADPHONES | 149900 | 15 |
| DEMO-CABLE | 29900 | 100 |
| DEMO-STAND | 99900 | 10 |

Alembic creates the schema and seeds these once. Repeating startup does not reset stock. Business tables cover products, inventory, orders, order items, payments, idempotency keys, webhook events, and the outbox.

## Documentation and scope

- [Architecture](docs/ARCHITECTURE.md) and [design decisions](docs/DESIGN_DECISIONS.md).
- [Operations/runbook](docs/RUNBOOK.md) and [phase plan](PROJECT_PLAN.md).
- [Phase 6 evidence](docs/PHASE_6_VERIFICATION.md) and [final verification](docs/PHASE_7_VERIFICATION.md).
- [Original supplied build guide](docs/order-payment-service.md) and earlier phase records in `docs/`.

Phases 1–7 are complete. JWT authentication, a real gateway/refunds, signup, frontend, reconciliation, durable consumer deduplication, metrics, CI, and a fulfilment endpoint remain extensions. This is a local engineering demonstration, not a production payment product.
