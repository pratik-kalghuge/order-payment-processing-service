import httpx
import pytest
from sqlalchemy import func, select, update

from app.db import get_db
from app.main import create_app
from app.models import IdempotencyKey, Inventory, Order, OrderItem, Outbox, Product
from app.services import idempotency

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
HEADERS = {"X-Customer-Id": "customer-1", "Idempotency-Key": "create-1"}
BODY = {"items": [{"product_id": 1, "quantity": 2}]}


def snapshot(engine):
    with engine.connect() as connection:
        return {
            "stock": connection.execute(select(
                Inventory.product_id, Inventory.available, Inventory.reserved,
            ).order_by(Inventory.product_id)).all(),
            "counts": {
                model.__tablename__: connection.scalar(select(func.count()).select_from(model))
                for model in (Order, OrderItem, Outbox, IdempotencyKey)
            },
        }


@pytest.mark.parametrize("key", [None, "", "   "])
async def test_key_is_required_and_nonblank_without_writes(api_client, db_engine, key):
    headers = {"X-Customer-Id": "customer-1"}
    if key is not None:
        headers["Idempotency-Key"] = key
    before = snapshot(db_engine)
    response = await api_client.post("/orders", headers=headers, json=BODY)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert any(e["loc"][-1] == "Idempotency-Key" for e in error["details"]["errors"])
    assert snapshot(db_engine) == before


async def test_replay_persists_across_app_instances_and_business_changes(api_client, api_app, db_engine):
    body = {"items": [{"product_id": 4, "quantity": 100}]}
    first = await api_client.post("/orders", headers=HEADERS, json=body)
    assert first.status_code == 201, first.text
    with db_engine.begin() as connection:
        connection.execute(update(Product).where(Product.id == 4).values(price_paise=59900))
        connection.execute(update(Order).values(status="PAID"))
        connection.execute(update(Inventory).where(Inventory.product_id == 4).values(reserved=0))
        stored = connection.execute(select(IdempotencyKey.__table__)).mappings().one()
    assert stored["response_code"] == first.status_code
    assert stored["response_body"] == first.json()
    before = snapshot(db_engine)
    restarted = create_app()
    restarted.dependency_overrides[get_db] = api_app.dependency_overrides[get_db]
    async with restarted.router.lifespan_context(restarted):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://restarted") as client:
            replay = await client.post("/orders", headers=HEADERS, json=body)
    assert replay.status_code == first.status_code
    assert replay.json() == first.json()
    assert snapshot(db_engine) == before
    detail = await api_client.get(f'/orders/{first.json()["id"]}', headers={"X-Customer-Id": "customer-1"})
    assert detail.status_code == 200
    assert detail.json()["status"] == "PAID"
    assert replay.json()["status"] == "PENDING_PAYMENT"  # Original response is replayed.


async def test_json_formatting_and_object_key_order_do_not_create_another_order(api_client, db_engine):
    first = await api_client.post("/orders", headers=HEADERS, json=BODY)
    assert first.status_code == 201
    before = snapshot(db_engine)
    replay = await api_client.post(
        "/orders", headers={**HEADERS, "Content-Type": "application/json"},
        content=' { "items" : [ { "quantity": 2, "product_id": 1 } ] } ',
    )
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert snapshot(db_engine) == before


@pytest.mark.parametrize("change", ["quantity", "array_order"])
async def test_changed_request_returns_key_reused_without_writes(api_client, db_engine, change):
    items = [{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 1}]
    first = await api_client.post("/orders", headers=HEADERS, json={"items": items})
    assert first.status_code == 201
    before = snapshot(db_engine)
    changed = [{"product_id": 1, "quantity": 2}, items[1]] if change == "quantity" else list(reversed(items))
    response = await api_client.post("/orders", headers=HEADERS, json={"items": changed})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert snapshot(db_engine) == before
    replay = await api_client.post("/orders", headers=HEADERS, json={"items": items})
    assert replay.json() == first.json()


async def test_same_key_is_isolated_between_customers(api_client, db_engine):
    other_headers = {**HEADERS, "X-Customer-Id": "customer-2"}
    first = await api_client.post("/orders", headers=HEADERS, json=BODY)
    second = await api_client.post("/orders", headers=other_headers, json={"items": [{"product_id": 1, "quantity": 3}]})
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert first.json()["total_paise"] != second.json()["total_paise"]
    replay = await api_client.post("/orders", headers=HEADERS, json=BODY)
    assert replay.json() == first.json()
    assert snapshot(db_engine)["counts"] == {"orders": 2, "order_items": 2, "outbox": 2, "idempotency_keys": 2}


async def test_same_key_is_isolated_between_endpoints(api_client, db_engine):
    with db_engine.begin() as connection:
        connection.execute(IdempotencyKey.__table__.insert().values(
            customer_id="customer-1", key="create-1", endpoint="POST /another-endpoint",
            request_hash="a-different-request", response_code=202, response_body={"accepted": True},
        ))
    created = await api_client.post("/orders", headers=HEADERS, json=BODY)
    assert created.status_code == 201
    assert snapshot(db_engine)["counts"]["idempotency_keys"] == 2
    assert snapshot(db_engine)["counts"]["orders"] == 1


async def test_different_keys_create_distinct_orders(api_client, db_engine):
    first = await api_client.post("/orders", headers=HEADERS, json=BODY)
    second = await api_client.post("/orders", headers={**HEADERS, "Idempotency-Key": "create-2"}, json=BODY)
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert snapshot(db_engine)["counts"] == {"orders": 2, "order_items": 2, "outbox": 2, "idempotency_keys": 2}


async def test_business_error_releases_key_for_corrected_retry(api_client, db_engine):
    before = snapshot(db_engine)
    failed = await api_client.post("/orders", headers=HEADERS, json={"items": [{"product_id": 1, "quantity": 21}]})
    assert failed.status_code == 409
    assert failed.json()["error"]["code"] == "INSUFFICIENT_STOCK"
    assert snapshot(db_engine) == before
    corrected = await api_client.post("/orders", headers=HEADERS, json=BODY)
    assert corrected.status_code == 201
    assert snapshot(db_engine)["counts"] == {"orders": 1, "order_items": 1, "outbox": 1, "idempotency_keys": 1}


async def test_failure_after_saving_response_rolls_back_everything(api_client, db_engine, monkeypatch):
    before = snapshot(db_engine)
    original = idempotency.save_response

    def fail_after_save(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("Injected failure after saving the response")

    with monkeypatch.context() as patch:
        patch.setattr(idempotency, "save_response", fail_after_save)
        failed = await api_client.post("/orders", headers=HEADERS, json=BODY)
    assert failed.status_code == 500
    assert failed.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert snapshot(db_engine) == before
    corrected = await api_client.post("/orders", headers=HEADERS, json={"items": [{"product_id": 1, "quantity": 3}]})
    assert corrected.status_code == 201
    assert snapshot(db_engine)["counts"] == {"orders": 1, "order_items": 1, "outbox": 1, "idempotency_keys": 1}
