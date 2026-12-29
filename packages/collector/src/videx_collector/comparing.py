"""Start an external viewer on two local copies (docs/DESIGN.md "Comparing local copies").

Videx plays no video itself. The configured program is started directly, never through a shell,
with ``{left}`` and ``{right}`` in its arguments replaced by the two paths.
"""

import re
import shlex
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

DEFAULT_PROGRAM = "video-compare"
DEFAULT_ARGUMENTS = "{left} {right}"
OUTPUT_LIMIT = 400  # Characters of the viewer's last output shown when it fails.
HELP_TIMEOUT = 3.0  # Seconds video-compare may take to print its help.
# Console viewers would otherwise open an empty console window on Windows.
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PLACEHOLDER = re.compile(r"\{(left|right)\}")


@dataclass(slots=True)
class CompareSettings:
    """Collector settings for comparing: the viewer, and where to look for catalog files."""

    program: str = ""
    arguments: str = ""
    folders: list[str] = field(default_factory=list[str])


def compare_argv(program: str, arguments: str, left: Path, right: Path) -> list[str]:
    """The command line for comparing ``left`` with ``right``; ValueError when unusable."""
    program = program.strip() or DEFAULT_PROGRAM
    try:
        tokens = shlex.split(arguments.strip() or DEFAULT_ARGUMENTS)
    except ValueError as exc:
        raise ValueError(f"the compare arguments cannot be read: {exc}") from exc
    found = {m.group(1) for token in tokens for m in _PLACEHOLDER.finditer(token)}
    if found != {"left", "right"}:
        raise ValueError("the compare arguments must contain both {left} and {right}")
    paths = {"left": str(left), "right": str(right)}
    # One pass per token, so a path that itself contains "{right}" is never substituted again.
    return [program, *(_PLACEHOLDER.sub(lambda m: paths[m.group(1)], t) for t in tokens)]


def keep_aspect(argv: Sequence[str]) -> list[str]:
    """``argv``, with video-compare told to keep the picture's shape.

    It stretches the picture to its window by default, which distorts any video of another shape
    than a maximized or full-screen window. The option goes first, so that one in the configured
    arguments wins. Releases before 20260502 refuse to start with it, so the help is asked;
    other viewers are left alone."""
    program, *arguments = argv
    if not Path(program).stem.lower().startswith(DEFAULT_PROGRAM):
        return list(argv)
    try:
        shown = subprocess.run(
            [program, "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=HELP_TIMEOUT,
            check=False,
            creationflags=_NO_CONSOLE,
        ).stdout
    except OSError, subprocess.TimeoutExpired:
        return list(argv)  # Starting it reports what is wrong.
    if b"--aspect-view-mode" not in shown:
        return list(argv)
    return [program, "--aspect-view-mode", "original", *arguments]


@dataclass(slots=True)
class Viewer:
    """A started viewer. Its output goes to a temporary file, read only if it fails."""

    process: subprocess.Popen[bytes]
    output: IO[bytes]

    def failure(self) -> str | None:
        """Why the viewer stopped, once it has exited with an error; otherwise None."""
        code = self.process.poll()
        if code is None or code == 0:
            return None
        try:
            _ = self.output.seek(0)
            text = self.output.read().decode(errors="replace").strip()
        except OSError, ValueError:
            text = ""
        if len(text) > OUTPUT_LIMIT:
            text = "…" + text[-OUTPUT_LIMIT:]
        return f"it exited with code {code}" + (f": {text}" if text else "")

    def finished(self) -> bool:
        return self.process.poll() is not None

    def close(self) -> None:
        """Stop keeping the output; the viewer itself keeps running."""
        self.output.close()


def launch(argv: Sequence[str]) -> Viewer:
    """Start the viewer without waiting for it; OSError when it cannot be started."""
    output = tempfile.TemporaryFile()  # noqa: SIM115 — kept open until the viewer is checked
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=_NO_CONSOLE,
        )
    except BaseException:
        output.close()
        raise
    return Viewer(process, output)
