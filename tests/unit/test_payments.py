import hashlib
import hmac
import json
import time
from uuid import uuid4

import httpx
import pytest

from app.errors import ServiceError
from app.models import Order
from app.services import signatures, state
from app.services.gateway import GatewayClient
from mock_gateway.store import ChargeStore


@pytest.mark.parametrize(("old", "new", "allowed"), [
    ("PENDING_PAYMENT", "PAID", True), ("PENDING_PAYMENT", "PAYMENT_FAILED", True),
    ("PENDING_PAYMENT", "CANCELLED", True), ("PENDING_PAYMENT", "EXPIRED", True),
    ("PAID", "FULFILLED", True), ("PAID", "CANCELLED", False),
    ("CANCELLED", "PAID", False), ("EXPIRED", "PAID", False),
    ("PAYMENT_FAILED", "PENDING_PAYMENT", False), ("FULFILLED", "PAID", False),
])
def test_allowed_and_terminal_transitions(old, new, allowed):
    order = Order(status=old)
    if allowed:
        state.transition(order, new)
        assert order.status == new
    else:
        with pytest.raises(ServiceError) as error:
            state.transition(order, new)
        assert error.value.code == "INVALID_STATE"
        assert order.status == old


def test_signature_wire_format_and_original_raw_bytes():
    raw, timestamp, secret = b'{ "amount_paise" : 10 }', str(int(time.time())), "test-secret"
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    assert signatures.sign(raw, timestamp, secret) == expected
    signatures.verify(raw, timestamp, expected, secret)
    with pytest.raises(ServiceError):
        signatures.verify(b'{"amount_paise":10}', timestamp, expected, secret)


@pytest.mark.parametrize("timestamp", [None, "", "invalid", "-1", "9" * 10000, "0"])
def test_bad_timestamp_is_401(timestamp):
    with pytest.raises(ServiceError) as error:
        signatures.verify(b"{}", timestamp, "a" * 64, "secret")
    assert error.value.status_code == 401


@pytest.mark.parametrize("offset", [-600, 600])
def test_old_and_future_signatures_are_rejected(offset):
    timestamp = str(int(time.time()) + offset)
    with pytest.raises(ServiceError):
        signatures.verify(b"{}", timestamp, signatures.sign(b"{}", timestamp, "secret"), "secret")


@pytest.mark.parametrize("signature", [None, "", "invalid", "é" * 64, "a" * 64])
def test_bad_signature_is_401(signature):
    with pytest.raises(ServiceError) as error:
        signatures.verify(b"{}", str(int(time.time())), signature, "secret")
    assert error.value.status_code == 401


def test_gateway_client_sends_payment_id_as_key_and_exact_amount():
    payment_id = uuid4()

    def transport(request):
        assert request.headers["Idempotency-Key"] == str(payment_id)
        assert json.loads(request.content) == {"payment_id": str(payment_id), "amount_paise": 99800}
        assert all(value == 5 for value in request.extensions["timeout"].values())
        return httpx.Response(200, json={"gateway_ref": "gw_test"})

    assert GatewayClient("http://gateway", httpx.MockTransport(transport)).charge(payment_id, 99800) == "gw_test"


@pytest.mark.parametrize("scenario", ["timeout", "http_error", "bad_json", "empty_ref"])
def test_gateway_failures_have_recoverable_errors(scenario):
    def transport(request):
        if scenario == "timeout":
            raise httpx.ReadTimeout("Response lost", request=request)
        if scenario == "http_error":
            return httpx.Response(503)
        if scenario == "bad_json":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(200, json={"gateway_ref": ""})

    with pytest.raises(ServiceError) as error:
        GatewayClient("http://gateway", httpx.MockTransport(transport)).charge(uuid4(), 100)
    assert error.value.status_code == (504 if scenario == "timeout" else 502)


def test_mock_charge_idempotency_survives_store_restart(tmp_path):
    path, payment_id = tmp_path / "charges.sqlite3", uuid4()
    first = ChargeStore(path)
    first.initialize()
    charge = first.create(payment_id, 100, "success", 0)
    restarted = ChargeStore(path)
    restarted.initialize()
    replay = restarted.create(payment_id, 100, "fail", 0)
    assert replay == charge
    assert len(restarted.due()) == 1
    with pytest.raises(ServiceError):
        restarted.create(payment_id, 200, "success", 0)
    restarted.delivered(str(payment_id))
    assert restarted.due() == []
