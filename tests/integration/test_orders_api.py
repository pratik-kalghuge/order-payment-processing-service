from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.config import get_settings
from app.models import IdempotencyKey, Inventory, Order, OrderItem, Outbox, Product
from app.schemas import MAX_BIGINT
from app.services import outbox

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
OWNER = {"X-Customer-Id": "customer-1", "Idempotency-Key": "order-api-test"}


def database_snapshot(engine):
    with engine.connect() as connection:
        return {
            "inventory": connection.execute(
                select(Inventory.product_id, Inventory.available, Inventory.reserved)
                .order_by(Inventory.product_id)
            ).all(),
            "counts": {
                model.__tablename__: connection.scalar(select(func.count()).select_from(model))
                for model in (Order, OrderItem, Outbox, IdempotencyKey)
            },
        }


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert set(response.json()) == {"error"}
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details"}
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["details"], dict)
    return error


async def test_product_list_is_public_and_has_stock(api_client):
    response = await api_client.get("/products")
    assert response.status_code == 200
    products = response.json()
    assert len(products) == 5
    assert [product["id"] for product in products] == sorted(product["id"] for product in products)
    assert sum(product["available"] for product in products) == 195
    assert all(product["reserved"] == 0 for product in products)
    assert all(isinstance(product["price_paise"], int) for product in products)
    assert products[0]["sku"] == "DEMO-KEYBOARD"


async def test_create_and_get_order_commit_stock_items_and_event(api_client, db_session):
    before = datetime.now(UTC)
    response = await api_client.post("/orders", headers=OWNER, json={"items": [
        {"product_id": 2, "quantity": 2}, {"product_id": 1, "quantity": 1},
    ]})
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"id", "status", "total_paise", "expires_at"}
    order_id = UUID(body["id"])
    assert body["status"] == "PENDING_PAYMENT"
    assert body["total_paise"] == 249900 + 2 * 49900
    ttl = timedelta(minutes=get_settings().order_ttl_minutes)
    assert before + ttl <= datetime.fromisoformat(body["expires_at"]) <= datetime.now(UTC) + ttl

    fetched = await api_client.get(f"/orders/{order_id}", headers=OWNER)
    assert fetched.status_code == 200
    detail = fetched.json()
    assert detail["customer_id"] == "customer-1"
    assert detail["total_paise"] == body["total_paise"]
    assert datetime.fromisoformat(detail["created_at"]).utcoffset() is not None
    assert detail["items"] == [
        {"product_id": 1, "quantity": 1, "unit_price_paise": 249900},
        {"product_id": 2, "quantity": 2, "unit_price_paise": 49900},
    ]
    products = (await api_client.get("/products")).json()
    assert (products[0]["available"], products[0]["reserved"]) == (19, 1)
    assert (products[1]["available"], products[1]["reserved"]) == (48, 2)
    assert db_session.scalar(select(func.count()).select_from(Order)) == 1
    assert db_session.scalar(select(func.count()).select_from(OrderItem)) == 2
    event = db_session.scalar(select(Outbox))
    assert event.event_type == "order.created"
    assert event.status == "PENDING"
    assert event.attempts == 0
    assert event.payload["order_id"] == str(order_id)
    assert event.payload["customer_id"] == "customer-1"
    assert event.payload["total_paise"] == body["total_paise"]
    assert event.payload["items"] == detail["items"]


async def test_configured_expiry_and_normalized_customer(api_client, api_app):
    api_app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(
        update={"order_ttl_minutes": 7}
    )
    before = datetime.now(UTC)
    response = await api_client.post(
        "/orders", headers={**OWNER, "X-Customer-Id": " customer-1 "},
        json={"items": [{"product_id": 2, "quantity": 1}]},
    )
    assert response.status_code == 201, response.text
    expiry = datetime.fromisoformat(response.json()["expires_at"])
    assert before + timedelta(minutes=7) <= expiry <= datetime.now(UTC) + timedelta(minutes=7)
    assert (await api_client.get(f'/orders/{response.json()["id"]}', headers=OWNER)).status_code == 200


async def test_full_stock_can_be_reserved(api_client):
    response = await api_client.post(
        "/orders", headers=OWNER, json={"items": [{"product_id": 4, "quantity": 100}]},
    )
    assert response.status_code == 201, response.text
    cable = next(p for p in (await api_client.get("/products")).json() if p["id"] == 4)
    assert cable["available"] == 0
    assert cable["reserved"] == 100


async def test_price_snapshot_survives_catalog_change(api_client, db_engine):
    created = await api_client.post(
        "/orders", headers=OWNER, json={"items": [{"product_id": 2, "quantity": 2}]},
    )
    assert created.status_code == 201
    with db_engine.begin() as connection:
        connection.execute(update(Product).where(Product.id == 2).values(price_paise=59900))
    detail = (await api_client.get(f'/orders/{created.json()["id"]}', headers=OWNER)).json()
    assert detail["total_paise"] == 99800
    assert detail["items"][0]["unit_price_paise"] == 49900
    mouse = next(p for p in (await api_client.get("/products")).json() if p["id"] == 2)
    assert mouse["price_paise"] == 59900


