"""Catalog links that ask this computer's collector to compare or play catalog files.

``videx-collector://compare?left=12&right=34`` and ``videx-collector://play?file=12`` carry only
catalog file numbers. Any web page can open such a link, so nothing else is read from it: never
a path, program, or argument (docs/DESIGN.md "Comparing local copies" and "Playing a local
copy"). On Windows the collector registers itself as the handler for the current user, under
HKEY_CURRENT_USER, which needs no administrator rights.
"""

import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCHEME = "videx-collector"
MAX_LINK_LENGTH = 200
_KEY = rf"Software\Classes\{SCHEME}"
_COMMAND_KEY = rf"{_KEY}\shell\open\command"


@dataclass(frozen=True, slots=True)
class CompareRequest:
    left: int
    right: int


@dataclass(frozen=True, slots=True)
class PlayRequest:
    file_id: int


def is_link(text: str) -> bool:
    return text[: len(SCHEME) + 1].lower() == f"{SCHEME}:"


def _file_numbers(text: str, action: str, names: tuple[str, ...]) -> list[int] | None:
    """The file numbers named ``names`` of an ``action`` link, in that order; None for a link
    that is anything else or carries anything more."""
    if len(text) > MAX_LINK_LENGTH or not is_link(text):
        return None
    parts = urlsplit(text.strip())
    # Browsers may add a trailing slash after the host part: "…://compare/?left=…".
    if parts.netloc.lower() != action or parts.path not in ("", "/") or parts.fragment:
        return None
    try:
        query = parse_qs(parts.query, strict_parsing=True)
    except ValueError:
        return None
    if set(query) != set(names):
        return None
    ids: list[int] = []
    for name in names:
        values = query[name]
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
            return None
        number = int(values[0])
        if not 0 < number < 2**63:
            return None
        ids.append(number)
    return ids


def parse_compare_link(text: str) -> tuple[int, int] | None:
    """The (left, right) file numbers of a compare link, or None for anything else."""
    ids = _file_numbers(text, "compare", ("left", "right"))
    if ids is None:
        return None
    left, right = ids
    return None if left == right else (left, right)


def parse_play_link(text: str) -> int | None:
    """The file number of a play link, or None for anything else."""
    ids = _file_numbers(text, "play", ("file",))
    return None if ids is None else ids[0]


def parse_link(text: str) -> CompareRequest | PlayRequest | None:
    """What a catalog link asks for, or None when it is not a valid request."""
    if (pair := parse_compare_link(text)) is not None:
        return CompareRequest(*pair)
    if (file_id := parse_play_link(text)) is not None:
        return PlayRequest(file_id)
    return None


def compare_link(left: int, right: int) -> str:
    return f"{SCHEME}://compare?left={left}&right={right}"


def play_link(file_id: int) -> str:
    return f"{SCHEME}://play?file={file_id}"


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
