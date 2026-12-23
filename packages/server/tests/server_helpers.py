"""Shared helpers for server tests (importable because tests/ is on pythonpath)."""

import html
import re
import uuid
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fastapi.testclient import TestClient

from videx_server.app import build_services
from videx_server.config import Settings
from videx_server.services.context import Services

API_KEY = "k" * 40
HASH_A = "a1" * 32
HASH_B = "b2" * 32


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def make_settings(path: Path, api_key: str = API_KEY) -> Settings:
    return Settings(
        api_key=api_key,
        preview_active_kid="k1",
        preview_keys={"k1": b"s" * 32},
        database_path=path,
    )


@cache
def _migrated_catalog() -> bytes:
    """An empty catalog database at the newest schema, migrated once per test process."""
    with TemporaryDirectory() as folder:
        path = Path(folder) / "catalog.sqlite3"
        # Disposing closes the last connection, which moves the write-ahead log into the file.
        build_services(make_settings(path)).database.dispose()
        return path.read_bytes()


def new_services(path: Path) -> Services:
    """Services over a new catalog at ``path``.

    Starts from a copy of a migrated database, because running every migration for each test
    takes a large part of the suite's time; test_migrations.py covers the migrations.
    """
    path.write_bytes(_migrated_catalog())
    return build_services(make_settings(path))


def env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """The smallest environment ``Settings.from_env`` accepts, plus ``extra``."""
    keys = tmp_path / "keys.json"
    keys.write_text('{"k1": "' + "c" * 44 + '"}', encoding="utf-8")
    return {
        "VIDEX_API_KEY": API_KEY,
        "VIDEX_PREVIEW_ACTIVE_KID": "k1",
        "VIDEX_PREVIEW_KEYS_FILE": str(keys),
        **extra,
    }


class Api:
    """Small helper around TestClient for JSON API calls."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.headers = {"Authorization": f"Bearer {API_KEY}"}

    def get(self, path: str, **params: Any) -> Any:
        return self.client.get(f"/api/v1{path}", params=params, headers=self.headers)

    def send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        return self.client.request(method, f"/api/v1{path}", json=body, headers=self.headers)

    def ok(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self.send(method, path, body)
        assert response.status_code == 200, response.text
        data: dict[str, Any] = response.json()
        return data

    def mutate(self, method: str, path: str, **body: Any) -> dict[str, Any]:
        body.setdefault("operation_id", str(uuid.uuid4()))
        result: dict[str, Any] = self.ok(method, path, body)["result"]
        return result

    def file(self, file_id: int) -> dict[str, Any]:
        response = self.get(f"/files/{file_id}")
        assert response.status_code == 200, response.text
        data: dict[str, Any] = response.json()
        return data

    def video(self, video_id: int) -> dict[str, Any]:
        response = self.get(f"/videos/{video_id}")
        assert response.status_code == 200, response.text
        data: dict[str, Any] = response.json()
        return data


def start_queue(client: TestClient, list_url: str, item_id: int | None = None) -> str:
    """Go through a list one by one, from ``item_id`` or its first item: the page it opens."""
    page = client.get(list_url).text
    form = re.search(r'<form [^>]*id="start-queue".*?</form>', page, re.DOTALL)
    assert form, page
    fields = {
        html.unescape(name): html.unescape(value)
        for name, value in re.findall(r'name="([^"]+)" value="([^"]*)"', form.group())
    }
    if item_id is not None:
        fields["start"] = str(item_id)
    response = client.post("/queues", data=fields, follow_redirects=False)
    assert response.status_code == 303, response.text
    location: str = response.headers["location"]
    return location


def fingerprint(full_hash: str = HASH_A, size: int = 1000) -> dict[str, Any]:
    return {"hash_algorithm": "blake3", "full_hash": full_hash, "byte_size": size}


def technical(
    codec: str | None = "hevc",
    width: int | None = 1920,
    height: int | None = 1080,
    scan: str | None = "progressive",
    duration: int | None = 120_000_000,
) -> dict[str, Any]:
    return {
        "duration_us": duration,
        "container": "matroska",
        "primary_video": {
            "video_codec": codec,
            "width": width,
            "height": height,
            "scan_type": scan,
        },
        "bitrate_bps": None,
    }


def error_code(response: Any) -> str:
    code: str = response.json()["error"]["code"]
    return code
