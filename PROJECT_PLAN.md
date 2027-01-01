# Phase-by-phase project plan

This plan uses the supplied build guide as the requirements baseline. It separates the initial scaffold from executable implementation and keeps the guide's seven-phase build order.

## Progress

- [x] Phase 0: read requirements, create folder scaffold, record the build plan.
- [x] Phase 1: foundation and database.
- [x] Phase 2: order API and validation.
- [x] Phase 3: inventory concurrency and transaction safety.
- [x] Phase 4: order idempotency.
- [x] Phase 5: payments, cancellation, gateway, and webhooks.
- [x] Phase 6: outbox delivery and automatic expiry.
- [x] Phase 7: final verification and handover documentation.

All seven implementation phases and Phase 0 planning are complete. The suite passes 179 tests, including 20 concurrency/transaction cases and real PostgreSQL, Redis/Celery, and HTTP scenarios. A clean committed checkout passed startup, the complete suite, and full-stack smoke verification with scheduled expiry. See the [Phase 6 record](docs/PHASE_6_VERIFICATION.md), [Phase 7 record](docs/PHASE_7_VERIFICATION.md), and earlier records in `docs/`.

## Target project structure

The implementation, worker/consumer services, smoke script, and handover documents now exist. The tree records the phase that introduced each component.

```text
Order and Payment Processing Service/
|-- README.md
|-- PROJECT_PLAN.md
|-- .gitignore
|-- .env.example                         # Phase 1
|-- requirements.txt                     # Phase 1; direct dependencies pinned and verified
|-- Dockerfile                           # Phase 1
|-- docker-compose.yml                   # Phase 1; more services in Phases 5-6
|-- alembic.ini                          # Phase 1
|-- pytest.ini                           # Phase 1
|-- .dockerignore                        # Phase 1
|-- app/
|   |-- __init__.py                      # Phase 1
|   |-- main.py                          # Phase 1; routes and handlers added later
|   |-- config.py                        # Phase 1
|   |-- db.py                            # Phase 1
|   |-- models.py                        # Phase 1
|   |-- schemas.py                       # Phase 2; payment schemas in Phase 5
|   |-- errors.py                        # Phase 2
|   |-- api/
|   |   |-- __init__.py
|   |   |-- dependencies.py              # Phase 2; caller and database dependencies
|   |   |-- products.py                  # Phase 2
|   |   |-- orders.py                    # Phase 2; cancel added in Phase 5
|   |   |-- payments.py                  # Phase 5
|   |   `-- webhooks.py                  # Phase 5
|   |-- services/
|   |   |-- __init__.py
|   |   |-- orders.py                    # Phase 2
|   |   |-- inventory.py                 # Phase 2; concurrency verified in Phase 3
|   |   |-- products.py                  # Phase 2 catalog query
|   |   |-- idempotency.py               # Phase 4; payment recovery in Phase 5
|   |   |-- state.py                     # Phase 5
|   |   |-- payments.py                  # Phase 5
|   |   |-- gateway.py                   # Phase 5 bounded HTTP client
|   |   |-- signatures.py                # Phase 5 raw-body HMAC format
|   |   |-- webhooks.py                  # Phase 5 transactional callback processing
|   |   |-- expiry.py                    # Phase 6 per-order expiry transactions
|   |   `-- outbox.py                    # Phase 2 event insertion; Phase 6 delivery
|   `-- workers/
|       |-- __init__.py
|       |-- celery_app.py                # Phase 6
|       `-- tasks.py                     # Phase 6
|-- mock_gateway/
|   |-- __init__.py
|   |-- main.py                          # Phase 5 app and persistent callback loop
|   `-- store.py                         # Phase 5 durable mock charge storage
|-- mock_consumer/
|   |-- __init__.py
|   `-- main.py                          # Phase 6
|-- alembic/
|   |-- env.py                           # Phase 1
|   |-- script.py.mako                   # Phase 1
|   `-- versions/                        # Initial schema and demo seed migrations
|-- tests/
|   |-- conftest.py                      # Shared fixtures from Phase 1
|   |-- unit/                            # Validation, transitions, signing, hashing
|   |-- integration/                     # PostgreSQL, API, payments, outbox, expiry
|   `-- concurrency/                     # Phase 3: coordinated requests and transaction regressions
|       `-- test_inventory_concurrency.py
|-- scripts/
|   `-- smoke_test.py                    # Phase 7 repeatable demonstration
`-- docs/
    |-- ARCHITECTURE.md                  # Present now; update with implementation
    |-- PHASE_1_VERIFICATION.md           # Phase 1 acceptance results
    |-- PHASE_2_VERIFICATION.md           # Phase 2 acceptance results
    |-- PHASE_3_VERIFICATION.md           # Phase 3 results and transaction review
    |-- PHASE_4_VERIFICATION.md           # Phase 4 replay and concurrency results
    |-- PHASE_5_VERIFICATION.md           # Phase 5 payments, callbacks, gateway and races
    |-- PHASE_6_VERIFICATION.md           # Delivery, expiry, and Redis worker evidence
    |-- PHASE_7_VERIFICATION.md           # Final clean-checkout and smoke evidence
    |-- DESIGN_DECISIONS.md               # Tradeoffs and scaling discussion
    |-- RUNBOOK.md                        # Operations and handover
    `-- order-payment-service.md         # Unchanged supplied guide
```

