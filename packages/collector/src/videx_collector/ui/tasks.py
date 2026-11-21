"""Run blocking work (hashing, inspection, HTTP) off the UI thread."""

from collections.abc import Callable
from typing import override

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal


class TaskSignals(QObject):
    progress = Signal(object)
    finished = Signal(object)
    failed = Signal(str)


class Task(QRunnable):
    """Calls ``fn(report)``; ``report`` emits progress values back to the UI thread."""

    def __init__(self, fn: Callable[[Callable[[object], None]], object]) -> None:
        super().__init__()
        self.fn = fn
        self.signals = TaskSignals()

    @override
    def run(self) -> None:
        try:
            result = self.fn(self.signals.progress.emit)
        except Exception as exc:  # noqa: BLE001 — surface unexpected failures, don't lose them.
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.signals.finished.emit(result)


# Tasks stay referenced until their result reaches the UI thread. Otherwise Python
# may free a task (and its signals object) right after ``start`` returns, and the
# queued finished/failed signal is silently dropped.
_running: set[Task] = set()


def start(
    fn: Callable[[Callable[[object], None]], object],
    on_finished: Callable[[object], None],
    on_failed: Callable[[str], None],
    on_progress: Callable[[object], None] | None = None,
) -> Task:
    task = Task(fn)
    task.setAutoDelete(False)  # Python owns the task; the pool must not delete it.

    def finished(result: object) -> None:
        _running.discard(task)
        on_finished(result)

    def failed(message: str) -> None:
        _running.discard(task)
        on_failed(message)

    task.signals.finished.connect(finished)
    task.signals.failed.connect(failed)
    if on_progress is not None:
        task.signals.progress.connect(on_progress)
    _running.add(task)
    QThreadPool.globalInstance().start(task)
    return task
