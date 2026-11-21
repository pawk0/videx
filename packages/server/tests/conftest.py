from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server_helpers import Api, Clock, make_settings
from videx_server.app import build_services, create_app
from videx_server.services.context import Services


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def services(tmp_path: Path, clock: Clock) -> Iterator[Services]:
    svc = build_services(make_settings(tmp_path / "catalog.sqlite3"))
    svc.clock = clock
    yield svc
    svc.database.dispose()


@pytest.fixture
def client(services: Services) -> TestClient:
    return TestClient(create_app(services))


@pytest.fixture
def api(client: TestClient) -> Api:
    return Api(client)