Add package `__init__.py` files when implementing each Python package. Remove its `.gitkeep` once the directory has real files.

## Phase 1 - Foundation and database

**Goal:** establish a reproducible local environment and the complete database schema.

**Status: complete.** Docker startup, live health/docs, migrations, demo stock, and all 27 foundation tests passed. Development PostgreSQL uses local port 55432 and the isolated test database uses 55433 in this working copy to avoid a port conflict. Container-to-container addresses are unchanged.

Deliverables:

- Create the Python environment and verify and pin compatible dependency versions for the stack in the guide.
- Add FastAPI application startup, `GET /health`, typed settings, synchronous database sessions, and request-scoped cleanup.
- Add SQLAlchemy models for products, inventory, orders, order items, payments, idempotency keys, webhook events, and outbox rows.
- Add Alembic configuration and migrations, including the constraints and indexes from the guide.
- Add a separate seed migration for 3-5 demonstration products and their inventory.
- Add `.env.example`, Dockerfile, and Compose services for PostgreSQL, Redis, and the API. Add gateway and consumer URLs and the webhook secret as configuration, without committing `.env`.
- Ensure migrations finish before services that use the schema start. Use a single migration step to avoid startup races when worker services are added.
- Set up an isolated PostgreSQL test database and reusable fixtures. Never run destructive test cleanup against the development database.

Primary files: `app/main.py`, `app/config.py`, `app/db.py`, `app/models.py`, `alembic/`, `alembic.ini`, `.env.example`, `requirements.txt`, `Dockerfile`, `docker-compose.yml`, `tests/conftest.py`.

Acceptance gate:

- The initial Compose stack builds and starts from the documented setup.
- `/health` returns 200.
- Migrations work against a fresh PostgreSQL database, seeded products exist, and rerunning migration upgrade does not duplicate them.
- Database checks reject negative stock, duplicate SKUs, invalid statuses, and multiple payments for one order.

## Phase 2 - Order API and validation

**Goal:** support the basic order lifecycle through product listing, reservation, and order lookup.

**Status: complete.** Product listing, atomic creation, owner-only lookup, validation, shared errors, and rollback checks passed. The full suite contains 62 passing tests. See the [Phase 2 verification record](docs/PHASE_2_VERIFICATION.md).

Deliverables:

- Implement `GET /products`, `POST /orders`, and `GET /orders/{id}`.
- Read `X-Customer-Id` and restrict order lookup to the owner. Use `ORDER_NOT_FOUND` for a missing order or an order outside the caller's ownership.
- Validate at least one item, quantities from 1 through 100, unique product IDs, and rejection of unknown request fields.
- Add a shared error envelope, including an override for FastAPI request validation errors.
- Calculate order totals from stored product prices using integer paise and snapshot unit prices in order items.
- Reserve every requested item atomically, using the sorted inventory locks specified in the guide from the first implementation.
- Create a pending order with the configured expiry time, its line items, and an `order.created` outbox row in one transaction.

