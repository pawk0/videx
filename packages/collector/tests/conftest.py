import os
import shutil
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

# Run Qt without a display so tests work headless, including in CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skip tests marked ``ffmpeg`` where ffmpeg or ffprobe is not on PATH.

    CI sets VIDEX_REQUIRE_FFMPEG, so an FFmpeg that failed to land on PATH fails them instead of
    leaving the run green with the tests skipped.
    """
    if item.get_closest_marker("ffmpeg") is None:
        return
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    if os.environ.get("VIDEX_REQUIRE_FFMPEG"):
        pytest.fail("VIDEX_REQUIRE_FFMPEG is set, but ffmpeg or ffprobe is not on PATH")
    pytest.skip("FFmpeg is not installed")


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    """The QApplication for tests that build widgets; modules opt in with ``usefixtures``.

    Imported lazily so tests that do not touch Qt also run where Qt's libraries are missing.
    """
    from qt_helpers import qt_app  # noqa: PLC0415 — see the docstring

    return qt_app()
