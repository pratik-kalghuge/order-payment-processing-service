"""Real HTTP between two Uvicorn servers, with isolated PostgreSQL and SQLite."""

import asyncio
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn
from sqlalchemy import select

from app.config import get_settings
from app.models import Inventory, Order, Outbox, Payment, WebhookEvent
from app.services.gateway import GatewayClient, get_gateway
from mock_gateway.main import GatewaySettings, create_gateway_app
from mock_gateway.store import ChargeStore

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@contextmanager
def http_server(application):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(application, log_level="error", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started, "Local test server did not start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
        assert not thread.is_alive(), "Local test server did not shut down"


@pytest.mark.parametrize("mode", ["success", "fail", "duplicate", "stale"])
async def test_real_gateway_charge_and_signed_callback(api_app, db_engine, tmp_path, mode):
    with http_server(api_app) as api_url:
        settings = GatewaySettings(
            _env_file=None, webhook_secret=get_settings().webhook_secret,
            webhook_url=api_url + "/webhooks/payment", gateway_db_path=tmp_path / "charges.sqlite3",
            mode=mode, gateway_callback_delay_seconds=0.05, gateway_stale_delay_seconds=0.5,
        )
        with http_server(create_gateway_app(settings)) as gateway_url:
            api_app.dependency_overrides[get_gateway] = lambda: GatewayClient(gateway_url)
            async with httpx.AsyncClient(base_url=api_url, timeout=5) as client:
                created = await client.post("/orders", headers={"X-Customer-Id": "network-buyer", "Idempotency-Key": "create"},
                    json={"items": [{"product_id": 1, "quantity": 2}]})
                assert created.status_code == 201
                order_id = created.json()["id"]
                pay_headers = {"X-Customer-Id": "network-buyer", "Idempotency-Key": "pay"}
                payment = await client.post(f"/orders/{order_id}/pay", headers=pay_headers)
                assert payment.status_code == 200, payment.text
                if mode == "stale":
                    assert (await client.post(f"/orders/{order_id}/cancel", headers=pay_headers)).status_code == 200
                deadline = time.monotonic() + 5
                store = ChargeStore(settings.gateway_db_path)
                while time.monotonic() < deadline:
                    with store.connection() as connection:
                        delivered = connection.execute("SELECT delivered FROM charges").fetchone()[0]
                    if delivered:
                        break
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("Signed callback did not complete")
                replay = await client.post(f"/orders/{order_id}/pay", headers=pay_headers)
                assert replay.status_code == 200 and replay.json() == payment.json()
                with store.connection() as connection:
                    assert connection.execute("SELECT count(*) FROM charges").fetchone()[0] == 1
    with db_engine.connect() as connection:
        status = connection.scalar(select(Order.status))
        assert status == {"success": "PAID", "fail": "PAYMENT_FAILED", "duplicate": "PAID", "stale": "CANCELLED"}[mode]
        assert connection.execute(select(Inventory.available, Inventory.reserved).where(Inventory.product_id == 1)).one() == (
            (18, 0) if mode in {"success", "duplicate"} else (20, 0)
        )
        assert connection.scalar(select(Payment.refund_required)) == (mode == "stale")
        assert len(connection.execute(select(WebhookEvent.event_id)).all()) == 1
        event_types = connection.scalars(select(Outbox.event_type)).all()
        assert event_types.count("payment.needs_refund") == (1 if mode == "stale" else 0)


async def test_gateway_restart_resumes_a_pending_callback(api_app, db_engine, tmp_path):
    from uuid import UUID

    with http_server(api_app) as api_url:
        settings = GatewaySettings(_env_file=None, webhook_secret=get_settings().webhook_secret,
            webhook_url=api_url + "/webhooks/payment", gateway_db_path=tmp_path / "restart.sqlite3",
            gateway_callback_delay_seconds=60)
        with http_server(create_gateway_app(settings)) as gateway_url:
            api_app.dependency_overrides[get_gateway] = lambda: GatewayClient(gateway_url)
            async with httpx.AsyncClient(base_url=api_url, timeout=5) as client:
                created = await client.post("/orders", headers={"X-Customer-Id": "restart", "Idempotency-Key": "create"},
                    json={"items": [{"product_id": 1, "quantity": 1}]})
                paid = await client.post(f'/orders/{created.json()["id"]}/pay', headers={"X-Customer-Id": "restart", "Idempotency-Key": "pay"})
                assert paid.status_code == 200
        store = ChargeStore(settings.gateway_db_path)
        with store.connection() as connection:
            assert connection.execute("SELECT count(*) FROM charges").fetchone()[0] == 1
            connection.execute("UPDATE charges SET delivery_at = 0")
        with http_server(create_gateway_app(settings)) as gateway_url:
            async with httpx.AsyncClient(base_url=gateway_url, timeout=5) as client:
                retry = await client.post("/charges", headers={"Idempotency-Key": paid.json()["payment_id"]}, json={
                    "payment_id": paid.json()["payment_id"], "amount_paise": paid.json()["amount_paise"],
                })
                assert retry.json()["gateway_ref"] == paid.json()["gateway_ref"]
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with db_engine.connect() as connection:
                    if connection.scalar(select(Payment.status).where(Payment.id == UUID(paid.json()["payment_id"]))) == "SUCCEEDED":
                        break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Restarted gateway did not resume the callback")
