"""Observe real PostgreSQL contention rather than relying on scheduling luck."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from threading import Event, Lock
from threading import Barrier, local
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import Engine, create_engine, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import ServiceError
from app.main import create_app
from app.models import IdempotencyKey, Inventory, Order, OrderItem, Outbox, Payment, WebhookEvent
from app.schemas import OrderCreate
from app.services import orders, outbox
from app.services import expiry, webhooks
from app.schemas import PaymentWebhook
from app.services.gateway import get_gateway
from conftest import FakeGateway, signed_payload

pytestmark = [pytest.mark.integration, pytest.mark.concurrency, pytest.mark.anyio]
SEED_STOCK = {1: 20, 2: 50, 3: 15, 4: 100, 5: 10}


@pytest.fixture
def concurrent_engine(db_engine):
    # Keep the root fixture's disposable schema, but allow all 20 requests plus
    # the lock holder and observer to have physical connections simultaneously.
    with db_engine.connect() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
    engine = create_engine(
        db_engine.url,
        isolation_level="READ COMMITTED",
        pool_size=24,
        max_overflow=0,
        pool_timeout=3,
        connect_args={
            "connect_timeout": 5,
            "options": (
                f"-csearch_path={schema} -clock_timeout=15s "
                "-cstatement_timeout=20s -cidle_in_transaction_session_timeout=30s"
            ),
        },
    )
    try:
        yield engine
    finally:
        engine.dispose()


@dataclass
class ConcurrentAPI:
    engine: Engine
    client: httpx.AsyncClient
    application: FastAPI
    backends: dict[str, int] = field(default_factory=dict)
    mutex: Lock = field(default_factory=Lock)

    def request_backends(self, customers):
        with self.mutex:
            return {customer: self.backends[customer] for customer in customers if customer in self.backends}


@pytest.fixture
async def concurrent_api(concurrent_engine):
    application = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        api = ConcurrentAPI(concurrent_engine, client, application)

        def independent_session(request: Request):
            with concurrent_engine.connect() as connection:
                # Access the driver's PID without issuing SQL or autobeginning a
                # transaction. The service remains the owner of Session.begin().
                pid = connection.connection.driver_connection.info.backend_pid
                with api.mutex:
                    request_id = request.headers.get("X-Test-Request-Id", request.headers.get("X-Customer-Id", "webhook"))
                    api.backends[request_id] = pid
                with Session(connection, autoflush=False, expire_on_commit=False) as session:
                    yield session

        application.dependency_overrides[get_db] = independent_session
        async with application.router.lifespan_context(application):
            yield api


def set_stock(engine, **stock):
    initial = {**SEED_STOCK, **{int(pid): quantity for pid, quantity in stock.items()}}
    with engine.begin() as connection:
        for pid, available in initial.items():
            connection.execute(update(Inventory).where(Inventory.product_id == pid).values(
                available=available, reserved=0,
            ))
    return initial


def launch_requests(api, requests, *, customer_id=None, idempotency_key=None):
    gate = asyncio.Event()

    async def submit(request_id, items):
        await gate.wait()
        return await api.client.post(
            "/orders", headers={
                "X-Customer-Id": customer_id or request_id,
                "Idempotency-Key": idempotency_key or f"create-{request_id}",
                "X-Test-Request-Id": request_id,
            }, json={"items": items},
        )

    tasks = {
        customer: asyncio.create_task(submit(customer, items))
        for customer, items in requests.items()
    }
    gate.set()
    return tasks


async def drain_requests(tasks):
    if tasks:
        # Database lock/statement limits also bound synchronous thread-pool work.
        await asyncio.wait_for(asyncio.gather(*tasks.values(), return_exceptions=True), timeout=25)


async def wait_until_blocked(api, customers):
    deadline = asyncio.get_running_loop().time() + 8
    recorded, blocked = {}, set()
    with api.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while asyncio.get_running_loop().time() < deadline:
            recorded = api.request_backends(customers)
            pids = set(recorded.values())
            if pids:
                blocked = set(observer.scalars(text(
                    "SELECT pid FROM pg_stat_activity WHERE pid = ANY(:pids) "
                    "AND wait_event_type = 'Lock' "
                    "AND cardinality(pg_blocking_pids(pid)) > 0"
                ), {"pids": sorted(pids)}).all())
            if len(recorded) == len(customers) and len(pids) == len(customers) and blocked == pids:
                return
            await asyncio.sleep(0.02)
    pytest.fail(f"Requests did not overlap at a database lock: backends={recorded}, blocked={blocked}")


@asynccontextmanager
async def blocked_orders(api, requests, product_ids, **request_options):
    tasks = {}
    try:
        with api.engine.begin() as blocker:
            blocker.execute(
                select(Inventory).where(Inventory.product_id.in_(product_ids))
                .order_by(Inventory.product_id).with_for_update()
            ).all()
            tasks = launch_requests(api, requests, **request_options)
            await wait_until_blocked(api, list(requests))
            yield tasks
        # The controlling transaction releases its locks before tasks are joined.
    finally:
        await drain_requests(tasks)


def audit_committed_state(api, responses, initial, *, check_locks=True):
    successful = {customer: response.json() for customer, response in responses.items() if response.status_code == 201}
    with api.engine.begin() as connection:
        # NOWAIT also detects a transaction that leaked inventory locks after a response.
        stock_query = (
            select(Inventory.product_id, Inventory.available, Inventory.reserved)
            .order_by(Inventory.product_id)
        )
        if check_locks:
            stock_query = stock_query.with_for_update(nowait=True)
        stock = connection.execute(stock_query).all()
        committed_orders = connection.execute(select(Order.__table__)).mappings().all()
        items = connection.execute(select(OrderItem.__table__)).mappings().all()
        events = connection.execute(select(Outbox.__table__)).mappings().all()
        keys = connection.execute(select(IdempotencyKey.__table__)).mappings().all()

    by_order = {str(row["id"]): row for row in committed_orders}
    assert set(by_order) == {body["id"] for body in successful.values()}
    assert len(by_order) == len(successful)
    assert len(events) == len(successful)
    assert len(keys) == len(successful)
    assert all(key["response_code"] == 201 and key["response_body"]["id"] in by_order for key in keys)
    assert {event["payload"]["order_id"] for event in events} == set(by_order)
    quantities = Counter()
    for customer, body in successful.items():
        order = by_order[body["id"]]
        order_items = [item for item in items if item["order_id"] == order["id"]]
        assert order["customer_id"] == customer
        assert order["status"] == "PENDING_PAYMENT"
        assert order["total_paise"] == body["total_paise"] == sum(
            item["quantity"] * item["unit_price_paise"] for item in order_items
        )
        for item in order_items:
            quantities[item["product_id"]] += item["quantity"]
    assert {pid: (available, reserved) for pid, available, reserved in stock} == {
        pid: (available - quantities[pid], quantities[pid]) for pid, available in initial.items()
    }
    assert all(available >= 0 and reserved >= 0 for _, available, reserved in stock)
    assert all(event["event_type"] == "order.created" and event["status"] == "PENDING" for event in events)


async def test_twenty_orders_for_five_units_do_not_oversell(concurrent_api):
    api = concurrent_api
    initial = set_stock(api.engine, **{"1": 5})
    requests = {f"buyer-{index}": [{"product_id": 1, "quantity": 1}] for index in range(20)}
    async with blocked_orders(api, requests, [1]) as tasks:
        assert len(set(api.request_backends(requests).values())) == 20
    responses = {customer: task.result() for customer, task in tasks.items()}
    assert Counter(response.status_code for response in responses.values()) == {201: 5, 409: 15}
    assert all(response.json()["error"]["code"] == "INSUFFICIENT_STOCK" for response in responses.values() if response.status_code == 409)
    audit_committed_state(api, responses, initial)
    with api.engine.connect() as connection:
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (0, 5)


@pytest.mark.parametrize("available", [5, 20])
async def test_opposite_item_ordering_finishes_without_deadlock(concurrent_api, available):
    api = concurrent_api
    initial = set_stock(api.engine, **{"1": available, "2": available})
    forward = [{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 1}]
    requests = {f"pair-{index}": forward if index % 2 == 0 else list(reversed(forward)) for index in range(20)}
    async with blocked_orders(api, requests, [1]) as tasks:
        assert len(set(api.request_backends(requests).values())) == 20
    responses = {customer: task.result() for customer, task in tasks.items()}
    statuses = Counter(response.status_code for response in responses.values())
    assert statuses[201] == available
    assert statuses[409] == 20 - available
    assert set(statuses) <= {201, 409}  # A deadlock or timeout would return 500.
    audit_committed_state(api, responses, initial)


async def test_reversed_input_locks_lower_product_before_waiting_for_higher(concurrent_api):
    api = concurrent_api
    requests = {"reversed": [{"product_id": 2, "quantity": 1}, {"product_id": 1, "quantity": 1}]}
    async with blocked_orders(api, requests, [2]) as tasks:
        # While the request waits on product 2, it must already own product 1.
        with api.engine.connect() as probe:
            with pytest.raises(OperationalError) as failure:
                probe.execute(select(Inventory).where(Inventory.product_id == 1).with_for_update(nowait=True))
            assert failure.value.orig.sqlstate == "55P03"  # lock_not_available
            probe.rollback()
    responses = {customer: task.result() for customer, task in tasks.items()}
    assert responses["reversed"].status_code == 201
    audit_committed_state(api, responses, SEED_STOCK)


async def test_failed_writer_releases_stock_and_locks_for_waiting_order(concurrent_api, monkeypatch):
    api = concurrent_api
    initial = set_stock(api.engine, **{"1": 1})
    inserted, release = Event(), Event()
    original = outbox.record_order_created

    def fail_after_flush(db, order, items):
        original(db, order, items)
        if order.customer_id == "failed-writer":
            db.flush()
            inserted.set()
            if not release.wait(timeout=10):
                raise RuntimeError("Test did not release the failed writer")
            raise RuntimeError("Injected failure after flushing the complete order")

    monkeypatch.setattr(outbox, "record_order_created", fail_after_flush)
    tasks = launch_requests(api, {"failed-writer": [{"product_id": 1, "quantity": 1}]})
    try:
        assert await asyncio.to_thread(inserted.wait, 5), "Writer did not reach the failure point"
        tasks.update(launch_requests(api, {"waiting-buyer": [{"product_id": 1, "quantity": 1}]}))
        await wait_until_blocked(api, ["waiting-buyer"])
        # Flushed but uncommitted writes remain invisible to a different connection.
        audit_committed_state(api, {}, initial, check_locks=False)
    finally:
        release.set()
        await drain_requests(tasks)
    responses = {customer: task.result() for customer, task in tasks.items()}
    assert responses["failed-writer"].status_code == 500
    assert responses["failed-writer"].json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert responses["waiting-buyer"].status_code == 201
    audit_committed_state(api, responses, initial)


async def test_reused_session_refreshes_stock_changed_by_another_request(concurrent_api):
    api = concurrent_api
    initial = set_stock(api.engine, **{"1": 5})
    with Session(api.engine, autoflush=False, expire_on_commit=False) as reused:
        cached = reused.get(Inventory, 1)
        assert cached.available == 5
        reused.commit()  # The identity map deliberately retains its old values.
        winner = await api.client.post("/orders", headers={"X-Customer-Id": "first-buyer", "Idempotency-Key": "first"}, json={
            "items": [{"product_id": 1, "quantity": 4}],
        })
        assert winner.status_code == 201
        assert cached.available == 5  # The Python object has not refreshed itself.
        with pytest.raises(ServiceError) as rejected:
            orders.create_order(reused, "stale-buyer", OrderCreate(items=[{"product_id": 1, "quantity": 2}]), 15, "stale")
        assert rejected.value.code == "INSUFFICIENT_STOCK"
        assert not reused.in_transaction()
    audit_committed_state(api, {"first-buyer": winner}, initial)


async def test_session_can_be_reused_after_failed_multi_item_transaction(concurrent_api):
    api = concurrent_api
    with Session(api.engine, autoflush=False, expire_on_commit=False) as reused:
        invalid = OrderCreate(items=[{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 51}])
        with pytest.raises(ServiceError):
            orders.create_order(reused, "rejected", invalid, 15, "retry")
        assert not reused.in_transaction()
        valid = OrderCreate(items=[{"product_id": 1, "quantity": 1}])
        created = orders.create_order(reused, "recovered", valid, 15, "retry")
        assert not reused.in_transaction()
    response = httpx.Response(created.status_code, json=created.body)
    audit_committed_state(api, {"recovered": response}, SEED_STOCK)


async def test_ten_concurrent_duplicates_create_one_order(concurrent_api):
    api = concurrent_api
    requests = {f"duplicate-{index}": [{"product_id": 1, "quantity": 1}] for index in range(10)}
    async with blocked_orders(
        api, requests, [1], customer_id="same-buyer", idempotency_key="same-key",
    ) as tasks:
        assert len(set(api.request_backends(requests).values())) == 10
    responses = [task.result() for task in tasks.values()]
    assert all(response.status_code == 201 for response in responses)
    assert all(response.json() == responses[0].json() for response in responses)
    audit_committed_state(api, {"same-buyer": responses[0]}, SEED_STOCK)


async def test_concurrent_changed_body_with_same_key_has_one_winner(concurrent_api):
    api = concurrent_api
    requests = {
        "quantity-one": [{"product_id": 1, "quantity": 1}],
        "quantity-two": [{"product_id": 1, "quantity": 2}],
    }
    async with blocked_orders(
        api, requests, [1], customer_id="same-buyer", idempotency_key="same-key",
    ) as tasks:
        assert len(set(api.request_backends(requests).values())) == 2
    responses = {request_id: task.result() for request_id, task in tasks.items()}
    assert Counter(response.status_code for response in responses.values()) == {201: 1, 422: 1}
    winner = next(response for response in responses.values() if response.status_code == 201)
    rejected = next(response for response in responses.values() if response.status_code == 422)
    assert rejected.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    audit_committed_state(api, {"same-buyer": winner}, SEED_STOCK)


async def test_waiting_duplicate_claims_key_when_original_transaction_rolls_back(concurrent_api, monkeypatch):
    api = concurrent_api
    inserted, release = Event(), Event()
    original = outbox.record_order_created

    def fail_first_writer(db, order, items):
        original(db, order, items)
        if not inserted.is_set():
            db.flush()
            inserted.set()
            if not release.wait(timeout=10):
                raise RuntimeError("Test did not release the original request")
            raise RuntimeError("Injected first-request rollback")

    monkeypatch.setattr(outbox, "record_order_created", fail_first_writer)
    options = {"customer_id": "same-buyer", "idempotency_key": "same-key"}
    tasks = launch_requests(api, {"original": [{"product_id": 1, "quantity": 2}]}, **options)
    try:
        assert await asyncio.to_thread(inserted.wait, 5)
        tasks.update(launch_requests(api, {"retry": [{"product_id": 1, "quantity": 2}]}, **options))
        await wait_until_blocked(api, ["retry"])
        audit_committed_state(api, {}, SEED_STOCK, check_locks=False)
    finally:
        release.set()
        await drain_requests(tasks)
    failed, retry = tasks["original"].result(), tasks["retry"].result()
    assert failed.status_code == 500
    assert retry.status_code == 201
    audit_committed_state(api, {"same-buyer": retry}, SEED_STOCK)


async def payment_order(api):
    response = await api.client.post("/orders", headers={
        "X-Customer-Id": "payment-buyer", "Idempotency-Key": "create-payment-order",
    }, json={"items": [{"product_id": 1, "quantity": 2}]})
    assert response.status_code == 201
    return response.json()


def launch_actions(api, actions):
    gate = asyncio.Event()

    async def submit(label, action):
        await gate.wait()
        return await api.client.post(action["path"], headers={"X-Test-Request-Id": label, **action["headers"]},
            content=action.get("content"))

    tasks = {label: asyncio.create_task(submit(label, action)) for label, action in actions.items()}
    gate.set()
    return tasks


def event_action(payment, event_id, kind="payment.succeeded"):
    raw, headers = signed_payload({"event_id": event_id, "payment_id": payment["payment_id"],
        "gateway_ref": payment["gateway_ref"], "amount_paise": payment["amount_paise"], "type": kind})
    return {"path": "/webhooks/payment", "headers": headers, "content": raw}


@pytest.mark.parametrize("same_key", [True, False])
async def test_concurrent_payment_starts_share_one_charge(concurrent_api, same_key):
    api, gateway = concurrent_api, FakeGateway()
    api.application.dependency_overrides[get_gateway] = lambda: gateway
    order = await payment_order(api)
    all_entered, release = Event(), Event()

    def hold_network(*args):
        with gateway.mutex:
            if len(gateway.calls) == 10:
                all_entered.set()
        if not release.wait(10):
            raise RuntimeError("Network barrier not released")

    gateway.after_charge = hold_network
    actions = {f"pay-{index}": {"path": f'/orders/{order["id"]}/pay', "headers": {
        "X-Customer-Id": "payment-buyer", "Idempotency-Key": "shared" if same_key else f"key-{index}",
    }} for index in range(10)}
    tasks = launch_actions(api, actions)
    try:
        assert await asyncio.to_thread(all_entered.wait, 5), "Payment requests did not reach the unlocked network phase"
        assert len(set(api.request_backends(actions).values())) == 10
        with api.engine.connect() as connection:
            assert len(connection.execute(select(Payment.id)).all()) == 1
            claims = connection.execute(select(IdempotencyKey.response_code).where(IdempotencyKey.endpoint.like("%/pay"))).all()
            assert len(claims) == (1 if same_key else 10)
            assert all(row.response_code is None for row in claims)
    finally:
        release.set()
        await drain_requests(tasks)
    responses = [task.result() for task in tasks.values()]
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json() == responses[0].json() for response in responses)
    assert len(gateway.charges) == 1


@pytest.mark.parametrize("scenario", ["duplicate", "cancel", "success_failure"])
async def test_callback_races_preserve_one_stock_settlement(concurrent_api, scenario):
    api, gateway = concurrent_api, FakeGateway()
    api.application.dependency_overrides[get_gateway] = lambda: gateway
    order = await payment_order(api)
    started = await api.client.post(f'/orders/{order["id"]}/pay', headers={
        "X-Customer-Id": "payment-buyer", "Idempotency-Key": "pay",
    })
    assert started.status_code == 200
    payment = started.json()
    if scenario == "duplicate":
        actions = {f"callback-{i}": event_action(payment, "same-event") for i in range(10)}
    elif scenario == "cancel":
        actions = {"success": event_action(payment, "success"), "cancel": {
            "path": f'/orders/{order["id"]}/cancel', "headers": {"X-Customer-Id": "payment-buyer"},
        }}
    else:
        actions = {"success": event_action(payment, "success"), "failure": event_action(payment, "failure", "payment.failed")}
    tasks = {}
    try:
        with api.engine.begin() as blocker:
            blocker.execute(select(Order.id).where(Order.id == UUID(order["id"])).with_for_update())
            tasks = launch_actions(api, actions)
            await wait_until_blocked(api, list(actions))
    finally:
        await drain_requests(tasks)
    results = {label: task.result() for label, task in tasks.items()}
    if scenario == "cancel":
        assert results["cancel"].status_code in {200, 409}
        assert results["success"].status_code == 200
    else:
        assert all(response.status_code == 200 for response in results.values())
    with api.engine.connect() as connection:
        status = connection.scalar(select(Order.status))
        stock = connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one()
        refund = connection.scalar(select(Payment.refund_required))
        event_types = connection.scalars(select(Outbox.event_type)).all()
        received = len(connection.execute(select(WebhookEvent.event_id)).all())
    assert stock == ((18, 0) if status == "PAID" else (20, 0))
    assert status in ({"PAID", "CANCELLED"} if scenario == "cancel" else {"PAID", "PAYMENT_FAILED"})
    assert refund == (status != "PAID")
    assert event_types.count("payment.needs_refund") == int(refund)
    assert received == (1 if scenario == "duplicate" else (1 if scenario == "cancel" else 2))


async def test_cancellation_can_complete_while_gateway_call_is_in_flight(concurrent_api):
    api, gateway = concurrent_api, FakeGateway()
    api.application.dependency_overrides[get_gateway] = lambda: gateway
    order = await payment_order(api)
    entered, release = Event(), Event()

    def pause(*args):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("Network barrier not released")

    gateway.after_charge = pause
    tasks = launch_actions(api, {"payment": {"path": f'/orders/{order["id"]}/pay', "headers": {
        "X-Customer-Id": "payment-buyer", "Idempotency-Key": "pay",
    }}})
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        cancelled = await asyncio.wait_for(api.client.post(f'/orders/{order["id"]}/cancel',
            headers={"X-Customer-Id": "payment-buyer"}), timeout=5)
        assert cancelled.status_code == 200
    finally:
        release.set()
        await drain_requests(tasks)
    response = tasks["payment"].result()
    assert response.status_code == 200
    action = event_action(response.json(), "late-network-success")
    callback_response = await api.client.post(action["path"], content=action["content"], headers=action["headers"])
    assert callback_response.status_code == 200
    with api.engine.connect() as connection:
        assert connection.scalar(select(Order.status)) == "CANCELLED"
        assert connection.scalar(select(Payment.refund_required)) is True
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (20, 0)


async def test_overlapping_dispatchers_skip_each_others_locked_events(concurrent_api):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    api = concurrent_api
    first, second = uuid4(), uuid4()
    with api.engine.begin() as connection:
        connection.execute(Outbox.__table__.insert(), [
            {"id": first, "event_type": "first", "payload": {}, "created_at": datetime.now(UTC) - timedelta(seconds=2)},
            {"id": second, "event_type": "second", "payload": {}, "created_at": datetime.now(UTC)},
        ])
    entered, release = Event(), Event()
    received = []

    def transport(request):
        import json
        identifier = json.loads(request.content)["id"]
        received.append(identifier)
        if identifier == str(first):
            entered.set()
            assert release.wait(10)
        return httpx.Response(200)

    def deliver():
        with Session(api.engine, autoflush=False) as session:
            return outbox.deliver_due_events(session, "http://consumer", batch_size=1, transport=httpx.MockTransport(transport))

    pending = asyncio.create_task(asyncio.to_thread(deliver))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        other = await asyncio.wait_for(asyncio.to_thread(deliver), timeout=5)
        assert other["sent"] == 1
        with api.engine.connect() as connection:
            assert connection.scalar(select(Outbox.status).where(Outbox.id == second)) == "SENT"
            assert connection.scalar(select(Outbox.status).where(Outbox.id == first)) == "PENDING"
    finally:
        release.set()
        await asyncio.wait_for(pending, timeout=10)
    assert set(received) == {str(first), str(second)} and len(received) == 2


async def test_overlapping_expiry_workers_release_each_order_once(concurrent_api, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    api = concurrent_api
    with Session(api.engine, autoflush=False, expire_on_commit=False) as session:
        for index in range(4):
            products = [1, 2] if index % 2 == 0 else [2, 1]
            orders.create_order(session, "expiry", OrderCreate(items=[{"product_id": pid, "quantity": 1} for pid in products]), 15, str(uuid4()))
    with api.engine.begin() as connection:
        connection.execute(update(Order).values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
    gate, thread_state = Barrier(2, timeout=5), local()
    original = expiry.expire_if_due

    def coordinated(db, order, **kwargs):
        if not getattr(thread_state, "started", False):
            thread_state.started = True
            gate.wait()
        return original(db, order, **kwargs)

    monkeypatch.setattr(expiry, "expire_if_due", coordinated)

    def run():
        with Session(api.engine, autoflush=False) as session:
            return expiry.expire_due_orders(session)

    counts = await asyncio.wait_for(asyncio.gather(asyncio.to_thread(run), asyncio.to_thread(run)), timeout=15)
    assert sum(counts) == 4
    with api.engine.connect() as connection:
        assert connection.scalars(select(Order.status)).all() == ["EXPIRED"] * 4
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (20, 0)
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 2)).one() == (50, 0)
        assert len(connection.scalars(select(Outbox.id).where(Outbox.event_type == "order.expired")).all()) == 4


@pytest.mark.parametrize("rival", ["success", "cancel"])
async def test_expiry_racing_callback_or_cancellation_settles_stock_once(concurrent_api, rival):
    from datetime import UTC, datetime, timedelta

    api, gateway = concurrent_api, FakeGateway()
    api.application.dependency_overrides[get_gateway] = lambda: gateway
    order = await payment_order(api)
    payment = (await api.client.post(f'/orders/{order["id"]}/pay', headers={
        "X-Customer-Id": "payment-buyer", "Idempotency-Key": "pay",
    })).json()
    with api.engine.begin() as connection:
        connection.execute(update(Order).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    gate = Barrier(2, timeout=5)

    def sweep():
        gate.wait()
        with Session(api.engine, autoflush=False) as session:
            return expiry.expire_due_orders(session)

    def compete():
        gate.wait()
        with Session(api.engine, autoflush=False) as session:
            if rival == "success":
                webhooks.process_event(session, PaymentWebhook(event_id="expiry-race", payment_id=payment["payment_id"],
                    gateway_ref=payment["gateway_ref"], type="payment.succeeded", amount_paise=payment["amount_paise"]))
            else:
                try:
                    orders.cancel_order(session, "payment-buyer", UUID(order["id"]))
                except ServiceError as error:
                    assert error.code == "INVALID_STATE"

    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(sweep), asyncio.to_thread(compete)), timeout=15)
    with api.engine.connect() as connection:
        status = connection.scalar(select(Order.status))
        assert status in ({"EXPIRED"} if rival == "success" else {"EXPIRED", "CANCELLED"})
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (20, 0)
        events = connection.scalars(select(Outbox.event_type)).all()
        assert events.count("order.expired") + events.count("order.cancelled") == 1
        assert events.count("payment.needs_refund") == int(rival == "success")
