"""What the collector asks of the desktop: the trash, the file manager, the default player,
which files its file pickers offer, and how its own windows are shown."""

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

from PySide6.QtCore import QFile, QUrl
from PySide6.QtGui import QDesktopServices, QIcon

from videx_collector.collecting import VIDEO_EXTENSIONS

TRASH_NAME = "Recycle Bin" if sys.platform == "win32" else "Trash"
VIDEO_FILE_FILTER = (
    "Video files (" + " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTENSIONS)) + ");;All files (*)"
)

ICON_PATH = Path(__file__).with_name("videx.ico")  # Written by scripts/make_icon.py.


def app_icon() -> QIcon:
    return QIcon(str(ICON_PATH))


def use_own_taskbar_button() -> None:
    """Have the Windows taskbar show the collector as its own program, with its own icon, and
    not as part of the Python that runs it. Call it before the first window is made."""
    if sys.platform == "win32":
        set_id = ctypes.WinDLL("shell32").SetCurrentProcessExplicitAppUserModelID
        set_id.argtypes = (ctypes.c_wchar_p,)
        set_id.restype = ctypes.c_long
        set_id("Videx.Collector")  # On failure only the taskbar icon is wrong: carry on.


def system_trash(path: Path) -> bool:
    # PySide6 6.12 returns a bool, though its stubs declare (bool, path in trash).
    result: object = QFile.moveToTrash(str(path))
    if isinstance(result, tuple):
        return bool(cast(tuple[object, ...], result)[0])
    return bool(result)


def explorer_path(path: Path) -> str:
    # absolute(), not resolve(): Explorer should select the path the user sees, not a link target.
    return os.path.normpath(path.absolute())


def reveal_in_file_manager(path: Path) -> None:
    if sys.platform == "win32":
        # Explorer parses its own command line: only the path may be quoted. A list argument
        # would quote "/select,<path>" as a whole when it has spaces, and Explorer would then
        # ignore it and open Documents instead.
        subprocess.Popen(f'explorer /select,"{explorer_path(path)}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])  # noqa: S607 — macOS system tool on PATH
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))


def open_with_default_app(path: Path) -> bool:
    """Open ``path`` in the program the system uses for its file type; False when it cannot."""
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.absolute())))
