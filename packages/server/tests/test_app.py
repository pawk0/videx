from fastapi.testclient import TestClient

from videx_server.app import create_app


def test_openapi_is_served_under_api_prefix() -> None:
    response = TestClient(create_app()).get("/api/v1/openapi.json")
    assert response.status_code == 200
