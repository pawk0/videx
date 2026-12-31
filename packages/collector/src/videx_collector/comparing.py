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
# Options of video-compare that a file lined up by the collector would clash with. An options
# file may hold any of them.
SHIFT_OPTIONS = ("-t", "--time-shift", "-o", "--options-file")
FILTER_OPTIONS = ("-i", "--filters", "-l", "--left-filters", "-r", "--right-filters")
AUTO_FILTER_OPTIONS = ("--no-auto-filters", "-o", "--options-file")
SKIP_FROM_S = 2.0  # Shorter starts are not worth skipping: the viewer is through them at once.
SKIP_MARGIN_S = 0.5  # Kept before the place where the files line up.
# Console viewers would otherwise open an empty console window on Windows.
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PLACEHOLDER = re.compile(r"\{(left|right)\}")


@dataclass(slots=True)
class CompareSettings:
    """Collector settings for comparing: the viewer, and where to look for catalog files."""

    program: str = ""
    arguments: str = ""
    folders: list[str] = field(default_factory=list[str])
    line_up: bool = True  # Skip an intro only one of the files has.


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


def _is_video_compare(program: str) -> bool:
    return Path(program).stem.lower().startswith(DEFAULT_PROGRAM)


def _has_option(arguments: Sequence[str], options: Sequence[str]) -> bool:
    """Whether ``arguments`` has one of ``options``, also written ``-t5`` or ``--name=value``."""
    return any(
        argument.split("=", 1)[0] == option if option.startswith("--") else argument[:2] == option
        for argument in arguments
        for option in options
    )


def can_shift(argv: Sequence[str]) -> bool:
    """Whether the viewer takes a time shift, and the configured arguments leave it to the
    collector."""
    program, *arguments = argv
    return _is_video_compare(program) and not _has_option(arguments, SHIFT_OPTIONS)


def can_filter(argv: Sequence[str]) -> bool:
    """Whether the viewer takes filters, and the configured arguments leave them to it."""
    program, *arguments = argv
    taken = (*FILTER_OPTIONS, *AUTO_FILTER_OPTIONS)
    return _is_video_compare(program) and not _has_option(arguments, taken)


def shift(argv: Sequence[str], offset: float, filters: tuple[str, str] | None = None) -> list[str]:
    """``argv`` for a video-compare that shows the right file ``offset`` seconds further on than
    the left one, or the left one further on when it is negative. ``filters`` for the left and
    the right file take the place of the viewer's automatic ones (see ``upright``).

    With the shift alone, the viewer would first play through all the extra seconds, scaling and
    showing them. So a filter drops them, unless filters are configured, which it would replace.
    It must let the first frame through: the viewer takes the first frame it gets for the start
    of the file, and would add the shift twice when seeking. Files whose timestamps do not start
    at 0 only have less dropped."""
    program, *arguments = argv
    options = ["--time-shift", f"{offset:.3f}"] if offset else []
    left, right = filters or ("", "")
    if abs(offset) >= SKIP_FROM_S and not _has_option(arguments, FILTER_OPTIONS):
        skip = f"select='lt(n,1)+gte(t,{abs(offset) - SKIP_MARGIN_S:.3f})'"
        if offset > 0:
            right = f"{skip},{right}" if right else skip
        else:
            left = f"{skip},{left}" if left else skip
    if filters is not None:
        options.append("--no-auto-filters")
    if left:
        options += ["--left-filters", left]
    if right:
        options += ["--right-filters", right]
    return [program, *options, *arguments]


def _help(program: str) -> bytes:
    """What the viewer prints for ``--help``; nothing when it cannot be asked."""
    try:
        return subprocess.run(
            [program, "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=HELP_TIMEOUT,
            check=False,
            creationflags=_NO_CONSOLE,
        ).stdout
    except OSError, subprocess.TimeoutExpired:
        return b""  # Starting it reports what is wrong.


def keep_aspect(argv: Sequence[str]) -> list[str]:
    """``argv``, with video-compare told to keep the picture's shape.

    It stretches the picture to its window by default, which distorts any video of another shape
    than a maximized or full-screen window. The option goes first, so that one in the configured
    arguments wins. Releases before 20260502 refuse to start with it, so the help is asked;
    other viewers are left alone."""
    program, *arguments = argv
    if not _is_video_compare(program):
        return list(argv)
    if b"--aspect-view-mode" not in _help(program):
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
