# Order and Payment Processing Service: Build Guide

## 1. Goal

A backend service that creates orders, reserves stock, takes payment through a mock gateway and publishes order events, while staying correct under retries, duplicate webhooks and concurrent requests.

**Stack:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0 (sync, psycopg 3), Alembic, PostgreSQL 16, Redis, Celery, pytest, Docker Compose.

Sync SQLAlchemy keeps transactions easy to follow and share with Celery. FastAPI runs plain `def` routes in a thread pool.

**Out of scope:** real payments, user signup, refunds, frontend.

## 2. Architecture

```
Client -> API (FastAPI) -> PostgreSQL (orders, inventory, payments, outbox)
             |   ^
   create    |   | signed webhook
   payment   v   |
          Mock gateway

Celery beat -> worker -> reads outbox -> delivers events to a consumer
                      -> expires unpaid orders
Redis = Celery broker
```

## 3. Project structure

```
app/
  main.py              # app, routers, error handlers
  config.py            # pydantic-settings
  db.py                # engine, session
  models.py
  schemas.py
  errors.py
  api/                 # orders.py, payments.py, webhooks.py, products.py
  services/            # orders.py, inventory.py, idempotency.py,
                       # state.py, payments.py, outbox.py
  workers/             # celery_app.py, tasks.py
mock_gateway/main.py
mock_consumer/main.py
alembic/
tests/
docker-compose.yml
Dockerfile
requirements.txt
.env.example
```

Routes stay thin. Services hold the logic and each use case runs in one transaction.

## 4. Database schema

```sql
CREATE TABLE products (
  id          BIGSERIAL PRIMARY KEY,
  sku         TEXT UNIQUE NOT NULL,
  name        TEXT NOT NULL,
  price_paise BIGINT NOT NULL CHECK (price_paise > 0)
);

CREATE TABLE inventory (
  product_id BIGINT PRIMARY KEY REFERENCES products(id),
  available  INT NOT NULL CHECK (available >= 0),
  reserved   INT NOT NULL DEFAULT 0 CHECK (reserved >= 0)
);

CREATE TABLE orders (
  id          UUID PRIMARY KEY,
  customer_id TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN
    ('PENDING_PAYMENT','PAID','PAYMENT_FAILED','CANCELLED','EXPIRED','FULFILLED')),
  total_paise BIGINT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX ON orders (status, expires_at);

CREATE TABLE order_items (
  order_id         UUID REFERENCES orders(id),
  product_id       BIGINT REFERENCES products(id),
  quantity         INT NOT NULL CHECK (quantity > 0),
  unit_price_paise BIGINT NOT NULL,
  PRIMARY KEY (order_id, product_id)
);

CREATE TABLE payments (
  id           UUID PRIMARY KEY,
  order_id     UUID NOT NULL UNIQUE REFERENCES orders(id),
  gateway_ref  TEXT UNIQUE,
  status       TEXT NOT NULL CHECK (status IN ('INITIATED','SUCCEEDED','FAILED')),
  amount_paise BIGINT NOT NULL,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE idempotency_keys (
  customer_id   TEXT NOT NULL,
  key           TEXT NOT NULL,
  endpoint      TEXT NOT NULL,
  request_hash  TEXT NOT NULL,
  response_code INT,
  response_body JSONB,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (customer_id, endpoint, key)
);

CREATE TABLE webhook_events (
  event_id    TEXT PRIMARY KEY,
  payload     JSONB NOT NULL,
  received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE outbox (
  id              UUID PRIMARY KEY,
  event_type      TEXT NOT NULL,
  payload         JSONB NOT NULL,
  status          TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING, SENT, DEAD
  attempts        INT NOT NULL DEFAULT 0,
  next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  sent_at         TIMESTAMPTZ
);
CREATE INDEX ON outbox (next_attempt_at) WHERE status = 'PENDING';
```

Money is stored as integer paise, never float.

## 5. API

For simplicity, the caller is identified by an `X-Customer-Id` header. This is **not** real authentication; say so in your README.

| Method | Path | Purpose |
|---|---|---|
| GET | `/products` | List products and stock |
| POST | `/orders` | Create order and reserve stock (needs `Idempotency-Key`) |
| GET | `/orders/{id}` | Order status (owner only) |
| POST | `/orders/{id}/pay` | Start payment (needs `Idempotency-Key`) |
| POST | `/orders/{id}/cancel` | Cancel an unpaid order |
| POST | `/webhooks/payment` | Gateway callback |
| GET | `/health` | Liveness |

Create order request:

```json
{ "items": [ { "product_id": 1, "quantity": 2 } ] }
```

Response `201`:

```json
{ "id": "uuid", "status": "PENDING_PAYMENT", "total_paise": 99800, "expires_at": "..." }
```

