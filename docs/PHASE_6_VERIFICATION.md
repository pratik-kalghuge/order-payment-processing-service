# Phase 6 verification

**Status: complete.** The suite passes 179 tests, including 20 coordinated concurrency/transaction cases, a real Redis/Celery worker scenario, and real HTTP delivery to the consumer. Full-stack startup and clean-checkout scheduled expiry also passed; see [Phase 7](PHASE_7_VERIFICATION.md).

## Delivered

- Registered Celery tasks and one beat scheduler, using Redis as the broker.
- Outbox polling every 2 seconds by default, selecting at most 20 due pending records with `FOR UPDATE SKIP LOCKED`.
- Stable event envelopes, 3-second HTTP timeouts, non-2xx failure handling, exponential retry scheduling, and DEAD on the eighth failure.
- Thread-safe mock consumer deduplication and local receipt inspection.
- Expiry sweeps every 60 seconds by default, handling up to 100 overdue orders with a separate transaction per order.
- Shared order-before-inventory locking, database-clock deadline checks in the sweep, and refreshed ORM state.
- Worker/beat/consumer health checks, fork-safe database pool reset, and isolated test Redis.

## Automated evidence

- Due filtering and the 20-event batch limit exclude future, SENT, and DEAD rows.
- Connection errors, timeouts, non-2xx responses, and redirects schedule retries and retain the event.
- Backoff progresses through `2 ** attempts`; eight failures stop automatic delivery.
- Consumer recovery eventually marks the pending event SENT.
- A consumer receipt followed by a lost dispatcher commit replays the same ID; the demo consumer processes it once during its lifetime.
- Overlapping dispatchers skip each other's locks and deliver separate events without blocking on the held batch.
- Repeated expiry does not release stock twice; future, paid, cancelled, and already expired orders are preserved appropriately.
- A locked order is skipped so other overdue orders can progress.
- An interrupted expiry rolls back that order, including its event and stock, while earlier per-order commits remain valid.
- Overlapping expiry workers and expiry/cancellation/callback races settle each reservation once.
- A real Redis message invokes the worker, survives a simulated HTTP consumer outage through recorded retry state, delivers on recovery, and expires/delivers another event through the registered task entry points.

The tests add 24 scenarios to the Phase 5 suite: eight unit checks, eleven delivery/expiry integration checks, four concurrency cases, and one Redis-backed worker test. All database state lives in generated test schemas; test Redis uses a unique queue.

## Guarantees and limits

Delivery is at least once and retry ordering is not guaranteed. Consumer deduplication is process-local and resets on restart. The small dispatcher batch intentionally holds outbox row locks around bounded HTTP requests. Expiry commits one order at a time to avoid retaining unrelated inventory locks across orders. One beat scheduler is configured per deployment; database locking also protects overlapping worker executions.

Defaults can be adjusted with `OUTBOX_POLL_INTERVAL_SECONDS` and `EXPIRY_SWEEP_INTERVAL_SECONDS`; values must be positive and finite. Workers use late acknowledgements and worker-loss redelivery, while the durable outbox remains the source of business events. No new schema migration was needed.