Primary files: `app/schemas.py`, `app/errors.py`, `app/api/products.py`, `app/api/orders.py`, `app/services/orders.py`, `app/services/inventory.py`, `app/services/outbox.py`, integration and validation tests.

Acceptance gate:

- A valid request returns 201 with `PENDING_PAYMENT`, total paise, and expiry time; the owner can retrieve it.
- Product listing reflects the reservation.
- Missing products, insufficient stock, invalid inputs, and ownership violations return the documented errors.
- A failed multi-item order leaves no partial order, inventory movement, or outbox event.

The `Idempotency-Key` behavior becomes complete in Phase 4. The Phase 2 API is an internal milestone, not the finished API contract.

## Phase 3 - Inventory concurrency and transaction safety

**Goal:** demonstrate that simultaneous requests cannot oversell or leave partial reservations.

**Status: complete.** All seven concurrency/transaction cases passed, and the full regression suite passes 69 tests. A reproduced reused-session stale-inventory bug was fixed by refreshing ORM state from the locking query. See the [Phase 3 verification record](docs/PHASE_3_VERIFICATION.md).

Deliverables:

- Review transaction ownership and rollback handling at service boundaries.
- Verify inventory rows are locked in ascending product ID order, regardless of request item order.
- Apply the shared locking rule wherever an existing order is mutated: order row first, inventory rows second in ascending product ID order.
- Add concurrent tests using real PostgreSQL, independent connections, coordinated starts, and finite test timeouts.
- Assert database totals after all requests finish, in addition to checking HTTP responses.

Primary files: `app/services/inventory.py`, `app/services/orders.py`, `tests/concurrency/`, PostgreSQL fixtures.

Acceptance gate:

- With stock of 5, twenty simultaneous one-unit orders produce exactly five successes; available stock is 0 and reserved stock is 5.
- Concurrent two-product orders with opposite item ordering finish without a deadlock in the test scenario.
- Failed transactions restore their inventory and leave no order or event rows behind.

These checks provide evidence for the chosen scenarios; they do not prove that every possible workload is deadlock-free.

## Phase 4 - Order idempotency

**Goal:** make order creation safe to retry after a lost response or a concurrent duplicate request.

**Status: complete.** Required keys, transactional claims/response storage, canonical request hashes, original-response replay, key reuse errors, customer/endpoint isolation, and rollback recovery passed. The full suite passes 88 tests. See the [Phase 4 verification record](docs/PHASE_4_VERIFICATION.md).

Deliverables:

- Require `Idempotency-Key` for `POST /orders`.
- Scope each key by customer and endpoint; hash canonical request JSON together with the concrete request path using SHA-256.
- Claim the key with PostgreSQL `ON CONFLICT DO NOTHING` and save the response in the same transaction as order creation and stock reservation.
- Replay the original response status and body for the same key and request.
- Return `IDEMPOTENCY_KEY_REUSED` with 422 when a committed key is reused for a different request.
- Roll back keys on failed order creation so errors are not cached and a corrected retry can run.

Primary files: `app/services/idempotency.py`, order service integration, `tests/integration/`, `tests/concurrency/`.

Acceptance gate:

- Ten simultaneous identical requests with one key create one order, reserve stock once, and insert one `order.created` event.
- Every successful replay returns the original response.
- A changed body with the same key returns 422.
- Keys are isolated between customers; a failed transaction does not permanently consume its key.

## Phase 5 - Payments, cancellation, gateway, and webhooks

**Goal:** complete the synchronous order/payment flows and asynchronous payment callbacks.

**Status: complete.** Payment initiation/recovery, cancellation, signed callbacks, durable gateway modes/restart, and race checks passed. The complete suite passes 155 tests. Migration `0003_payment_refund_tracking` adds a durable refund-needed marker. See the [Phase 5 verification record](docs/PHASE_5_VERIFICATION.md).

