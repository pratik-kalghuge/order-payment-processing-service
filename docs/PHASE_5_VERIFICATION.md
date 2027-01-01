# Phase 5 verification

**Status: complete.** All 155 tests passed, including sixteen concurrency/transaction tests and five real HTTP gateway tests using isolated PostgreSQL 16. The tested API and durable gateway are running locally, and live deployment checks passed.

## Delivered

- Locked order transitions and owner-only cancellation with one stock release.
- Durable payment initiation across two database transactions and an unlocked gateway call.
- Required payment idempotency keys, persisted request hashes, original-response replay, and recovery from unfinished claims.
- A mock gateway with persistent charge deduplication and pending callback recovery across restarts.
- Raw-body HMAC/timestamp verification before callback parsing, followed by thread-pool database processing.
- Atomic callback event claims, amount/reference checks, payment/order updates, inventory settlement, and events.
- One logical refund-needed event for late successful payments using a durable `refund_required` flag.
- Migration `0003_payment_refund_tracking`, Compose gateway service and volume, settings examples, and API version `0.5.0`.

The payment API accepts no body or an empty object. Prices and amounts are determined by the order. A new payment start requires an unexpired pending order. There is one payment attempt per order.

## Verification performed

```powershell
docker compose --profile test run --build --rm tests
```

**155 passed in the Linux Python 3.12 image**, with no skipped tests or warnings:

| Group | Tests |
| --- | --- |
| Coordinated concurrency and transaction scenarios | 16 |
| Foundation database/migration checks | 18 |
| Real HTTP API/gateway scenarios | 5 |
| Existing order-idempotency API scenarios | 12 |
| Existing order API scenarios | 33 |
| Payment/cancellation/webhook API scenarios | 26 |
| Unit contracts, state transitions, signatures, gateway client, durable store | 45 |

This adds 67 tests to Phase 4. Database tests run in generated schemas in `orders_test`. Gateway HTTP tests use temporary SQLite files and temporary localhost ports with two real Uvicorn servers. No successful create/payment test uses development data.

## Recovery and transaction evidence

- A gateway accepting a charge and losing its response leaves one initiated payment and an unfinished key claim. Retrying uses the same payment ID and creates no second charge.
- An interruption before the network call can recover in a new application instance from persisted state.
- An interruption after gateway charging and response storage but before the second commit rolls back only finalization; a retry recovers the existing charge.
- An early success callback can lock the order while the initiation call is outside its transaction, then settle stock. Finalization preserves the succeeded state.
- Ten concurrent starts using the same key, and ten using different keys before a reference exists, all share one payment and one gateway charge.
- Cancellation completes while a gateway call is paused, proving the order lock is not retained during the network phase. Later success records refund attention without changing cancelled stock again.
- Success/cancellation and success/failure races settle the reservation once. Ten duplicate callbacks produce one state change.
- A failure during callback outbox insertion rolls back the callback's deduplication claim and all business changes. Repeating the event then succeeds once.

## Signature and callback evidence

- HMAC interoperability uses the documented `timestamp + '.' + original_raw_body` format.
- Missing, malformed, nonnumeric, excessively long, incorrect, old, and future headers fail with 401; raw-body whitespace changes invalidate the signature.
- Signature checks precede parsing. Validly signed malformed JSON or schema-invalid bodies return the standard 422 envelope.
- Duplicate IDs do not repeat stock movement. Failure after success preserves `PAID` and `SUCCEEDED`.
- Amount/reference mismatches and unknown payments return 200 and retain an audit event without business changes.
- A reference associated with another payment cannot settle an order.
- Late successes after cancellation, overdue expiry, or payment failure record one refund-needed event, even across distinct callback IDs.

## Gateway evidence

Real HTTP tests cover success, failure, duplicate, and stale modes. Stale mode sends a correctly signed success after cancellation. A separate restart test stops the gateway with an undelivered charge, recreates its app using the same SQLite file, replays the charge ID, and observes the pending callback complete without a second charge.

The Compose gateway uses `/data/charges.sqlite3` on the named `gateway_data` volume. Its startup callback loop resumes pending work; delivery errors retry with the same event ID and a fresh signature. New settings do not rewrite the mode of an existing charge. The simulator is intended for a single service instance and requires its volume to retain deduplication history.

## Resolved policies

- Payment idempotency claims are allowed to have unfinished responses while the gateway outcome is unknown. They are committed atomically with the initial payment and are recovered through the concrete order/payment endpoint.
- A different key can recover the same initiated attempt until a reference is recorded. After that it receives `PAYMENT_ALREADY_STARTED`; the matching completed key still replays.
- Matching pending attempts can finish after cancellation/expiry. Their late successful callback triggers refund attention; they never re-reserve stock.
- Unknown or mismatched signed callbacks are terminally acknowledged for this demo, audited, and logged. Their event IDs remain deduplicated.
- A signed callback can bind an unassigned reference before finalization if it is not assigned to another payment. Subsequent references must match.
- `refund_required` is persisted under the order lock, so repeated success notifications do not create repeated logical refund events. Actual refund execution remains out of scope.
- Callbacks expire overdue pending orders inline. The scheduled abandoned-order sweep is reserved for Phase 6.

## Live runtime

- Compose configuration validated, and `docker compose up -d --no-build` started the tested API and gateway image.
- Migration `0003_payment_refund_tracking` applied successfully to the development database; the migration runner exited with code 0.
- `/health`, `/products`, `/docs`, and `/openapi.json` returned HTTP 200. OpenAPI reports version `0.5.0` and all seven application paths.
- Missing-order payment and cancellation requests returned the standard owner-safe 404 response.
- An unsigned webhook returned 401; the same schema-invalid body with a valid signature returned 422, confirming live signature verification precedes parsing.
- The API container reached `http://gateway:9000/health` successfully.
- API and gateway share a generated local webhook secret in the untracked `.env`; an existing nonplaceholder value would have been preserved. Its value was not printed.
- Development data remains at zero orders, payments, callbacks, outbox events, and mock gateway charges, with 195 available units and zero reserved units.
- Test cleanup left zero generated schemas and zero other connections to `orders_test`. The disposable test database is stopped.
- API, gateway, development PostgreSQL, and Redis are healthy and left running.

API port remains 8000, development PostgreSQL 55432, and test PostgreSQL 55433 when running. The gateway has no published host port.

## Next milestone

Phase 6: Celery beat/worker, outbox delivery with retry/dead-letter state, a deduplicating mock consumer, and automatic unpaid-order expiry. Recorded events currently remain pending in PostgreSQL.
