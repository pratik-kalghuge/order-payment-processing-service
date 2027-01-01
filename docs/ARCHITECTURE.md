# Architecture and correctness rules

This is the planned architecture from the supplied guide, with implementation decisions to verify during the relevant phases. It describes a local demonstration backend, not a deployed payment system.

**Implementation and verification complete:** all seven guide routes, durable payment recovery, signed callbacks, the persistent gateway, deduplicating consumer, Celery/Redis delivery, and scheduled expiry. All 179 tests pass, including 20 concurrency cases and a real Redis worker. The clean-checkout startup and scheduled-expiry smoke flow passed; see [Phase 7](PHASE_7_VERIFICATION.md) and [Phase 6](PHASE_6_VERIFICATION.md).

## Components

```mermaid
flowchart LR
    Client --> API[FastAPI API]
    API --> DB[(PostgreSQL)]
    API --> Gateway[Mock payment gateway]
    Gateway -->|Signed payment webhook| API
    Beat[Celery beat] --> Redis[(Redis broker)]
    Redis --> Worker[Celery worker]
    Worker --> DB
    Worker -->|Outbox event delivery| Consumer[Mock event consumer]
```

- **API:** request validation, caller/ownership checks, and thin routes calling transaction-oriented services.
- **PostgreSQL:** source of truth for inventory, orders, payments, request idempotency, webhook deduplication, and events.
- **Mock gateway:** idempotent charge initiation and signed asynchronous callbacks, with its own SQLite charge/pending-callback store in the named gateway volume. This mock storage is separate from PostgreSQL business data.
- **Worker and beat:** scheduled outbox delivery and unpaid-order expiry. Redis carries Celery tasks; the durable business events remain in PostgreSQL.
- **Mock consumer:** event logging with demo deduplication by event ID.

## Routes

| Method | Path | Planned phase |
| --- | --- | --- |
| GET | `/health` | 1 |
| GET | `/products` | 2 |
| POST | `/orders` | 2; idempotency in 4 |
| GET | `/orders/{id}` | 2 |
| POST | `/orders/{id}/pay` | 5 |
| POST | `/orders/{id}/cancel` | 5 |
| POST | `/webhooks/payment` | 5 |

Order routes use `X-Customer-Id` as a demo caller identifier. It is not real authentication. Order creation and payment initiation require a nonblank `Idempotency-Key`; lookup and cancellation do not.

All routes in the table are implemented. Products and health are public. Customer order routes trim and validate the caller header and return the same `ORDER_NOT_FOUND` for absent orders and ownership failures. The webhook route authenticates through its signature.

## Order creation transaction

The route validates the request and key, identifies the caller, and passes a fresh session to the order service. The service opens one transaction and claims the idempotency key. A completed matching claim replays its saved response. For a new claim, the service locks inventory in ascending product ID order, reads catalog prices, checks every requested item, and reserves stock. It then inserts the order, price-snapshot line items, and `order.created` event, saves the validated response on the key, and commits. Any failure rolls the entire operation back.

The response is validated before commit. Product IDs fit PostgreSQL `BIGINT`, quantities are strict integers from 1 to 100, duplicate products and unknown input fields are rejected, and totals exceeding the supported integer range return a validation error. Expiry is a UTC timestamp derived from `ORDER_TTL_MINUTES`.

The product list returns `id`, `sku`, `name`, `price_paise`, `available`, and `reserved`. A product without an inventory row appears with zero stock and cannot be reserved. Order detail returns the original prices from `order_items`, so catalog price changes do not rewrite existing orders.

## Error handling

`app/errors.py` installs handlers for business errors, FastAPI request validation, Starlette HTTP errors, and unexpected exceptions. All return `{ "error": { "code": "...", "message": "...", "details": {} } }`. Validation details include only locations, messages, and types; raw bodies and exception context are excluded. HTTP error headers, including `Allow` for a 405 response, are preserved. Unexpected failures are logged and return a generic 500 response.

## Data model

| Table | Responsibility |
| --- | --- |
| `products` | Unique SKU, name, current price in integer paise |
| `inventory` | Available and reserved quantities for each product |
| `orders` | Owner, state, total, creation time, expiry |
| `order_items` | Product quantities and price snapshots |
| `payments` | One attempt per order, reference, state, amount, and a durable refund-required marker |
| `idempotency_keys` | Customer/endpoint/key scope, request hash, saved response; unfinished claims are valid for in-flight payment initiation |
| `webhook_events` | Callback event deduplication and received payload |
| `outbox` | Business events, delivery state, attempts, retry schedule |

Use the guide's check constraints, unique constraints, foreign keys, and indexes. Preserve `READ COMMITTED` isolation and use real PostgreSQL for locking tests. Store money as integer paise and timestamps as timezone-aware values.

## State transitions