Deliverables:

- Implement the allowed order state transitions and enforce them under the order row lock.
- Implement `POST /orders/{id}/cancel` for an unpaid order, releasing stock exactly once and inserting its event atomically.
- Implement `POST /orders/{id}/pay` with ownership checks and a required idempotency key.
- Use the three-step payment flow: commit a single `INITIATED` payment, call the gateway outside database locks, then persist the gateway reference and replayable response.
- Preserve enough payment-key/request identity to reject changed requests and resume the same initiated payment after timeout or interruption. Define this durable recovery contract before implementing `/pay`; it cannot simply reuse the single-transaction order wrapper.
- Use the payment ID as the gateway idempotency key, enforce a 5-second timeout, and document gateway deduplication behavior and any mock restart limitations.
- Build `POST /charges` in the mock gateway with `success`, `fail`, `duplicate`, and `stale` modes. Define stale mode as a valid signed success callback delivered after a cancelled or expired order, separately from an old-signature test.
- Implement `POST /webhooks/payment`: verify HMAC-SHA256 against the timestamp and raw body, check the five-minute timestamp window, then validate the payload.
- Read the raw body asynchronously and run synchronous database processing in the thread pool.
- Deduplicate webhook event IDs and apply payment, order, inventory, and outbox updates in one transaction.
- Re-read payment state after locking its order. Check the amount and reference association before changing state; log amount mismatches without changing payment or inventory.
- Emit `payment.needs_refund` when success arrives after cancellation or expiry, while preserving the order's terminal state and released inventory.
- Support a callback arriving before the initiation request finishes saving its gateway reference.

Primary files: `app/services/state.py`, `app/services/payments.py`, payment and webhook routes/schemas, cancellation in the order service, `mock_gateway/main.py`, Compose additions, payment integration and concurrency tests.

Acceptance gate:

- Success consumes the reservation and marks the order `PAID`; failure marks it `PAYMENT_FAILED` and releases stock.
- Cancellation releases stock once; an invalid transition returns the standard error shape.
- Missing, malformed, incorrect, and old signatures return 401; invalid signed payloads use the standard validation error shape.
- A duplicate webhook changes stock and order state once. Failure after success leaves the order `PAID`.
- A late success after cancellation or expiry records `payment.needs_refund` without re-reserving or consuming stock.
- Retrying after a gateway timeout or application interruption uses the existing payment ID and does not create a second charge.
- The same completed payment key replays its response; another key after a gateway reference exists returns `PAYMENT_ALREADY_STARTED`.
- Concurrent payment starts still create at most one payment for the order. Payment completion racing cancellation does not double-release inventory.

Resolved policy: unknown payments and amount/reference mismatches are audited and acknowledged with 200 without business changes. A valid signed early callback may assign an unclaimed reference; assigned references must match and cannot belong to another payment. Payment key/hash claims commit with the initiated attempt, remain unfinished across interruptions, and complete after reference persistence. Late successes after cancellation, expiry, or failure emit one refund-needed event. These decisions are documented in the README and architecture.

## Phase 6 - Outbox delivery and automatic expiry

**Goal:** deliver recorded events independently of API requests and release abandoned reservations.

**Status: complete.** Delivery/backoff/dead-letter handling, consumer deduplication, worker entry points, per-order expiry, and race checks passed. All 179 tests pass, including the real Redis-backed worker. The Compose stack is healthy. See the [Phase 6 record](docs/PHASE_6_VERIFICATION.md).

Deliverables:

