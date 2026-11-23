import logging
import logging.config
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server_helpers import API_KEY
from videx_server.config import ConfigError, Settings
from videx_server.logs import logging_config


def env(tmp_path: Path, **extra: str) -> dict[str, str]:
    keys = tmp_path / "keys.json"
    keys.write_text('{"k1": "' + "c" * 44 + '"}', encoding="utf-8")
    return {
        "VIDEX_API_KEY": API_KEY,
        "VIDEX_PREVIEW_ACTIVE_KID": "k1",
        "VIDEX_PREVIEW_KEYS_FILE": str(keys),
        **extra,
    }


def test_log_settings_default_and_parse(tmp_path: Path) -> None:
    default = Settings.from_env(env(tmp_path))
    assert (default.log_level, default.log_file) == ("INFO", None)
    custom = Settings.from_env(
        env(tmp_path, VIDEX_LOG_LEVEL="debug", VIDEX_LOG_FILE=str(tmp_path / "videx.log"))
    )
    assert (custom.log_level, custom.log_file) == ("DEBUG", tmp_path / "videx.log")


def test_log_settings_reject_invalid_values(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="VIDEX_LOG_LEVEL"):
        Settings.from_env(env(tmp_path, VIDEX_LOG_LEVEL="verbose"))
    with pytest.raises(ConfigError, match="VIDEX_LOG_FILE"):
        Settings.from_env(env(tmp_path, VIDEX_LOG_FILE=str(tmp_path / "missing" / "x.log")))


def test_logging_config_writes_file(tmp_path: Path) -> None:
    log_file = tmp_path / "videx.log"
    logging.config.dictConfig(logging_config("INFO", log_file))
    try:
        logging.getLogger("videx.test").info("hello file")
        logging.getLogger("videx.test").debug("not at info")
        for handler in logging.getLogger("videx").handlers:
            handler.flush()
        text = log_file.read_text(encoding="utf-8")
        assert "INFO    videx.test: hello file" in text
        assert "not at info" not in text
    finally:
        for name in ("videx", "uvicorn", "uvicorn.access", "alembic"):
            logger = logging.getLogger(name)
            for handler in logger.handlers:
                handler.close()
            logger.handlers.clear()
            logger.propagate = True
            logger.setLevel(logging.NOTSET)


def test_requests_are_logged_without_query(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="videx"):
        response = client.get(
            "/api/v1/server-info?secret=abc", headers={"Authorization": f"Bearer {API_KEY}"}
        )
    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    lines = [r.getMessage() for r in caplog.records if r.name == "videx.http"]
    assert any(
        "GET /api/v1/server-info 200" in line and f"id={request_id}" in line for line in lines
    )
    assert not any("secret" in line for line in lines)


def test_error_envelope_request_id_matches_header(client: TestClient) -> None:
    response = client.get("/api/v1/server-info")
    assert response.status_code == 401
    assert response.json()["request_id"] == response.headers["X-Request-ID"]


def test_rejected_credentials_are_logged_without_the_key(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    wrong = "w" * 40
    with caplog.at_level(logging.WARNING, logger="videx.auth"):
        response = client.get("/api/v1/server-info", headers={"Authorization": f"Bearer {wrong}"})
    assert response.status_code == 401
    messages = [r.getMessage() for r in caplog.records if r.name == "videx.auth"]
    assert messages == ["Rejected API key from testclient for /api/v1/server-info"]
    assert wrong not in caplog.text


def test_failed_browser_sign_in_is_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    page = client.get("/sign-in")
    csrf = page.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    with caplog.at_level(logging.WARNING, logger="videx.auth"):
        response = client.post("/sign-in", data={"csrf_token": csrf, "api_key": "x" * 40})
    assert response.status_code == 401
    assert "Rejected browser sign-in from testclient" in caplog.text


def test_api_key_can_come_from_a_file(tmp_path: Path) -> None:
    key_file = tmp_path / "api-key"
    key_file.write_text(API_KEY + "\n", encoding="utf-8")
    base = env(tmp_path)
    del base["VIDEX_API_KEY"]
    settings = Settings.from_env({**base, "VIDEX_API_KEY_FILE": str(key_file)})
    assert settings.api_key == API_KEY
    with pytest.raises(ConfigError, match="only one"):
        Settings.from_env(env(tmp_path, VIDEX_API_KEY_FILE=str(key_file)))
    with pytest.raises(ConfigError, match="could not be read"):
        Settings.from_env({**base, "VIDEX_API_KEY_FILE": str(tmp_path / "missing")})
    with pytest.raises(ConfigError, match="is required"):
        Settings.from_env(base)
