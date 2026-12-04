"""Run blocking work (hashing, inspection, HTTP) off the UI thread."""

import gc
from collections.abc import Callable
from typing import cast, override

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal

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


# How often the UI thread checks whether a garbage collection is due.
COLLECT_INTERVAL_MS = 500


def collect_garbage_on_ui_thread(parent: QObject) -> None:
    """From now on, run Python's cyclic garbage collection only on the UI thread.

    Left automatic, a collection runs on whichever thread is allocating when it is due, often
    a worker running a task. A Qt object it frees there, such as a closed window or dialog kept
    alive only by its own signal connections, is destroyed on the wrong thread: the UI thread
    then crashes on the timers and events that object left behind.
    """
    gc.disable()
    timer = QTimer(parent)  # Qt keeps the timer alive with its parent.
    _ = timer.timeout.connect(collect_if_due)
    timer.start(COLLECT_INTERVAL_MS)


def collect_if_due() -> None:
    """Collect the oldest generation that automatic collection would have collected by now."""
    counts, thresholds = gc.get_count(), gc.get_threshold()
    for generation in (2, 1, 0):
        if 0 < thresholds[generation] < counts[generation]:
            _ = gc.collect(generation)
            return