- Add Celery worker and beat configuration, using Redis as the broker.
- Poll due pending outbox rows every 2 seconds with `FOR UPDATE SKIP LOCKED`, in batches of at most 20.
- POST events to the consumer with a 3-second timeout and `raise_for_status()`.
- Record success, or increment failed attempts and schedule exponential backoff of `2 ** attempts` seconds. Mark an event `DEAD` on the eighth failed attempt.
- Add the mock consumer, deduplicating deliveries by outbox event ID. Explain that its demo in-memory deduplication resets when it restarts.
- Run expiry every 60 seconds for overdue pending orders, using the default 15-minute TTL.
- Lock each selected order before its sorted inventory rows; change state, release stock, and insert `order.expired` atomically.
- Coordinate expiry with cancellation and webhooks so one reservation is consumed or released once.

Primary files: `app/workers/celery_app.py`, `app/workers/tasks.py`, `app/services/outbox.py`, expiry service logic, `mock_consumer/main.py`, Compose additions, worker integration tests.

Acceptance gate:

- The consumer receives the stored event with its stable ID, and successful delivery marks it `SENT`.
- A consumer outage schedules retries; recovery delivers a pending event. Eight failures produce `DEAD`.
- Repeating a delivery is safe for the demo consumer during its lifetime. Delivery is documented as at least once with no guaranteed retry ordering.
- Overdue unpaid orders expire and release stock once; paid and other terminal orders are unaffected.
- Overlapping worker runs and payment/expiry races preserve inventory consistency.

## Phase 7 - Final verification and handover

**Goal:** make the finished project reproducible, demonstrable, and easy to explain.

**Status: complete.** A clean checkout started with fresh disposable volumes, passed all 179 tests, and completed the smoke script including a normal one-minute expiry through beat and the worker. Six events were delivered, with one paid/cancelled/expired order and consistent stock. Runbook and design decisions are complete; see the [Phase 7 record](docs/PHASE_7_VERIFICATION.md).

Deliverables:

- Run the accumulated unit, API, PostgreSQL integration, concurrency, and recovery tests.
- Add a smoke-test script covering the main order/payment flow and representative failures.
- Document environment setup, migrations, seeded products, exact test commands, API examples, gateway modes, and worker startup.
- Update the architecture diagram and record the implemented decisions about locking, payment recovery, idempotency, and at-least-once events.
- Explain `X-Customer-Id`, mock payment behavior, consumer deduplication lifetime, late-payment handling, and the absence of real refunds.
- Verify startup from a fresh project copy using disposable database storage and the documented `.env.example` setup. Do not remove the developer's existing volumes to perform this check.

Primary files: `README.md`, `docs/ARCHITECTURE.md`, `scripts/smoke_test.py`, final tests, any verified dependency pins.

Acceptance gate / definition of done:

- The documented environment setup followed by `docker compose up --build` starts the complete service set from a fresh copy.
- Migrations and seed data complete without manual database edits.
- The complete test suite passes against PostgreSQL, including the scenarios below.
- The README provides a copyable demonstration and explains the design decisions from the supplied interview questions.

## Required test coverage from the supplied guide

| Scenario | First covered |
| --- | --- |
| Invalid input uses the shared error shape | Phase 2 |
| Failed order creation creates no outbox row | Phase 2 |
| Stock 5, twenty concurrent orders, exactly five successes | Phase 3 |
| Opposite item ordering under concurrency | Phase 3 |
| Same key ten times concurrently creates one order | Phase 4 |
| Same key with a different body returns 422 | Phase 4 |
| Bad or old webhook signature returns 401 | Phase 5 |
| Same webhook twice changes state once | Phase 5 |
| Failure after success preserves a paid order | Phase 5 |
| Success after expiry emits `payment.needs_refund` | Phase 5 callback handling; Phase 6 expiry end to end |
| Gateway timeout retry creates no second charge | Phase 5 |
| Consumer outage retries and recovers | Phase 6 |

Keep this checklist updated as each phase is implemented. Do not defer core correctness tests to the last phase.

## Optional work after the first version

JWT authentication, payment reconciliation, a fulfilment endpoint, outbox lag metrics, and GitHub Actions CI. Actual payment-provider integration and refund execution require a separate scope decision.

## Immediate next step

The original project scope is complete and ready for handover. Follow the README for setup, the runbook for operation, and the smoke script for repeatable verification. Future extensions are optional and require a separate scope decision.
