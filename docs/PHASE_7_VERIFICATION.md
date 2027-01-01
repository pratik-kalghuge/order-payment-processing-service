# Phase 7 verification

**Status: complete.** A clean committed checkout built and started the complete stack, passed all 179 tests, and completed the real smoke flow including scheduled expiry. All seven implementation phases are complete.

## Clean-checkout evidence

Verification used a new local Git clone of committed source, fast-forwarded to implementation/test revision `6f6cc1e`. It had no copied virtual environment, development `.env`, or existing database/gateway volume. A unique Compose project and separate host ports isolated it from the existing development project.

Its environment was derived from `.env.example`, with a generated private webhook secret and accelerated demonstration settings: one-minute order TTL, one-second delivery/expiry intervals, and a short successful gateway callback delay. No manual database schema or deadline edits were needed for startup or the smoke flow.

Executed:

```powershell
docker compose -p VERIFICATION_PROJECT up --build -d --wait --wait-timeout 120
docker compose -p VERIFICATION_PROJECT --profile test run --build --rm tests
docker compose -p VERIFICATION_PROJECT exec -T api python scripts/smoke_test.py --check-expiry --expiry-timeout 90
```

`VERIFICATION_PROJECT` represents the uniquely generated temporary project. Default everyday configuration remains a 15-minute TTL, 2-second delivery poll, and 60-second expiry sweep.

## Results

- Migrations and all five seeded products were created automatically on a fresh database volume.
- API, PostgreSQL, Redis, gateway, consumer, worker, and beat became healthy; the migration runner exited with code 0.
- The complete suite passed **179 tests**, with no skipped tests or warnings: 53 unit, 20 concurrency/transaction, and 106 database/HTTP/broker integration tests.
- Configured-TTL and scheduler checks work with nondefault environment values; tests no longer assume the deployment uses default intervals.
- Smoke checks passed order/payment replay, changed-request rejection, ownership, missing-key validation, invalid-signature rejection, signed payment completion, cancellation, and consumer receipts.
- An API-created unpaid order expired through beat and the real worker after its normal one-minute deadline, without editing that deadline in PostgreSQL.
- Final orders were exactly one PAID, one CANCELLED, and one EXPIRED.
- All **six outbox events were SENT** and matched **six unique consumer receipts**.
- Inventory had **194 available units and zero reserved**, consistent with consuming one paid unit and releasing the cancelled/expired reservations.
- Test cleanup left zero generated schemas and zero other connections to `orders_test`.

## Cleanup and handover

The uniquely named verification project's containers, network, and two disposable named volumes were removed after checking results. Its generated clone directory was removed only after validating its absolute path. Existing development volumes were preserved.

The development stack remains available through the normal README commands. Test profile services can be stopped separately. The repository excludes real environment secrets, virtual environments, generated databases, and logs.

Handover artifacts:

- [README](../README.md): startup, API, smoke examples, configuration, and scope.
- [Runbook](RUNBOOK.md): operations, event recovery, tests, expiry, and data retention.
- [Architecture](ARCHITECTURE.md) and [design decisions](DESIGN_DECISIONS.md): locking, payment recovery, at-least-once delivery, and scaling tradeoffs.
- [Phase plan](../PROJECT_PLAN.md): all phases complete and original acceptance gates.

## Scope

This remains a local demonstration: no real authentication, payment provider, actual refund execution, signup, or frontend. Consumer deduplication is in memory and resets on restart. Durable consumer deduplication, reconciliation, metrics, CI, and a fulfilment endpoint remain optional extensions.
