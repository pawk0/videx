from fastapi.testclient import TestClient

from server_helpers import Api, error_code
from videx_contracts.api.resources import ServerInfo
from videx_contracts.common import MAX_BATCH_ITEMS
from videx_contracts.detections import PROBE_CHECKS_VERSION, READ_CHECKS_VERSION
from videx_server.version import server_version


def test_openapi_is_served_under_api_prefix(client: TestClient) -> None:
    response = client.get("/api/v1/openapi.json")
    assert response.status_code == 200


def test_server_info_requires_api_key(client: TestClient, api: Api) -> None:
    response = client.get("/api/v1/server-info")
    assert response.status_code == 401
    assert error_code(response) == "authentication_required"
    assert "Bearer" in response.headers["www-authenticate"]
    bad = client.get("/api/v1/server-info", headers={"Authorization": "Bearer " + "x" * 40})
    assert error_code(bad) == "invalid_credentials"
    info = api.get("/server-info").json()
    assert info["api_version"] == "1"
    assert info["server_time"] == "2026-11-14T12:00:00.000000Z"
    assert info["preview_ttl_seconds"] == 1800
    assert info["server_version"] == server_version()
    assert info["probe_checks_version"] == PROBE_CHECKS_VERSION
    assert info["read_checks_version"] == READ_CHECKS_VERSION
    # For collectors up to 0.19.0, which then ask to be upgraded.
    assert info["detector_version"] == 8
    assert info["max_batch_items"] == MAX_BATCH_ITEMS
    assert (
        ServerInfo.model_validate(info, strict=False).model_dump(mode="json") == info
    )  # Every field is in the contract.


def test_strict_json_rejects_duplicates_and_floats(client: TestClient, api: Api) -> None:
    for raw in (
        b'{"operation_id":"80239d85-1254-43c1-9e95-200c743fa263","name":"a","name":"b"}',
        b'{"operation_id":"80239d85-1254-43c1-9e95-200c743fa263","name":"a","notes":1.5}',
        b"not json",
    ):
        response = client.post(
            "/api/v1/videos",
            content=raw,
            headers={**api.headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert error_code(response) == "invalid_json"
        assert "request_id" in response.json()


def test_validation_errors_do_not_echo_values(api: Api) -> None:
    response = api.send("POST", "/videos", {"operation_id": "nope", "name": "secret-value"})
    assert response.status_code == 422
    assert error_code(response) == "validation_error"
    assert "secret-value" not in response.text


def test_healthz_needs_no_credentials(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
