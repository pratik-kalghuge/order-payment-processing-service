import httpx
import pytest

from app.main import create_app


@pytest.mark.anyio
async def test_router_errors_use_envelope_and_keep_allow_header():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        missing = await client.get("/missing")
        assert missing.status_code == 404
        assert missing.json() == {"error": {"code": "NOT_FOUND", "message": "Not Found", "details": {}}}
        wrong_method = await client.post("/products")
        assert wrong_method.status_code == 405
        assert wrong_method.json()["error"]["code"] == "METHOD_NOT_ALLOWED"
        assert "GET" in wrong_method.headers["allow"]


def test_openapi_documents_the_shared_error_schema():
    schema = create_app().openapi()
    for path, method in (("/orders", "post"), ("/orders/{order_id}", "get")):
        error = schema["paths"][path][method]["responses"]["422"]
        assert error["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
