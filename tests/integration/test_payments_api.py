from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import IdempotencyKey, Inventory, Order, Outbox, Payment, WebhookEvent
from app.schemas import PaymentWebhook
from app.services import idempotency, webhooks
from conftest import signed_payload

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
OWNER = {"X-Customer-Id": "buyer"}


async def create_order(client):
    response = await client.post("/orders", headers={**OWNER, "Idempotency-Key": str(uuid4())},
        json={"items": [{"product_id": 1, "quantity": 2}]})
    assert response.status_code == 201, response.text
    return response.json()


async def start(client, order, key="pay-1"):
    return await client.post(f'/orders/{order["id"]}/pay', headers={**OWNER, "Idempotency-Key": key})


def callback(payment, kind="payment.succeeded", **changes):
    return {"event_id": str(uuid4()), "payment_id": payment["payment_id"],
        "gateway_ref": payment["gateway_ref"], "type": kind,
        "amount_paise": payment["amount_paise"], **changes}


async def send(client, payload, **options):
    raw, headers = signed_payload(payload, **options)
    return await client.post("/webhooks/payment", content=raw, headers=headers)


def inspect_state(engine):
    with engine.connect() as connection:
        return {
            "orders": connection.execute(select(Order.id, Order.status).order_by(Order.id)).all(),
            "payments": connection.execute(select(Payment.id, Payment.status, Payment.gateway_ref, Payment.refund_required).order_by(Payment.id)).all(),
            "stock": connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one(),
            "events": connection.execute(select(Outbox.event_type).order_by(Outbox.event_type)).scalars().all(),
            "webhooks": connection.scalar(select(func.count()).select_from(WebhookEvent)),
        }


@pytest.mark.parametrize(("kind", "status", "stock", "payment_status"), [
    ("payment.succeeded", "PAID", (18, 0), "SUCCEEDED"),
    ("payment.failed", "PAYMENT_FAILED", (20, 0), "FAILED"),
])
async def test_payment_callback_settles_reservation(api_client, db_engine, kind, status, stock, payment_status):
    order = await create_order(api_client)
    started = await start(api_client, order)
    assert started.status_code == 200, started.text
    assert (await send(api_client, callback(started.json(), kind))).status_code == 200
    saved = inspect_state(db_engine)
    assert saved["orders"][0].status == status
    assert saved["payments"][0].status == payment_status
    assert saved["stock"] == stock
    assert len(saved["events"]) == 2
    assert saved["webhooks"] == 1


async def test_cancel_releases_stock_once(api_client, db_engine):
    order = await create_order(api_client)
    first = await api_client.post(f'/orders/{order["id"]}/cancel', headers=OWNER)
    assert first.status_code == 200
    assert first.json()["status"] == "CANCELLED"
    second = await api_client.post(f'/orders/{order["id"]}/cancel', headers=OWNER)
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "INVALID_STATE"
    saved = inspect_state(db_engine)
    assert saved["stock"] == (20, 0)
    assert saved["events"] == ["order.cancelled", "order.created"]


@pytest.mark.parametrize("operation", ["pay", "cancel"])
async def test_payment_and_cancel_are_owner_only(api_client, db_engine, operation):
    order = await create_order(api_client)
    headers = {"X-Customer-Id": "another-buyer", "Idempotency-Key": "another"}
    denied = await api_client.post(f'/orders/{order["id"]}/{operation}', headers=headers)
    missing = await api_client.post(f'/orders/{uuid4()}/{operation}', headers=headers)
    assert denied.status_code == missing.status_code == 404
    assert denied.json() == missing.json()
    assert inspect_state(db_engine)["payments"] == []
    assert inspect_state(db_engine)["stock"] == (18, 2)