```mermaid
stateDiagram-v2
    [*] --> PENDING_PAYMENT
    PENDING_PAYMENT --> PAID: payment succeeds
    PENDING_PAYMENT --> PAYMENT_FAILED: payment fails
    PENDING_PAYMENT --> CANCELLED: customer cancels
    PENDING_PAYMENT --> EXPIRED: payment deadline passes
    PAID --> FULFILLED: optional future extension
```

`FULFILLED` is permitted by the model but has no first-version endpoint. A failed payment ends the order; the customer creates a new order for another attempt.

## Stock and locking rules

| Event | Available stock | Reserved stock |
| --- | --- | --- |
| Order creation | Decrease by quantity | Increase by quantity |
| Payment success | No change | Decrease by quantity |
| Payment failure, cancellation, or expiry | Increase by quantity | Decrease by quantity |

- New order creation locks inventory in ascending product ID order.
- Mutating an existing order locks its order row first, then inventory rows in ascending product ID order.
- Check every requested item before applying the reservation; commit the order, items, inventory, and outbox event together.
- Apply terminal transitions once. Duplicate or out-of-order callbacks must not consume or release stock again.

### Session state and transaction review

The locking inventory query refreshes retained ORM objects with `populate_existing=True`. The regression reproduced a session caching five available units, another request committing a four-unit reservation, and the original session incorrectly accepting a two-unit order. Refreshing the locked row makes that second reservation fail with `INSUFFICIENT_STOCK` and preserves the first reservation. This follows SQLAlchemy's [documented refresh behavior](https://docs.sqlalchemy.org/en/20/orm/session_state_management.html#refreshing-expiring).

`create_order` requires a session with no active transaction and owns one `Session.begin()` block. Inventory and outbox helpers neither commit nor catch transaction errors. A failure rolls back flushed order, item, inventory, and event writes and releases row locks; the session can then be reused. Each HTTP request still receives its own session, which is closed by the dependency.

New order creation locks inventory directly. Cancellation, payment initiation/finalization, and callback processing lock the existing order row first; stock settlement then locks inventory in product order and refreshes cached quantities. Existing order lookup is read-only. The future scheduled expiry worker must follow the same rule.

### Concurrency verification

The test-only engine has enough connections for 20 contenders and control/observation. Requests start through a shared async gate and each is bound to an independent psycopg connection. The test captures backend PIDs and uses PostgreSQL activity/lock inspection to verify all contenders are waiting before releasing the controlling row lock.

The scenarios verify the stock-of-five outcome, opposite item ordering with five and twenty available units, and rollback with a waiting buyer. A separate `NOWAIT` probe confirms product 1 is already locked while a reversed-input request waits for product 2. Final audits check committed inventory against line quantities, order totals, event cardinality, and released locks. Connection, lock, statement, coordination, and task-join deadlines bound failures. The observed schedules provide evidence for these cases without proving all workloads deadlock-free.

## Idempotency and payment recovery

Implemented in Phase 4: keys are scoped by customer, endpoint (`POST /orders`), and exact key value. The request fingerprint is SHA-256 over a canonical UTF-8 JSON envelope containing the validated body and concrete path. Object keys are sorted and whitespace is normalized; array order is retained. A changed valid request with a completed key returns `IDEMPOTENCY_KEY_REUSED` (422).

The key claim uses PostgreSQL `INSERT ... ON CONFLICT DO NOTHING ... RETURNING`. If another transaction wins, a separate SELECT reads the committed request hash and saved response using a fresh `READ COMMITTED` snapshot. This follows PostgreSQL's documented [conflict behavior under Read Committed](https://www.postgresql.org/docs/16/transaction-iso.html#XACT-READ-COMMITTED). An aborted original claim disappears, so a waiting duplicate can become the new claimant.

The key, business changes, and JSON-safe response/status are committed together. Errors are not cached. Completed keys are stored in PostgreSQL without an expiry job, and replay works across application instances. Replay returns the original create response even after catalog or order state changes; current order state is read through GET. A completed record missing its response is treated as an internal invariant failure and never triggers duplicate business work.

`StoredResponse` carries the saved status and JSON body from the service to the route. The route sends those values directly, avoiding a second response-model transformation during replay. Order responses are validated before storage and commit.

Payment initiation crosses a network boundary and uses a separate lifecycle:

1. Lock and validate the order, create or reuse its single initiated payment, and commit the caller key/hash with an unfinished response.
2. Call the gateway without a database lock, using the payment ID as the gateway idempotency key.
3. Persist the returned reference and the caller's replayable response in a new transaction.

A retry loads that durable unfinished claim and the same payment ID through the concrete endpoint's order ID. No process-local recovery state is required. Completed matching keys replay their saved response. A different key is rejected once a reference exists; before that, concurrent keys can recover the same attempt. The gateway deduplicates all of them by payment ID. No new payment row is created for the order.

