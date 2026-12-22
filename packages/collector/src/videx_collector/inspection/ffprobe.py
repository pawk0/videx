"""Run ffprobe and read its JSON report, whatever state it ends in."""

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import IO

# Where ffprobe writes its report: standard output, through FFmpeg's own output, which ffprobe
# flushes and closes before it exits. Printed the default way, the end of the report (the
# closing brackets after the last section) waits in the C runtime's buffer for the flush at
# exit. On Windows that flush is sometimes lost, more often on a busy computer, when FFmpeg's
# libraries load GLib's GIO (conda-forge's FFmpeg 9.1 does, through librsvg): GIO's thread
# that reads the registry is still working at exit, and the process ends while its libraries
# are unloaded, before the flush, with exit code 0 and the JSON cut short.
FFPROBE_OUTPUT = ("-o", "pipe:1")
# How long ffprobe gets to exit once its report is complete (and nothing went to stderr), before
# it is killed and the report used. On Windows ffprobe sometimes never exits: when it exits,
# Windows ends its other threads first, and KernelBase, unloading, then waits forever on the
# one-time setup of its table for listing HKEY_CLASSES_ROOT (gClassesEnumTableInit) if one of
# those threads had started it: GIO's thread that reads the registry, in FFmpeg builds that
# load GIO (conda-forge's 9.1 does, through librsvg). By then the report is complete, since
# FFPROBE_OUTPUT writes and closes it before ffprobe's main returns.
FFPROBE_EXIT_GRACE_S = 5.0
# How often a running ffprobe is checked, and how long it gets to go once killed.
FFPROBE_POLL_S = 0.2
FFPROBE_KILL_WAIT_S = 10.0
# What ffprobe says of a file whose content it cannot use (AVERROR_INVALIDDATA), rather than of
# one it could not get at, or of a broken installation.
INVALID_DATA = b"Invalid data found when processing input"
# How far the MPEG-TS demuxer looks for the next packet after damage, as an input option: the
# largest it takes. By default it gives up after 64 KiB, and ffprobe still exits 0, so a
# zero-filled piece of a download would end the listing there without a word.
MPEGTS_INPUT = ("-resync_size", str(2**31 - 1))


class InspectionError(Exception):
    """Media inspection failed; the fingerprint can still be collected."""


class FfprobeFailed(InspectionError):
    """ffprobe ran and refused the file; ``invalid`` when it said the data is."""

    def __init__(self, invalid: bool) -> None:
        super().__init__("ffprobe could not read this file")
        self.invalid = invalid


def find_ffprobe(configured: str | None = None) -> str | None:
    if configured:
        return configured
    return shutil.which("ffprobe")


def input_options(container: str | None) -> tuple[str, ...]:
    """The options to put before ``-i`` when reading packets."""
    return MPEGTS_INPUT if container == "mpegts" else ()


class _PipeReader:
    """Reads a pipe on a thread of its own, so a process never waits on a full pipe and what it
    wrote so far can be looked at while it runs."""

    def __init__(self, pipe: IO[bytes] | None) -> None:
        self.chunks: list[bytes] = []
        self.changed = time.monotonic()  # When the last bytes came.
        self._thread = threading.Thread(target=self._read, args=(pipe,), daemon=True)
        self._thread.start()

    def _read(self, pipe: IO[bytes] | None) -> None:
        if pipe is None:
            return
        with pipe:
            while chunk := os.read(pipe.fileno(), 65536):
                self.chunks.append(chunk)
                self.changed = time.monotonic()

    def data(self) -> bytes:
        return b"".join(self.chunks)

    def closed(self, timeout: float) -> bool:
        """Whether the pipe is closed (end of file), waiting up to ``timeout`` seconds."""
        self._thread.join(max(0.0, timeout))
        return not self._thread.is_alive()


@dataclass(frozen=True, slots=True)
class FfprobeRun:
    # None when ffprobe was killed after its report was complete, as it did not exit.
    returncode: int | None
    stdout: bytes
    stderr: bytes


def _parses(data: bytes) -> bool:
    try:
        json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return False
    return True


def _ffprobe_process(argv: list[str], timeout: float) -> FfprobeRun:
    """Run ffprobe as ``subprocess.run`` with ``capture_output`` would, but once its report is
    complete and stderr empty, give it ``FFPROBE_EXIT_GRACE_S`` to exit, then kill it and keep
    the report (see ``FFPROBE_EXIT_GRACE_S``). Raises ``subprocess.TimeoutExpired`` after
    ``timeout`` seconds in all, and ``OSError`` when it cannot start."""
    process = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # The collector has no console, so on Windows each run would flash a new one.
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out, err = _PipeReader(process.stdout), _PipeReader(process.stderr)
    deadline = time.monotonic() + timeout
    tried = -1  # How much of the output was last tried as a complete report.
    try:
        while True:
            try:
                returncode = process.wait(FFPROBE_POLL_S)
            except subprocess.TimeoutExpired:
                pass
            else:
                # At least a moment for the pipes, even for a run that ended at the deadline.
                left = max(deadline - time.monotonic(), 1.0)
                if out.closed(left) and err.closed(left):
                    return FfprobeRun(returncode, out.data(), err.data())
                raise subprocess.TimeoutExpired(argv, timeout)
            now = time.monotonic()
            if now >= deadline:
                raise subprocess.TimeoutExpired(argv, timeout)
            size = sum(map(len, out.chunks))
            if now - out.changed >= FFPROBE_EXIT_GRACE_S and not err.chunks and size != tried:
                tried = size
                data = out.data()
                if _parses(data):
                    return FfprobeRun(None, data, b"")
    finally:
        if process.poll() is None:
            process.kill()
            # One that outlives this is left behind; its pipes close when it finally goes.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(FFPROBE_KILL_WAIT_S)


def run_ffprobe(executable: str, args: list[str], timeout: float) -> object:
    """The JSON report of one ffprobe run. Raises ``FfprobeFailed`` when ffprobe refused the file,
    and otherwise ``InspectionError`` when there is no usable report."""
    argv = [executable, "-v", "error", "-print_format", "json", *FFPROBE_OUTPUT, *args]
    try:
        completed = _ffprobe_process(argv, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InspectionError(f"ffprobe could not run: {exc}") from exc
    if completed.returncode not in (0, None):
        raise FfprobeFailed(INVALID_DATA in completed.stderr)
    try:
        return json.loads(completed.stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise InspectionError("ffprobe returned unreadable output") from exc
