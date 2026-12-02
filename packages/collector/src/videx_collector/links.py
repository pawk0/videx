"""Catalog links that ask this computer's collector to compare two files.

``videx-collector://compare?left=12&right=34`` carries only catalog file numbers. Any web page
can open such a link, so nothing else is read from it: never a path, program, or argument
(docs/DESIGN.md "Comparing local copies"). On Windows the collector registers itself as the
handler for the current user, under HKEY_CURRENT_USER, which needs no administrator rights.
"""

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCHEME = "videx-collector"
MAX_LINK_LENGTH = 200
_KEY = rf"Software\Classes\{SCHEME}"
_COMMAND_KEY = rf"{_KEY}\shell\open\command"


def is_link(text: str) -> bool:
    return text[: len(SCHEME) + 1].lower() == f"{SCHEME}:"


def parse_compare_link(text: str) -> tuple[int, int] | None:
    """The (left, right) file numbers of a compare link, or None for anything else."""
    if len(text) > MAX_LINK_LENGTH or not is_link(text):
        return None
    parts = urlsplit(text.strip())
    # Browsers may add a trailing slash after the host part: "…://compare/?left=…".
    if parts.netloc.lower() != "compare" or parts.path not in ("", "/") or parts.fragment:
        return None
    try:
        query = parse_qs(parts.query, strict_parsing=True)
    except ValueError:
        return None
    if set(query) != {"left", "right"}:
        return None
    ids: list[int] = []
    for name in ("left", "right"):
        values = query[name]
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
            return None
        number = int(values[0])
        if not 0 < number < 2**63:
            return None
        ids.append(number)
    left, right = ids
    return None if left == right else (left, right)


def compare_link(left: int, right: int) -> str:
    return f"{SCHEME}://compare?left={left}&right={right}"


def handler_command() -> str:
    """The command Windows runs for a link: this interpreter, without a console window."""
    interpreter = Path(sys.executable)
    windowless = interpreter.with_name("pythonw.exe")
    if windowless.is_file():
        interpreter = windowless
    return f'"{interpreter}" -m videx_collector "%1"'


def can_register() -> bool:
    return sys.platform == "win32"


if sys.platform == "win32":
    import winreg

    def registered_command() -> str | None:
        """The command currently registered for these links, or None."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _COMMAND_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, "")
        except OSError:
            return None
        return value if isinstance(value, str) else None

    def register(command: str) -> None:
        """Make ``command`` the handler for these links for the current user; OSError if not."""
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Videx Collector")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _COMMAND_KEY) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)

    def unregister() -> None:
        """Remove the registration; OSError on failure. Nothing happens when there is none."""
        for sub in (_COMMAND_KEY, rf"{_KEY}\shell\open", rf"{_KEY}\shell", _KEY):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except FileNotFoundError:
                continue

else:

    def registered_command() -> str | None:
        return None

    def register(command: str) -> None:
        raise OSError(f"catalog links can only be registered on Windows, not for {command!r}")

    def unregister() -> None:
        return None
