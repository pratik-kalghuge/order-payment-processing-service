"""Repeatable API/consumer demonstration. Creates isolated demo-customer orders."""

import argparse
from datetime import UTC, datetime
import json
import os
import sys
import time
from uuid import uuid4

import httpx


def report(step: str, **details) -> None:
    print(json.dumps({"step": step, "status": "passed", **details}), flush=True)


def wait_for(check, timeout: float, description: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {description}")


def run(args) -> None:
    customer = "smoke-" + uuid4().hex
    headers = {"X-Customer-Id": customer}
    with httpx.Client(base_url=args.base_url.rstrip("/"), timeout=10) as api, httpx.Client(
        base_url=args.consumer_url.rstrip("/"), timeout=5,
    ) as consumer:
        assert api.get("/health").status_code == consumer.get("/health").status_code == 200
        products = api.get("/products")
        products.raise_for_status()
        product = next((p for p in products.json() if p["available"] >= 2), None)
        if product is None:
            raise RuntimeError("Demo needs a product with at least two available units")
        body = {"items": [{"product_id": product["id"], "quantity": 1}]}

        def create():
            key_headers = {**headers, "Idempotency-Key": uuid4().hex}
            response = api.post("/orders", headers=key_headers, json=body)
            assert response.status_code == 201, response.text
            return response, key_headers

        def lookup(identifier):
            response = api.get(f"/orders/{identifier}", headers=headers)
            response.raise_for_status()
            return response.json()

        def expect_events(identifier, expected):
            def received():
                response = consumer.get("/events", params={"order_id": identifier})
                response.raise_for_status()
                return expected <= {event["event_type"] for event in response.json()}
            wait_for(received, args.timeout, "consumer event delivery")

        created, creation_headers = create()
        order_id = created.json()["id"]
        replay = api.post("/orders", headers=creation_headers, json=body)
        assert replay.status_code == 201 and replay.json() == created.json()
        changed = api.post("/orders", headers=creation_headers,
            json={"items": [{"product_id": product["id"], "quantity": 2}]})
        assert changed.status_code == 422 and changed.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert api.get(f"/orders/{order_id}", headers={"X-Customer-Id": customer + "-other"}).status_code == 404
        assert api.post("/orders", headers=headers, json=body).status_code == 422
        assert api.post("/webhooks/payment", json={}).status_code == 401
        report("creation_replay_validation_and_ownership", order_id=order_id)

        payment_headers = {**headers, "Idempotency-Key": uuid4().hex}
        paid = api.post(f"/orders/{order_id}/pay", headers=payment_headers)
        assert paid.status_code == 200, paid.text
        repeated = api.post(f"/orders/{order_id}/pay", headers=payment_headers)
        assert repeated.status_code == 200 and repeated.json() == paid.json()
        wait_for(lambda: lookup(order_id)["status"] == "PAID", args.timeout, "successful payment callback")
        expect_events(order_id, {"order.created", "order.paid"})
        report("payment_callback_and_event_delivery", payment_id=paid.json()["payment_id"])

        unpaid, _ = create()
        unpaid_id = unpaid.json()["id"]
        cancelled = api.post(f"/orders/{unpaid_id}/cancel", headers=headers)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"
        assert api.post(f"/orders/{unpaid_id}/cancel", headers=headers).status_code == 409
        expect_events(unpaid_id, {"order.created", "order.cancelled"})
        report("cancellation_and_event_delivery", order_id=unpaid_id)

        if args.check_expiry:
            expiring, _ = create()
            expiry_id = expiring.json()["id"]
            remaining = (datetime.fromisoformat(expiring.json()["expires_at"]) - datetime.now(UTC)).total_seconds()
            if remaining >= args.expiry_timeout:
                raise RuntimeError("Expiry deadline exceeds the check timeout; use ORDER_TTL_MINUTES=1 or increase --expiry-timeout")
            print(json.dumps({"step": "scheduled_expiry", "status": "waiting", "order_id": expiry_id,
                "seconds_until_deadline": round(remaining)}), flush=True)
            wait_for(lambda: lookup(expiry_id)["status"] == "EXPIRED", args.expiry_timeout, "scheduled order expiry")
            expect_events(expiry_id, {"order.created", "order.expired"})
            report("scheduled_expiry_and_event_delivery", order_id=expiry_id)
        report("smoke_complete", customer_id=customer, expiry_checked=args.check_expiry)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--consumer-url", default=os.getenv("CONSUMER_URL", "http://localhost:9001"))
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--check-expiry", action="store_true")
    parser.add_argument("--expiry-timeout", type=float, default=150)
    args = parser.parse_args()
    if args.timeout <= 0 or args.expiry_timeout <= 0:
        parser.error("Timeouts must be positive")
    try:
        run(args)
    except (AssertionError, RuntimeError, httpx.HTTPError) as exc:
        print(f"SMOKE FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
