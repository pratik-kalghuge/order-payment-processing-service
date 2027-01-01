from app.main import create_app
from app.services.idempotency import request_hash


def test_hash_ignores_json_object_key_order():
    first = {"items": [{"product_id": 1, "quantity": 2}], "metadata": {"a": 1, "b": 2}}
    reordered = {"metadata": {"b": 2, "a": 1}, "items": [{"quantity": 2, "product_id": 1}]}
    assert request_hash(first, "/orders") == request_hash(reordered, "/orders")


def test_hash_changes_when_body_or_concrete_path_changes():
    body = {"items": [{"product_id": 1, "quantity": 2}]}
    assert request_hash(body, "/orders") != request_hash(body, "/orders/another")
    assert request_hash(body, "/orders") != request_hash({"items": [{"product_id": 1, "quantity": 3}]}, "/orders")


def test_canonicalization_preserves_array_order():
    items = [{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 1}]
    assert request_hash({"items": items}, "/orders") != request_hash({"items": list(reversed(items))}, "/orders")


def test_openapi_requires_key_only_for_order_creation():
    paths = create_app().openapi()["paths"]
    headers = {parameter["name"]: parameter for parameter in paths["/orders"]["post"]["parameters"]}
    assert headers["Idempotency-Key"]["required"] is True
    assert all(p["name"] != "Idempotency-Key" for p in paths["/orders/{order_id}"]["get"]["parameters"])
