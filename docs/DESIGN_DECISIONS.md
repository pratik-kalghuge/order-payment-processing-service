# Design decisions and tradeoffs

## Inventory uses pessimistic locks

Every reservation locks inventory in ascending product ID order, validates every item, and writes all changes in one transaction. This makes multi-product reservations and stock movement straightforward to explain. An atomic conditional UPDATE is a valid alternative for a single counter; a multi-item order still needs a transaction and failure handling. Optimistic versioning would move contention into retries.

Existing-order writes lock the order first and then sorted inventory rows. SQLAlchemy locking reads refresh retained ORM objects, since a reused session can otherwise keep old quantities. Real PostgreSQL concurrency tests verify overlapping requests; SQLite is not used as a substitute for business locking behavior.

## Order retries are one database transaction

An order request claims `(customer_id, endpoint, key)` before stock locks. Its canonical body/path hash and original response are committed with the order, inventory, and outbox event. A matching duplicate waits for the first claim and replays its committed response. A changed request returns 422. A rollback removes the key as well as business writes.

Completed keys have no cleanup policy in this demo. Replaying creation returns the original snapshot; GET returns the latest order state.

## Payment retries cross a network boundary

A gateway call cannot participate in a PostgreSQL transaction. Payment initiation commits its payment ID and unfinished key claim, releases database locks, calls the gateway with that same payment ID as its key, then completes the saved response in a second transaction. An interruption can therefore recover the same attempt instead of making another charge.

An early signed callback may complete the payment before the initiation call finishes. Finalization re-reads the payment under the order lock and preserves that result. Cancellation can finish during the network call; a later success records refund attention without consuming stock again. `refund_required` prevents repeated logical refund events across distinct notifications. Actual refund execution and reconciliation with a real provider are outside this simulator.

## The outbox is the durable event source

Publishing to Redis or HTTP during the API request would create a dual-write gap: either the database change or the external send could succeed alone. Business events instead commit in the same PostgreSQL transaction as their state change. Beat periodically asks workers to scan those records; Redis transports task notifications and is not the source of business truth.

The dispatcher locks up to 20 due rows with `FOR UPDATE SKIP LOCKED` and sends stable event IDs with a 3-second HTTP timeout. Concurrent dispatchers skip each other's locked rows. A failed delivery increments its failure count, backs off by `2 ** attempts` seconds, and becomes DEAD after eight failures. A non-2xx response is a failure. Small batches and bounded requests limit lock duration; slow consumers can still increase outbox lag.

## Delivery is at least once

If a consumer receives an event and the dispatcher crashes before commit, PostgreSQL still considers the event pending. Repeating that send is necessary to avoid losing it, so consumers must deduplicate by event ID. Retries can reorder events. These guarantees do not imply exactly-once delivery or globally ordered processing.

The mock consumer uses a thread-safe in-memory dictionary. It ignores repeated IDs while that process lives and forgets them on restart. A production consumer needs durable deduplication stored atomically with its own side effects. The gateway separately persists charges and callbacks in its own named volume; deleting that volume also removes its charge deduplication history.

## Expiry commits one order at a time

The sweep selects overdue pending orders with `FOR UPDATE SKIP LOCKED`, then expires each in its own transaction: change state, release stock, insert `order.expired`, commit. Processing at most 100 per sweep bounds the job. Releasing locks between orders avoids accumulating inventory locks in an inconsistent order across several orders in a batch.

Cancellation, payment callbacks, and expiry serialize on the same order row. Selection and deadline evaluation in the sweep use the database transaction clock. If a later order fails, previously expired orders remain committed; a retry handles the remaining pending orders. Callbacks also expire overdue pending orders inline before handling late payment success.

## Scheduler and worker operations

One beat scheduler runs per deployment, with default intervals of 2 seconds for delivery and 60 seconds for expiry. Overlapping worker jobs remain safe through database locks and state checks. Worker children replace inherited database pools after fork. Late acknowledgements and worker-loss redelivery complement the durable outbox, and each new periodic scan can discover outstanding work after broker disruption.

The first scaling constraints are hot product rows, database connections, slow consumer calls holding outbox locks, and the configured sweep/batch throughput. Useful next steps are measuring lock wait and outbox lag, durable consumer deduplication, larger/partitioned delivery capacity, and explicit operational retention policies. Increasing worker count alone cannot remove contention on a popular product.

## Scope and correctness limits

`X-Customer-Id` is a caller identifier, not authentication. Services bind to local development ports. This project has no real payment provider, actual refunds, user signup, or frontend. `FULFILLED` is a valid model state reserved for a future endpoint. The mock services demonstrate failure handling rather than financial-system compliance.

References: [Celery periodic scheduling](https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html), [SQLAlchemy process-safe pools](https://docs.sqlalchemy.org/en/20/core/pooling.html#using-connection-pools-with-multiprocessing-or-os-fork), and [PostgreSQL Read Committed behavior](https://www.postgresql.org/docs/16/transaction-iso.html#XACT-READ-COMMITTED).