@pytest.mark.parametrize("condition", ["cancelled", "expired", "paid"])
async def test_invalid_state_cannot_start_new_payment_or_cancel_paid_order(api_client, db_engine, condition):
    order = await create_order(api_client)
    if condition == "cancelled":
        await api_client.post(f'/orders/{order["id"]}/cancel', headers=OWNER)
    elif condition == "expired":
        with db_engine.begin() as connection:
            connection.execute(update(Order).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    else:
        paid = (await start(api_client, order)).json()
        await send(api_client, callback(paid))
        response = await api_client.post(f'/orders/{order["id"]}/cancel', headers=OWNER)
        assert response.status_code == 409
        assert inspect_state(db_engine)["stock"] == (18, 0)
        return
    response = await start(api_client, order)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATE"
    assert inspect_state(db_engine)["payments"] == []


async def test_pay_requires_key_and_rejects_unknown_fields(api_client, db_engine):
    order = await create_order(api_client)
    path = f'/orders/{order["id"]}/pay'
    missing = await api_client.post(path, headers=OWNER)
    unknown = await api_client.post(path, headers={**OWNER, "Idempotency-Key": "pay"}, json={"amount_paise": 1})
    assert missing.status_code == unknown.status_code == 422
    assert inspect_state(db_engine)["payments"] == []


async def test_payment_replays_original_key_and_rejects_another_completed_start(api_client, fake_gateway):
    order = await create_order(api_client)
    first = await start(api_client, order)
    replay = await start(api_client, order)
    changed_key = await start(api_client, order, "different-key")
    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    assert changed_key.status_code == 409
    assert changed_key.json()["error"]["code"] == "PAYMENT_ALREADY_STARTED"
    assert len(fake_gateway.calls) == len(fake_gateway.charges) == 1


async def test_gateway_timeout_recovers_same_durable_payment(api_client, db_engine, fake_gateway):
    order = await create_order(api_client)

    def lose_response(*args):
        raise ServiceError("GATEWAY_TIMEOUT", "Response lost", 504)

    fake_gateway.after_charge = lose_response
    first = await start(api_client, order)
    assert first.status_code == 504
    with db_engine.connect() as connection:
        pending = connection.execute(select(Payment.id, Payment.gateway_ref)).one()
        claim = connection.execute(select(IdempotencyKey.response_code).where(IdempotencyKey.endpoint.like("%/pay"))).one()
    assert pending.gateway_ref is None
    assert claim.response_code is None
    fake_gateway.after_charge = None
    retry = await start(api_client, order)
    assert retry.status_code == 200
    assert retry.json()["payment_id"] == str(pending.id)
    assert len(fake_gateway.calls) == 2
    assert len(fake_gateway.charges) == 1


async def test_interruption_before_gateway_call_recovers_after_new_app(api_client, api_app, db_engine, fake_gateway, monkeypatch):
    import httpx
    from app.main import create_app

    order = await create_order(api_client)
    with monkeypatch.context() as patch:
        patch.setattr(fake_gateway, "charge", lambda *args: (_ for _ in ()).throw(RuntimeError("app interrupted")))
        assert (await start(api_client, order)).status_code == 500
    before = inspect_state(db_engine)["payments"][0].id
    restarted = create_app()
    restarted.dependency_overrides.update(api_app.dependency_overrides)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://restarted") as client:
        retry = await start(client, order)
    assert retry.status_code == 200
    assert retry.json()["payment_id"] == str(before)
    assert len(fake_gateway.charges) == 1


async def test_interruption_after_charge_before_final_commit_is_recoverable(api_client, db_engine, fake_gateway, monkeypatch):
    order = await create_order(api_client)
    original = idempotency.save_response

    def fail_final_commit(db, cid, endpoint, key, response):
        original(db, cid, endpoint, key, response)
        raise RuntimeError("Interrupted before final commit")

    with monkeypatch.context() as patch:
        patch.setattr(idempotency, "save_response", fail_final_commit)
        assert (await start(api_client, order)).status_code == 500
    assert inspect_state(db_engine)["payments"][0].gateway_ref is None
    retry = await start(api_client, order)
    assert retry.status_code == 200
    assert len(fake_gateway.calls) == 2 and len(fake_gateway.charges) == 1


async def test_early_callback_preserves_terminal_state_and_gateway_call_holds_no_lock(api_client, db_engine, fake_gateway):
    order = await create_order(api_client)

    def early_callback(payment_id, amount, reference):
        # Fail immediately if the API kept its order lock around the network call.
        with db_engine.begin() as connection:
            connection.execute(select(Order.id).where(Order.id == UUID(order["id"])).with_for_update(nowait=True))
        with Session(db_engine) as session:
            webhooks.process_event(session, PaymentWebhook(
                event_id="early", payment_id=payment_id, gateway_ref=reference,
                type="payment.succeeded", amount_paise=amount,
            ))

    fake_gateway.after_charge = early_callback
    response = await start(api_client, order)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "SUCCEEDED"
    saved = inspect_state(db_engine)
    assert saved["orders"][0].status == "PAID"
    assert saved["payments"][0].status == "SUCCEEDED"
    assert saved["stock"] == (18, 0)


@pytest.mark.parametrize("mismatch", ["amount", "reference"])
async def test_mismatched_signed_callback_is_audited_without_state_change(api_client, db_engine, mismatch):
    payment = (await start(api_client, await create_order(api_client))).json()
    before = inspect_state(db_engine)
    event = callback(payment, **({"amount_paise": 1} if mismatch == "amount" else {"gateway_ref": "wrong-ref"}))
    assert (await send(api_client, event)).status_code == 200
    after = inspect_state(db_engine)
    assert after == {**before, "webhooks": 1}


async def test_unknown_payment_is_acknowledged_and_deduplicated(api_client, db_engine):
    event = {"event_id": "unknown", "payment_id": str(uuid4()), "gateway_ref": "unknown-ref",
        "amount_paise": 100, "type": "payment.succeeded"}
    assert (await send(api_client, event)).status_code == 200
    assert (await send(api_client, event)).status_code == 200
    saved = inspect_state(db_engine)
    assert saved["webhooks"] == 1 and saved["payments"] == [] and saved["stock"] == (20, 0)


async def test_duplicate_and_out_of_order_failure_do_not_change_paid_order(api_client, db_engine):
    payment = (await start(api_client, await create_order(api_client))).json()
    event = callback(payment)
    assert (await send(api_client, event)).status_code == 200
    once = inspect_state(db_engine)
    assert (await send(api_client, event)).status_code == 200
    assert inspect_state(db_engine) == once
    assert (await send(api_client, callback(payment, "payment.failed"))).status_code == 200
    assert inspect_state(db_engine) == {**once, "webhooks": 2}


@pytest.mark.parametrize("terminal", ["CANCELLED", "EXPIRED", "PAYMENT_FAILED"])
async def test_late_success_requires_refund_once_and_never_changes_stock_twice(api_client, db_engine, terminal):
    order = await create_order(api_client)
    payment = (await start(api_client, order)).json()
    if terminal == "CANCELLED":
        await api_client.post(f'/orders/{order["id"]}/cancel', headers=OWNER)
    elif terminal == "EXPIRED":
        with db_engine.begin() as connection:
            connection.execute(update(Order).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    else:
        await send(api_client, callback(payment, "payment.failed"))
    first = callback(payment)
    for event in (first, first, callback(payment)):
        assert (await send(api_client, event)).status_code == 200
    saved = inspect_state(db_engine)
    assert saved["orders"][0].status == terminal
    assert saved["payments"][0].status == "SUCCEEDED"
    assert saved["payments"][0].refund_required is True
    assert saved["stock"] == (20, 0)
    assert saved["events"].count("payment.needs_refund") == 1


@pytest.mark.parametrize("raw", [b"{", b"{}", b'{"unexpected":true}'])
async def test_signature_verification_precedes_signed_payload_validation(api_client, db_engine, raw):
    invalid_signature = await api_client.post("/webhooks/payment", content=raw)
    assert invalid_signature.status_code == 401
    signed_raw, headers = signed_payload({}, raw=raw)
    invalid_payload = await api_client.post("/webhooks/payment", content=signed_raw, headers=headers)
    assert invalid_payload.status_code == 422
    assert invalid_payload.json()["error"]["code"] == "VALIDATION_ERROR"
    assert inspect_state(db_engine)["webhooks"] == 0


async def test_webhook_failure_rolls_back_event_claim_and_all_changes(api_client, db_engine, monkeypatch):
    from app.services import outbox

    payment = (await start(api_client, await create_order(api_client))).json()
    event = callback(payment)
    before = inspect_state(db_engine)
    with monkeypatch.context() as patch:
        patch.setattr(outbox, "record_event", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("outbox interrupted")))
        assert (await send(api_client, event)).status_code == 500
    assert inspect_state(db_engine) == before
    assert (await send(api_client, event)).status_code == 200
    assert inspect_state(db_engine)["stock"] == (18, 0)


async def test_reference_owned_by_another_payment_cannot_settle_order(api_client, db_engine):
    first = (await start(api_client, await create_order(api_client))).json()
    second = (await start(api_client, await create_order(api_client), "pay-2")).json()
    before = inspect_state(db_engine)
    assert (await send(api_client, callback(second, gateway_ref=first["gateway_ref"]))).status_code == 200
    assert inspect_state(db_engine) == {**before, "webhooks": 1}
