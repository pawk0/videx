"""Run blocking work (hashing, inspection, HTTP) off the UI thread."""

from collections.abc import Callable
from typing import cast, override

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

# Sends one progress value from the worker to ``on_progress`` on the UI thread.
type Report = Callable[[object], None]


class TaskSignals(QObject):
    progress = Signal(object)
    finished = Signal(object)
    failed = Signal(str)


class Task(QRunnable):
    """Calls ``fn(report)``; ``report`` emits progress values back to the UI thread."""

    def __init__(self, fn: Callable[[Report], object]) -> None:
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


def start[T](
    fn: Callable[[Report], T],
    on_finished: Callable[[T], None],
    on_failed: Callable[[str], None],
    on_progress: Callable[[object], None] | None = None,
) -> Task:
    """Run ``fn(report)`` on the thread pool; its result reaches ``on_finished`` on the UI thread.

    An exception in ``fn`` reaches ``on_failed`` as text instead.
    """
    task = Task(fn)
    task.setAutoDelete(False)  # Python owns the task; the pool must not delete it.

    def finished(result: object) -> None:
        _running.discard(task)
        on_finished(cast(T, result))  # The signal carries exactly what ``fn`` returned.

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
