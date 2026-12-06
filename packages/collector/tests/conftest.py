import os
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

# Run Qt without a display so tests work headless, including in CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    """The QApplication for tests that build widgets; modules opt in with ``usefixtures``.

    Imported lazily so tests that do not touch Qt also run where Qt's libraries are missing.
    """
    from qt_helpers import qt_app  # noqa: PLC0415 — see the docstring

    return qt_app()