One error shape everywhere (override FastAPI's `RequestValidationError` handler too):

```json
{ "error": { "code": "INSUFFICIENT_STOCK", "message": "...", "details": {} } }
```

| Code | HTTP |
|---|---|
| VALIDATION_ERROR | 422 |
| PRODUCT_NOT_FOUND, ORDER_NOT_FOUND | 404 |
| INSUFFICIENT_STOCK, INVALID_STATE, PAYMENT_ALREADY_STARTED | 409 |
| IDEMPOTENCY_KEY_REUSED | 422 |
| INVALID_SIGNATURE | 401 |

Validation rules: at least 1 item, quantity 1 to 100, no repeated `product_id`, unknown fields rejected.

## 6. Core logic

### 6.1 Order state machine

```python
ALLOWED = {
    "PENDING_PAYMENT": {"PAID", "PAYMENT_FAILED", "CANCELLED", "EXPIRED"},
    "PAID": {"FULFILLED"},
}

def transition(order, new_status):
    if new_status not in ALLOWED.get(order.status, set()):
        raise InvalidTransition(order.status, new_status)
    order.status = new_status
```

Always lock the order row (`FOR UPDATE`) before calling this. `FULFILLED` is left for an optional extension.

### 6.2 Idempotency

All in the **same transaction** as the business change:

```python
claimed = db.execute(
    insert(IdempotencyKey)
    .values(customer_id=cid, endpoint=ep, key=key, request_hash=h)
    .on_conflict_do_nothing()
    .returning(IdempotencyKey.key)
).first()

if not claimed:
    row = load_key(db, cid, ep, key)
    if row.request_hash != h:
        raise IdempotencyKeyReused()
    return row.response_code, row.response_body

code, body = do_work(db)
save_response(db, cid, ep, key, code, body)
db.commit()
```

- `request_hash` is SHA-256 of the canonical JSON body plus path.
- A concurrent duplicate blocks on the unique constraint until the first transaction ends, then replays the response.
- If the first one rolls back, the key disappears and the retry runs normally. So errors are not cached.
- Use PostgreSQL's default `READ COMMITTED` isolation.

### 6.3 Reserving inventory without overselling

```python
ids = sorted(item.product_id for item in items)
rows = db.scalars(
    select(Inventory)
    .where(Inventory.product_id.in_(ids))
    .order_by(Inventory.product_id)
    .with_for_update()
).all()

# 1. every id found, else PRODUCT_NOT_FOUND
# 2. every row has available >= quantity, else INSUFFICIENT_STOCK
# 3. available -= qty; reserved += qty
# 4. insert order, order_items, outbox "order.created"
```

All items succeed or none do. Sorted locking reduces deadlock risk.

Stock movement:

| Event | available | reserved |
|---|---|---|
| Order created | -qty | +qty |
| Payment succeeded | same | -qty |
| Failed, cancelled, expired | +qty | -qty |

Lock order everywhere: **order row first, then inventory rows by product_id**.

### 6.4 Starting a payment

Do not hold a database lock during the gateway call.

1. Transaction 1: lock order, check `PENDING_PAYMENT` and not expired, insert payment `INITIATED`, commit.
2. Call the gateway with `payment.id` as its idempotency key and a 5 s timeout.
3. Transaction 2: save `gateway_ref` and the idempotent response.

The idempotency response is saved in step 3, so this endpoint differs from 6.2: if the call fails or the app crashes midway, a retry must find the existing `INITIATED` payment and call the gateway again with the same `payment.id`. A different key while a payment already has a `gateway_ref` gets `PAYMENT_ALREADY_STARTED`.

One payment attempt per order: a failure ends the order, and the customer places a new one.

### 6.5 Webhooks

Headers: `X-Timestamp`, `X-Signature`.

```python
def verify(raw: bytes, ts: str, sig: str, secret: str) -> bool:
    if abs(time.time() - int(ts)) > 300:
        return False
    expected = hmac.new(secret.encode(), ts.encode() + b"." + raw,
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)
```

Verify against the **raw body** (`await request.body()`), before parsing. A missing or non-numeric header should return 401, not 500.

Payload:

```json
{ "event_id": "evt_1", "payment_id": "uuid", "gateway_ref": "gw_1",
  "type": "payment.succeeded", "amount_paise": 99800 }
```

Processing, in one transaction:

1. Insert into `webhook_events` with `ON CONFLICT DO NOTHING`. If it already exists, return 200.
2. Find the payment, lock its order, then re-read the payment.
3. Check the amount matches. If not, log it and change nothing.
4. If the order is not `PENDING_PAYMENT`, the event is stale: log and return 200.
5. Update payment and order, adjust inventory, insert the outbox event.

A success arriving after the order expired or was cancelled means money was taken for no order. Write a `payment.needs_refund` outbox event instead of silently ignoring it.

The webhook route needs `async def` to read the body, so run the sync DB work with `run_in_threadpool`.

### 6.6 Transactional outbox

The event row is inserted in the same transaction as the state change. Beat runs this every 2 s:

```python
rows = db.scalars(
    select(Outbox)
    .where(Outbox.status == "PENDING", Outbox.next_attempt_at <= func.now())
    .order_by(Outbox.created_at)
    .limit(20)
    .with_for_update(skip_locked=True)
).all()

for ev in rows:
    try:
        deliver(ev)          # POST to consumer, 3 s timeout
        ev.status, ev.sent_at = "SENT", func.now()
    except httpx.HTTPError:
        ev.attempts += 1
        if ev.attempts >= 8:
            ev.status = "DEAD"
        else:
            ev.next_attempt_at = utcnow() + timedelta(seconds=2 ** ev.attempts)
db.commit()
```

`deliver` must call `raise_for_status()`. Delivery is **at least once**: a crash after sending but before commit sends it again, so consumers must deduplicate on the event `id`. Ordering is not guaranteed after retries.

Holding row locks while delivering is acceptable here because batches are small and timeouts short.

### 6.7 Expiring unpaid orders

Every 60 s, select `PENDING_PAYMENT` orders past `expires_at` (15 min) with `FOR UPDATE SKIP LOCKED`, mark them `EXPIRED`, release stock and add an `order.expired` event.

## 7. Mock services

**Gateway:** `POST /charges` accepts `payment_id`, `amount_paise` and an `Idempotency-Key`, returns a `gateway_ref`, then after about 2 s sends a signed webhook in a background task. Add a setting `MODE=success|fail|duplicate|stale` to exercise each path.

**Consumer:** `POST /events` logs the event and ignores IDs it has seen. An in-memory set is enough for a demo.

## 8. Run it

`.env.example`:

```
DATABASE_URL=postgresql+psycopg://app:app@db:5432/orders
REDIS_URL=redis://redis:6379/0
WEBHOOK_SECRET=change-me
GATEWAY_URL=http://gateway:9000
CONSUMER_URL=http://consumer:9001
ORDER_TTL_MINUTES=15
```

`requirements.txt` (pin the versions once it works):

```
fastapi
uvicorn[standard]
sqlalchemy
psycopg[binary]
alembic
pydantic-settings
celery[redis]
httpx
pytest
```

`Dockerfile`:

```dockerfile
FROM python:3.12-slim
WORKDIR /code
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
```

`docker-compose.yml`:

```yaml
x-app: &app
  build: .
  env_file: .env
  depends_on:
    db: { condition: service_healthy }
    redis: { condition: service_started }

services:
  db:
    image: postgres:16
    environment: { POSTGRES_USER: app, POSTGRES_PASSWORD: app, POSTGRES_DB: orders }
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app -d orders"]
      interval: 3s
      retries: 10
  redis:
    image: redis:7
  api:
    <<: *app
    command: sh -c "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"
    ports: ["8000:8000"]
  worker:
    <<: *app
    command: celery -A app.workers.celery_app worker -l info
  beat:
    <<: *app
    command: celery -A app.workers.celery_app beat -l info
  gateway:
    <<: *app
    command: uvicorn mock_gateway.main:app --host 0.0.0.0 --port 9000
  consumer:
    <<: *app
    command: uvicorn mock_consumer.main:app --host 0.0.0.0 --port 9001
```

Add a seed migration with 3 to 5 products and their stock. Then run `cp .env.example .env && docker compose up --build` and open `http://localhost:8000/docs`.

## 9. Tests

Run against real PostgreSQL; SQLite does not reproduce this locking behaviour.

- Invalid input returns the standard error shape.
- Stock of 5 and 20 parallel orders of 1 gives exactly 5 successes, `available = 0`, `reserved = 5`.
- Two-item orders in opposite item order, run in parallel, finish without deadlock.
- Same key sent 10 times at once creates one order.
- Same key with a different body returns 422.
- Bad or old signature returns 401.
- The same webhook twice changes state once.
- Failure after success does not change a `PAID` order.
- Success after expiry creates `payment.needs_refund`.
- Failed order creation leaves no outbox row.
- Consumer down: event retries, then is sent once it recovers.
- Retrying `/pay` after a gateway timeout does not create a second charge.

## 10. Build order

1. Docker Compose, config, models, migrations, seed data.
2. Create and get order, validation, error handling.
3. Row locking and concurrency tests.
4. Idempotency.
5. State machine, payments, mock gateway, webhooks.
6. Outbox, consumer, expiry job.
7. Remaining tests and README with a diagram and design decisions.

**Definition of done:** `docker compose up` works on a clean clone and all tests pass.

## 11. Interview questions to prepare

- Why pessimistic locking instead of optimistic locking or an atomic `UPDATE ... WHERE available >= qty`?
- What happens if the app crashes after the gateway charges but before you save the reference?
- Why can't the outbox give exactly-once delivery?
- Why not publish to the broker directly inside the request?
- How would this scale, and what becomes the bottleneck first?

## 12. Optional extensions

JWT authentication, a reconciliation job that asks the gateway about stuck payments, a fulfil endpoint, metrics for outbox lag, CI with GitHub Actions.
