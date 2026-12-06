"""Links from catalog pages asking this computer's collector to compare or play catalog files.

``videx-collector://compare?left=12&right=34`` and ``videx-collector://play?file=12`` carry only
file numbers. Any web page can open such a link, so nothing else is ever read from one: no path,
program or argument. On Windows the collector registers itself as their handler for the current
user, which needs no administrator rights.
"""

import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCHEME = "videx-collector"
MAX_LENGTH = 200
_KEY = rf"Software\Classes\{SCHEME}"


@dataclass(frozen=True, slots=True)
class Compare:
    left: int
    right: int


@dataclass(frozen=True, slots=True)
class Play:
    file: int


type Link = Compare | Play


def is_link(text: str) -> bool:
    return text[: len(SCHEME) + 1].lower() == f"{SCHEME}:"


def parse(text: str) -> Link | None:
    """What a link asks for; None for anything malformed, unknown, or carrying more."""
    parts = urlsplit(text.strip())
    query: dict[str, list[str]] = {}
    with suppress(ValueError):  # Not a well-formed query: nothing is read from it.
        query = parse_qs(parts.query, strict_parsing=True) if len(text) <= MAX_LENGTH else {}
    numbers = {
        k: int(v[0])
        for k, v in query.items()
        if len(v) == 1 and v[0].isascii() and v[0].isdigit() and 0 < int(v[0]) < 2**63
    }
    plain = parts.path in ("", "/") and not parts.fragment and len(numbers) == len(query)
    match parts.netloc.lower() if is_link(text) and plain else "", numbers:
        case "compare", {"left": left, "right": right} if len(numbers) == 2 and left != right:
            return Compare(left, right)
        case "play", {"file": file} if len(numbers) == 1:
            return Play(file)
    return None


def handler_command() -> str:
    """What Windows runs for a link: this interpreter, without a console window."""
    interpreter = Path(sys.executable)
    windowless = interpreter.with_name("pythonw.exe")
    return f'"{windowless if windowless.is_file() else interpreter}" -m videx.collector "%1"'


if sys.platform == "win32":
    import winreg

    def register() -> None:
        """Handle these links from now on, for this user; OSError when that fails."""
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Videx Collector")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{_KEY}\shell\open\command") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, handler_command())

else:

    def register() -> None:
        raise OSError("catalog links can only be registered on Windows")
