# Local operations and handover

Run commands from the repository root. The examples use PowerShell and Docker Compose. Copy `.env.example` to `.env` for a fresh checkout and keep `.env` untracked. API and gateway share its webhook secret. The sample database credentials and example secret are for local demonstration.

## Start and inspect

```powershell
docker compose up --build -d --wait
docker compose ps -a
Invoke-RestMethod http://localhost:8000/health
Invoke-RestMethod http://localhost:9001/health
docker compose logs --tail 50 api gateway consumer worker beat migrate
```

The one-shot `migrate` service should show `Exited (0)`. API, gateway, consumer, database, Redis, worker, and beat should be healthy. Exactly one beat service should schedule this deployment. Worker concurrency defaults to two processes. The gateway stays internal; the consumer's local port is for inspecting demo deliveries.

The existing working copy uses PostgreSQL ports 55432 and 55433. Fresh copies default to 5432 and 5433. Set `API_PORT`, `POSTGRES_PORT`, `CONSUMER_PORT`, `TEST_POSTGRES_PORT`, and `TEST_REDIS_PORT` in `.env` if another project occupies a port. Container-to-container URLs use service names and internal ports.

## Verify the complete flow

```powershell
.\.venv\Scripts\python.exe scripts/smoke_test.py
```

Or use the installed runtime in the API container:

```powershell
docker compose exec -T api python scripts/smoke_test.py
```

The script creates a unique demo customer, checks order/payment replay, ownership and validation failures, waits for a signed successful payment, cancels another order, and verifies the consumer received the corresponding events. It consumes one unit through its paid demo order. It requires gateway success mode.

For a scheduled-expiry demonstration, set `ORDER_TTL_MINUTES=1` and optionally `EXPIRY_SWEEP_INTERVAL_SECONDS=1`, apply the changed environment with `docker compose up -d`, then run:

```powershell
docker compose exec -T api python scripts/smoke_test.py --check-expiry --expiry-timeout 150
```

The additional order expires through beat and the worker, without editing its database deadline. The default normal TTL is 15 minutes; the optional check's timeout must accommodate the configured TTL and sweep interval.

## Tests

```powershell
docker compose --profile test run --build --rm tests
```

This uses separate PostgreSQL and Redis services. Database tests create and remove generated schemas in `orders_test`; the Redis test uses a unique task queue and never flushes a shared broker. Real HTTP tests use temporary ports and temporary gateway files. Test cleanup does not delete development data.

For host tests, start `test-db` and `test-redis`, set `TEST_DATABASE_URL` to the test port and `TEST_REDIS_URL=redis://localhost:56379/0`, and set `REQUIRE_DATABASE_TESTS=1`. Use your configured ports if they differ. Missing test services fail the required run rather than silently replacing PostgreSQL locking tests with SQLite.

## Event delivery and recovery

```powershell
docker compose exec -T db psql -U app -d orders -c "SELECT id, event_type, status, attempts, next_attempt_at, sent_at FROM outbox ORDER BY created_at DESC LIMIT 20;"
docker compose exec -T worker celery -A app.workers.celery_app:celery_app inspect ping
docker compose exec -T worker celery -A app.workers.celery_app:celery_app call orders.deliver_outbox
```

Beat polls pending delivery every 2 seconds by default. Attempts count failed deliveries, not every successful send. Retry delays are 2, 4, 8, 16, 32, 64, and 128 seconds; the eighth failure marks DEAD. Inspect consumer/worker logs and restore the consumer before retrying a dead event.

To inspect receipts for a known order:

```powershell
Invoke-RestMethod "http://localhost:9001/events?order_id=ORDER_UUID"
```

Replace `ORDER_UUID` with an actual ID. The consumer retains receipts only until its process restarts. Stable IDs protect repeated deliveries within that lifetime; a restart can lead to another processing of an old event.

After investigating and fixing a DEAD event's cause, an operator can explicitly reset that one event. Replace `EVENT_UUID` before running:

```powershell
docker compose exec -T db psql -U app -d orders -c "UPDATE outbox SET status='PENDING', attempts=0, next_attempt_at=now(), sent_at=NULL WHERE id='EVENT_UUID' AND status='DEAD';"
```

This may repeat a delivery that the consumer already received before a lost commit. Treat it as at-least-once recovery.

## Expiry

```powershell
docker compose exec -T worker celery -A app.workers.celery_app:celery_app call orders.expire_unpaid
```

The periodic sweep runs every 60 seconds by default and processes up to 100 overdue pending orders per run. Paid and terminal orders are untouched. Each order's state, released stock, and expiry event are atomic. A partial job failure leaves already completed orders committed and allows remaining pending orders to be retried.

## Payments and callbacks

Keep the same payment key after a timeout, disconnect, or application restart. The unfinished claim and payment ID are durable; creating another payment attempt is not the recovery mechanism. Completed responses are snapshots; GET order lookup gives current state.

`GATEWAY_MODE` accepts success, fail, duplicate, and stale. Apply changes with `docker compose up -d gateway`; restarting alone does not reload changed Compose environment values. Existing gateway charges retain their original mode. Stale mode delays a valid success so an order can first be cancelled.

Unknown/mismatched signed callbacks are audited and acknowledged with 200 for this demo. Check API logs and `webhook_events` if an order does not settle. Late success sets `payments.refund_required` and emits one refund-needed event. This project records attention; it does not execute a refund or integrate a real provider.

## Shutdown and data retention

```powershell
docker compose down
```

This preserves named development volumes. PostgreSQL contains durable business data and the outbox. The gateway volume contains charge and pending-callback deduplication history. Redis carries repeatable job notifications; periodic scans rediscover durable pending work after recovery. Consumer deduplication is in memory. Do not remove named volumes as part of a routine restart.

For test-only cleanup, stop the profile services:

```powershell
docker compose --profile test stop test-db test-redis
```

Database migration downgrade is intended for disposable verification schemas or an explicitly planned rollback, not routine production recovery. The clean-checkout verification used a separate Compose project and disposable volumes, leaving the existing development project untouched.
