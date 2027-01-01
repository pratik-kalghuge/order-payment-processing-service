# Phase 7 verification

**In progress.** Application implementation and the complete automated suite pass. Clean-checkout startup, scheduled expiry through beat, and final handover checks are the remaining verification steps.

## Completed so far

- The complete PostgreSQL/Redis/HTTP/unit/concurrency suite passes **179 tests**.
- `scripts/smoke_test.py` checks order/payment replay, validation and ownership failures, signed payment completion, cancellation, and consumer receipts.
- The optional expiry check waits for beat and the worker to expire an order through normal API-created deadlines.
- [Design decisions](DESIGN_DECISIONS.md) explain locking, payment recovery, outbox guarantees, batch transactions, and scaling limits.
- [Runbook](RUNBOOK.md) documents startup, tests, worker operations, event recovery, expiry, gateway modes, and data retention.

## Clean-checkout verification

Pending. It will use a new local clone of the committed source, an environment derived from `.env.example`, a unique Compose project, disposable database/gateway volumes, and separate host ports. Existing development volumes will not be removed.

## Scope

The final version remains a local demonstration: no real authentication, payment provider, refund execution, signup, or frontend. Durable consumer deduplication, reconciliation, metrics, CI, and a fulfilment endpoint remain optional extensions.
