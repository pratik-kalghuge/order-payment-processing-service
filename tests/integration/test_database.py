from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import db
from app.db import Base
from app.models import Inventory, Order, OrderItem, Outbox, Payment, Product
from conftest import migration_config

pytestmark = pytest.mark.integration


def new_order(**overrides):
    return Order(**{
        "customer_id": "customer-1",
        "total_paise": 49900,
        "expires_at": datetime.now(UTC) + timedelta(minutes=15),
        **overrides,
    })


def test_schema_and_seeds_match_models(db_engine):
    with db_engine.connect() as connection:
        tables = set(inspect(connection).get_table_names())
        assert set(Base.metadata.tables) <= tables
        assert len(Base.metadata.tables) == 8
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        assert connection.execute(text("SHOW transaction_isolation")).scalar_one() == "read committed"
        assert connection.scalar(select(func.count()).select_from(Product)) == 5
        assert connection.scalar(select(func.count()).select_from(Inventory)) == 5
        assert connection.scalar(select(func.sum(Inventory.available))) == 195


def test_upgrade_is_repeatable_and_does_not_reset_stock(db_engine):
    with db_engine.begin() as connection:
        connection.execute(text("UPDATE inventory SET available = available - 1, reserved = 1"))
        command.upgrade(migration_config(connection), "head")
        assert connection.scalar(select(func.count()).select_from(Product)) == 5
        assert connection.scalar(select(func.sum(Inventory.available))) == 190
        assert connection.scalar(select(func.sum(Inventory.reserved))) == 5


def test_migrations_downgrade_and_upgrade_on_disposable_schema(db_engine):
    with db_engine.begin() as connection:
        command.downgrade(migration_config(connection), "base")
        assert set(inspect(connection).get_table_names()) == {"alembic_version"}
        command.upgrade(migration_config(connection), "head")
        assert connection.scalar(select(func.count()).select_from(Product)) == 5


@pytest.mark.parametrize("column", ["available", "reserved"])
def test_negative_inventory_is_rejected(db_session, column):
    inventory = db_session.get(Inventory, db_session.scalar(select(Product.id).limit(1)))
    setattr(inventory, column, -1)
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_duplicate_sku_is_rejected(db_session):
    sku = db_session.scalar(select(Product.sku).limit(1))
    db_session.add(Product(sku=sku, name="Duplicate", price_paise=100))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize("model", [Order, Payment, Outbox])
def test_invalid_status_is_rejected(db_session, model):
    order = new_order()
    if model is Order:
        order.status = "UNKNOWN"
        db_session.add(order)
    elif model is Payment:
        db_session.add(order)
        db_session.flush()
        db_session.add(Payment(order_id=order.id, status="UNKNOWN", amount_paise=49900))
    else:
        db_session.add(Outbox(event_type="test", payload={}, status="UNKNOWN"))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_only_one_payment_per_order(db_session):
    order = new_order()
    db_session.add(order)
    db_session.flush()
    db_session.add_all([
        Payment(order_id=order.id, amount_paise=49900),
        Payment(order_id=order.id, amount_paise=49900),
    ])
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_gateway_reference_is_unique(db_session):
    first, second = new_order(), new_order()
    db_session.add_all([first, second])
    db_session.flush()
    db_session.add_all([
        Payment(order_id=first.id, amount_paise=49900, gateway_ref="gw_same"),
        Payment(order_id=second.id, amount_paise=49900, gateway_ref="gw_same"),
    ])
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_foreign_keys_are_enforced(db_session):
    db_session.add(Payment(order_id=uuid4(), amount_paise=49900))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize("quantity", [0, -1])
def test_order_item_quantity_is_positive(db_session, quantity):
    order = new_order()
    product_id = db_session.scalar(select(Product.id).limit(1))
    db_session.add(order)
    db_session.flush()
    db_session.add(OrderItem(order_id=order.id, product_id=product_id, quantity=quantity, unit_price_paise=49900))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize("amount", [0, -1])
def test_product_price_is_positive(db_session, amount):
    db_session.add(Product(sku="INVALID-PRICE", name="Invalid", price_paise=amount))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_database_defaults_and_json_roundtrip(db_session):
    event = Outbox(event_type="test.event", payload={"amount_paise": 49900, "items": [1]})
    db_session.add(event)
    db_session.flush()
    db_session.refresh(event)
    assert event.status == "PENDING"
    assert event.attempts == 0
    assert event.created_at.utcoffset() is not None
    assert event.next_attempt_at.utcoffset() is not None
    assert event.payload == {"amount_paise": 49900, "items": [1]}


def test_request_session_rolls_back_uncommitted_changes(db_engine, monkeypatch):
    factory = sessionmaker(bind=db_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db, "get_session_factory", lambda: factory)
    dependency = db.get_db()
    session = next(dependency)
    session.add(Product(sku="UNCOMMITTED", name="Temporary", price_paise=100))
    session.flush()
    dependency.close()
    with factory() as verification:
        assert verification.scalar(select(Product).where(Product.sku == "UNCOMMITTED")) is None