@pytest.mark.parametrize(("second_item", "status", "code"), [
    ({"product_id": 2, "quantity": 51}, 409, "INSUFFICIENT_STOCK"),
    ({"product_id": MAX_BIGINT, "quantity": 1}, 404, "PRODUCT_NOT_FOUND"),
])
async def test_rejected_multi_item_order_changes_nothing(api_client, db_engine, second_item, status, code):
    before = database_snapshot(db_engine)
    response = await api_client.post("/orders", headers=OWNER, json={"items": [
        {"product_id": 1, "quantity": 2}, second_item,
    ]})
    error = assert_error(response, status, code)
    if code == "INSUFFICIENT_STOCK":
        assert error["details"]["items"] == [{"product_id": 2, "requested": 51, "available": 50}]
    else:
        assert error["details"]["product_ids"] == [MAX_BIGINT]
    assert database_snapshot(db_engine) == before


async def test_outbox_failure_rolls_back_the_whole_order(api_client, db_engine, monkeypatch):
    before = database_snapshot(db_engine)
    original = outbox.record_order_created

    def fail_after_event_insert(db, order, items):
        original(db, order, items)
        db.flush()
        raise RuntimeError("forced outbox failure with private details")

    with monkeypatch.context() as patch:
        patch.setattr(outbox, "record_order_created", fail_after_event_insert)
        response = await api_client.post(
            "/orders", headers=OWNER, json={"items": [{"product_id": 1, "quantity": 2}]},
        )
    assert_error(response, 500, "INTERNAL_SERVER_ERROR")
    assert "private details" not in response.text
    assert database_snapshot(db_engine) == before
    retry = await api_client.post(
        "/orders", headers=OWNER, json={"items": [{"product_id": 1, "quantity": 2}]},
    )
    assert retry.status_code == 201


async def test_oversized_total_is_validation_error_and_rolls_back(api_client, db_engine):
    with db_engine.begin() as connection:
        connection.execute(update(Product).where(Product.id == 1).values(price_paise=MAX_BIGINT))
    before = database_snapshot(db_engine)
    response = await api_client.post(
        "/orders", headers=OWNER, json={"items": [{"product_id": 1, "quantity": 2}]},
    )
    assert_error(response, 422, "VALIDATION_ERROR")
    assert database_snapshot(db_engine) == before


async def test_other_customer_and_missing_order_have_identical_errors(api_client):
    created = await api_client.post(
        "/orders", headers=OWNER, json={"items": [{"product_id": 2, "quantity": 1}]},
    )
    assert created.status_code == 201
    forbidden = await api_client.get(
        f'/orders/{created.json()["id"]}', headers={"X-Customer-Id": "customer-2"},
    )
    missing = await api_client.get(f"/orders/{uuid4()}", headers=OWNER)
    assert_error(forbidden, 404, "ORDER_NOT_FOUND")
    assert_error(missing, 404, "ORDER_NOT_FOUND")
    assert forbidden.json() == missing.json()


@pytest.mark.parametrize("body", [
    None, {}, {"items": []}, {"items": "invalid"},
    {"items": [{"product_id": 1}]},
    *[{"items": [{"product_id": 1, "quantity": qty}]} for qty in (0, -1, 101, 1.5, True, "2")],
    *[{"items": [{"product_id": pid, "quantity": 1}]} for pid in (0, -1, MAX_BIGINT + 1, True, "1")],
    {"items": [{"product_id": 1, "quantity": 1}, {"product_id": 1, "quantity": 2}]},
    {"items": [{"product_id": 1, "quantity": 1}], "total_paise": 1},
    {"items": [{"product_id": 1, "quantity": 1, "unit_price_paise": 1}]},
])
async def test_invalid_input_returns_standard_error_without_writes(api_client, db_engine, body):
    before = database_snapshot(db_engine)
    response = await api_client.post("/orders", headers=OWNER, json=body)
    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert error["details"]["errors"]
    assert database_snapshot(db_engine) == before


@pytest.mark.parametrize("header", [None, "", "   "])
async def test_customer_header_is_required_and_nonblank(api_client, db_engine, header):
    before = database_snapshot(db_engine)
    headers = {"Idempotency-Key": "header-test"}
    if header is not None:
        headers["X-Customer-Id"] = header
    response = await api_client.post(
        "/orders", headers=headers, json={"items": [{"product_id": 1, "quantity": 1}]},
    )
    assert_error(response, 422, "VALIDATION_ERROR")
    assert database_snapshot(db_engine) == before
    lookup = await api_client.get(f"/orders/{uuid4()}", headers=headers)
    assert_error(lookup, 422, "VALIDATION_ERROR")


async def test_malformed_json_and_order_uuid_use_error_envelope(api_client):
    malformed = await api_client.post(
        "/orders", headers={**OWNER, "Content-Type": "application/json"}, content="{",
    )
    assert_error(malformed, 422, "VALIDATION_ERROR")
    assert_error(await api_client.get("/orders/not-a-uuid", headers=OWNER), 422, "VALIDATION_ERROR")
