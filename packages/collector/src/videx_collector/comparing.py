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
# Windows reports a crash as an error NTSTATUS exit code, 0xC0000000 to 0xCFFFFFFF; these
# are the usual ones for a video program.
_CRASHES = {
    0xC0000005: "an access violation",
    0xC0000017: "running out of memory",
    0xC000001D: "an illegal instruction",
    0xC00000FD: "a stack overflow",
    0xC0000374: "heap corruption",
    0xC0000409: "a fatal error it detected itself",
}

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
        return exit_text(code) + (f": {text}" if text else "")

    def finished(self) -> bool:
        return self.process.poll() is not None

    def close(self) -> None:
        """Stop keeping the output; the viewer itself keeps running."""
        self.output.close()


def exit_text(code: int) -> str:
    """How a program with exit ``code`` ended, naming a crash rather than its raw number."""
    if code < 0:  # Linux and macOS: stopped by a signal.
        return f"it was stopped by signal {-code}"
    if code >> 28 == 0xC:
        cause = _CRASHES.get(code)
        return f"it crashed (0x{code:08X}" + (f", {cause})" if cause else ")")
    if code > 0x7FFFFFFF:  # Windows reports exit codes unsigned: exit(-1) reads 4294967295.
        code -= 1 << 32
    return f"it exited with code {code}"


def launch(argv: Sequence[str]) -> Viewer:
    """Start the viewer without waiting for it; OSError when it cannot be started."""
    output = tempfile.TemporaryFile()  # noqa: SIM115 — kept open until the viewer is checked
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            # Console viewers would otherwise open an empty console window on Windows.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except BaseException:
        output.close()
        raise
    return Viewer(process, output)