The network call runs outside database transactions, with 5-second HTTPX connect/read/write/pool timeouts. Finalization re-locks the order and re-reads the payment, preserving an early callback's terminal state. A reference conflict produces a gateway error. After timeout or app interruption, pending claims persist because a charge may already have succeeded; retry the same key. A matching pending attempt can finish after cancellation/expiry, with late success handled by the refund-needed path. This payment recovery helper intentionally permits unfinished claims; the single-transaction order wrapper does not.

The gateway's SQLite store maps a payment ID to one reference, amount, stable event ID, mode, and pending delivery. Its named volume preserves this across restart. Startup resumes pending delivery, failures retry, and each send receives a fresh timestamp/signature. Duplicate mode repeats the event ID. Stale mode delays a valid success, giving the caller time to cancel. Removing the gateway volume removes its deduplication history; this is a single-instance simulator, not a payment provider.

## Webhook boundary

Verify the timestamp and HMAC signature against the original raw bytes before parsing. Reject missing, malformed, incorrect, or out-of-window signatures with 401. Signature handling must use the shared error envelope.

In one database transaction, claim the event ID, locate the payment, lock its order, re-read payment state, validate the amount/reference association, and apply any state, stock, and outbox changes. A duplicate event returns 200 without repeating the change. Amount mismatches are logged without changing business state.

A success after cancellation, expiry, or payment failure creates `payment.needs_refund` while preserving the terminal order and released inventory. The payment records `SUCCEEDED` and `refund_required=true`. That flag is changed under the order lock and prevents duplicate refund-needed events even when callback IDs differ. Migration `0003_payment_refund_tracking` adds the flag. Actual refund execution is outside scope. A failure after success leaves the paid order and succeeded payment unchanged.

Unknown payment IDs and amount/reference mismatches are logged, retained in `webhook_events`, and acknowledged with 200. No business state changes. A signed early callback can bind a reference before the initiation response arrives if it is not assigned to another payment. Once assigned, the reference must match. Duplicate event IDs are acknowledged without processing the payload again; event IDs are treated as immutable.

If a callback finds a pending order past its deadline, it expires the order, releases stock, and records `order.expired` in that same transaction before late-success handling. A new payment initiation after the deadline is rejected. The periodic sweep now also expires abandoned orders without callbacks.

## Event delivery and expiry

Business changes insert outbox rows in the same transaction as their state changes. The delivery task selects at most 20 due pending rows with `FOR UPDATE SKIP LOCKED`, sends stable-ID envelopes with 3-second HTTP timeouts, and records SENT or exponential retries. Non-2xx responses are failures. Failed attempts back off by `2 ** attempts` seconds; the eighth failure leads to DEAD. One beat scheduler polls every 2 seconds by default. Worker children replace inherited database pools after fork; late acknowledgements and worker-loss redelivery complement the durable database records.

Delivery is at least once. A send followed by a crash before commit can be delivered again. Consumers deduplicate by event ID; ordering is not guaranteed after retries. The supplied in-memory consumer is sufficient for a demo but forgets its IDs on restart.

The expiry worker scans every minute by default, processing up to 100 overdue pending orders. Each order has its own transaction: select one row with `SKIP LOCKED`, release sorted inventory reservations, change state, insert `order.expired`, and commit before selecting another. Selection and deadline evaluation use the database clock. This avoids accumulating inventory locks across unrelated orders. The default deadline is 15 minutes. It reuses the callback expiry helper and the order-before-inventory rule.

The consumer exposes local health and receipt inspection endpoints. Its thread-safe in-memory dictionary deduplicates stable event IDs while the process lives, preserving the first payload for each ID. Restart clears this demo history. See the [runbook](RUNBOOK.md) for worker commands and dead-event recovery, and [design decisions](DESIGN_DECISIONS.md) for consistency and scaling tradeoffs.

## Resolved implementation decisions

- **Phase 1, resolved:** direct dependencies are pinned and verified on Windows Python 3.12 and in the Linux image. A one-shot `migrate` service completes before API startup; development data lives in a named volume and test schemas live in a separate test database.
- **Phase 5, resolved:** unfinished payment key/hash claims persist with the initiated payment; mock charges and callbacks persist in the gateway volume; unknown/mismatched callbacks are audited and acknowledged; signed early callbacks can bind a valid unclaimed reference.
- **Phase 7, complete:** clean-checkout startup, all 179 tests, and the full-stack smoke flow passed. The [runbook](RUNBOOK.md) and [design decisions](DESIGN_DECISIONS.md) document operation, consistency guarantees, and demo limits.

Implementation references: [SQLAlchemy session lifecycle](https://docs.sqlalchemy.org/en/20/orm/session_basics.html) and [Docker Compose startup ordering](https://docs.docker.com/compose/how-tos/startup-order/).
