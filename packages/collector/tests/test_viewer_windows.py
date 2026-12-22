import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from qt_helpers import make_window, wait_until
from videx_collector.comparing import CompareSettings
from videx_collector.viewer_windows import (
    FIND_WINDOW_FOR,
    SETTLE_FOR,
    Placement,
    Rect,
    ViewerWindows,
    placed,
)

LEFT_SCREEN = Rect(0, 0, 1920, 1040)
RIGHT_SCREEN = Rect(1920, 0, 4480, 1400)
RIGHT_MAXIMIZED = Rect(1913, -7, 4487, 1407)


def normal(left: int, top: int, right: int, bottom: int) -> Placement:
    return Placement(Rect(left, top, right, bottom))


@dataclass
class FakeWindows:
    """Displays side by side, and windows by process number. Maximizing and going full screen
    take effect at once unless ``slow`` is set."""

    screens: list[Rect] = field(default_factory=lambda: [LEFT_SCREEN, RIGHT_SCREEN])
    windows: dict[int, Placement | None] = field(default_factory=dict[int, Placement | None])
    calls: list[tuple[str, int, int, int]] = field(default_factory=list[tuple[str, int, int, int]])
    # Called after each move, as Windows or the viewer may move a window that changed display.
    after_move: Callable[[int], None] = lambda _window: None
    slow: bool = False

    def main_window(self, pid: int) -> int | None:
        return pid if pid in self.windows else None

    def placement(self, window: int) -> Placement | None:
        return self.windows.get(window)

    def exists(self, window: int) -> bool:
        return window in self.windows

    def work_area(self, rect: Rect) -> Rect | None:
        for screen in self.screens:
            if screen.left <= rect.left + rect.width // 2 < screen.right:
                return screen
        return None

    def rect_of(self, window: int) -> Rect:
        current = self.windows[window]
        assert current is not None
        return current.rect

    def move(self, window: int, x: int, y: int) -> None:
        old = self.rect_of(window)
        self.windows[window] = normal(x, y, x + old.width, y + old.height)
        self.calls.append(("move", window, x, y))
        self.after_move(window)

    def maximize(self, window: int) -> None:
        self.calls.append(("maximize", window, 0, 0))
        if not self.slow:
            area = self.work_area(self.rect_of(window))
            assert area is not None
            self.windows[window] = Placement(
                Rect(area.left - 7, area.top - 7, area.right + 7, area.bottom + 7), "maximized"
            )

    def fullscreen(self, window: int) -> None:
        self.calls.append(("fullscreen", window, 0, 0))
        if not self.slow:
            area = self.work_area(self.rect_of(window))
            assert area is not None
            self.windows[window] = Placement(area, "fullscreen")


def keeper(
    system: FakeWindows, remembered: Placement | None
) -> tuple[ViewerWindows, list[Placement]]:
    saved: list[Placement] = []
    return ViewerWindows(system, remembered, saved.append), saved


def running() -> bool:
    return False


def settle(windows: ViewerWindows, start: float = 0) -> float:
    """Tick until the windows have settled; the time of the last tick."""
    now = start
    while windows.placing() and now < start + 10:
        now += 0.05
        _ = windows.tick(now)
    return now


def test_placement_text_round_trips_and_rejects_anything_else() -> None:
    for placement in (
        normal(-1900, 20, -100, 900),
        Placement(RIGHT_MAXIMIZED, "maximized"),
        Placement(RIGHT_SCREEN, "fullscreen"),
    ):
        assert Placement.parse(placement.text()) == placement
    assert normal(1, 2, 3, 4).text() == "1,2,3,4"
    for text in ("", "1,2,3", "a,b,c,d", "10,10,5,20", "1,2,3,4,5", "1,2,3,4,minimized"):
        assert Placement.parse(text) is None


def test_placed_keeps_the_corner_unless_the_window_would_leave_the_area() -> None:
    window = Rect(0, 0, 800, 600)
    assert placed(window, Rect(2000, 100, 2100, 200), RIGHT_SCREEN) == (2000, 100)
    assert placed(window, Rect(4000, 1200, 4100, 1300), RIGHT_SCREEN) == (3680, 800)
    assert placed(window, RIGHT_MAXIMIZED, RIGHT_SCREEN) == (1920, 0)
    huge = Rect(0, 0, 5000, 3000)
    assert placed(huge, Rect(2500, 300, 2600, 400), RIGHT_SCREEN) == (1920, 0)


def test_a_new_window_moves_where_the_last_one_was() -> None:
    system = FakeWindows()
    windows, saved = keeper(system, normal(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    assert windows.placing()
    assert windows.tick(0.05)  # Not shown yet.
    system.windows[7] = normal(100, 100, 900, 700)  # The viewer opens on the first display.
    assert windows.tick(0.1)
    assert system.calls == [("move", 7, 2200, 150)]
    assert windows.placing()  # Settling.
    _ = settle(windows, 0.1)
    assert saved == []  # Where it was put is where it already was remembered.


def test_a_maximized_window_is_maximized_again_on_its_display() -> None:
    system = FakeWindows(windows={7: normal(100, 100, 900, 700)})
    windows, saved = keeper(system, Placement(RIGHT_MAXIMIZED, "maximized"))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    assert system.calls == [("move", 7, 1920, 0), ("maximize", 7, 0, 0)]
    _ = settle(windows)
    assert saved == []
    assert system.windows[7] == Placement(RIGHT_MAXIMIZED, "maximized")


def test_a_full_screen_window_is_made_full_screen_again_on_its_display() -> None:
    system = FakeWindows(windows={7: normal(100, 100, 900, 700)})
    windows, saved = keeper(system, Placement(RIGHT_SCREEN, "fullscreen"))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    assert system.calls == [("move", 7, 1920, 0), ("fullscreen", 7, 0, 0)]
    _ = settle(windows)
    assert saved == []


def test_a_viewer_that_never_goes_full_screen_is_remembered_as_it_is() -> None:
    system = FakeWindows(windows={7: normal(100, 100, 900, 700)}, slow=True)
    windows, saved = keeper(system, Placement(RIGHT_SCREEN, "fullscreen"))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    _ = settle(windows)
    assert system.calls == [("move", 7, 1920, 0), ("fullscreen", 7, 0, 0)]
    assert saved == [normal(1920, 0, 2720, 600)]


def test_a_window_the_viewer_opened_maximized_is_left_alone() -> None:
    system = FakeWindows(windows={7: Placement(Rect(-7, -7, 1927, 1047), "maximized")})
    windows, saved = keeper(system, normal(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    assert system.calls == []
    assert saved == [Placement(Rect(-7, -7, 1927, 1047), "maximized")]


def test_a_window_moved_again_while_it_settles_is_put_back() -> None:
    def nudge(window: int) -> None:
        if len(system.calls) == 1:  # The new display's scaling moves it, once.
            old = system.rect_of(window)
            system.windows[window] = normal(old.left + 40, old.top + 20, old.right, old.bottom)

    system = FakeWindows(windows={7: normal(100, 100, 900, 700)}, after_move=nudge)
    windows, saved = keeper(system, normal(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    assert windows.tick(0)
    assert saved == []  # Not where it was put: not remembered.
    _ = settle(windows)
    assert system.calls == [("move", 7, 2200, 150), ("move", 7, 2200, 150)]
    assert saved == [normal(2200, 150, 2960, 730)]


def test_a_window_that_keeps_moving_is_left_alone_after_a_few_tries() -> None:
    def wander(window: int) -> None:
        old = system.rect_of(window)
        system.windows[window] = normal(old.left + 10, old.top, old.right + 10, old.bottom)

    system = FakeWindows(windows={7: normal(100, 100, 900, 700)}, after_move=wander)
    windows, saved = keeper(system, normal(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    end = settle(windows)
    assert end > SETTLE_FOR
    assert len(system.calls) == 3
    assert saved == [normal(2210, 150, 3010, 750)]


def test_moving_the_window_is_remembered_until_it_closes() -> None:
    system = FakeWindows(windows={7: normal(100, 100, 900, 700)})
    windows, saved = keeper(system, None)
    windows.watch(7, running, now=0)
    assert windows.tick(0)
    assert system.calls == []  # Nothing remembered yet: the window stays.
    assert not windows.placing()
    assert saved == [normal(100, 100, 900, 700)]
    system.windows[7] = None  # Minimized: its last place is kept.
    assert windows.tick(1)
    system.windows[7] = Placement(RIGHT_MAXIMIZED, "maximized")
    assert windows.tick(2)
    assert windows.tick(3)
    assert saved == [normal(100, 100, 900, 700), Placement(RIGHT_MAXIMIZED, "maximized")]
    del system.windows[7]
    assert not windows.tick(4)
    assert windows.remembered == Placement(RIGHT_MAXIMIZED, "maximized")


def test_a_disconnected_display_leaves_the_window_where_the_viewer_put_it() -> None:
    system = FakeWindows(screens=[LEFT_SCREEN], windows={7: normal(100, 100, 900, 700)})
    windows, _saved = keeper(system, Placement(RIGHT_MAXIMIZED, "maximized"))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    assert system.calls == []


def test_viewers_without_a_window_are_given_up() -> None:
    system = FakeWindows()
    windows, _saved = keeper(system, normal(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    windows.watch(8, lambda: True, now=0)  # Exited before showing a window.
    assert windows.tick(1)
    assert len(windows.watched) == 1
    assert not windows.tick(FIND_WINDOW_FOR + 1)


def test_without_a_window_system_nothing_is_followed() -> None:
    windows = ViewerWindows(None, None, lambda _placement: None)
    windows.watch(7, running, now=0)
    assert not windows.tick(0)
    assert not windows.watched


@pytest.mark.usefixtures("qapp")
def test_the_collector_places_its_viewer_and_keeps_the_position(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    system = FakeWindows()
    window.copies.windows.system = system
    window.copies.windows.remembered = Placement(RIGHT_MAXIMIZED, "maximized")
    script = "import sys, time; open(sys.argv[1], 'w').close(); time.sleep(30)"
    started = tmp_path / "started"
    window.settings.compare = CompareSettings(
        sys.executable, f'-c "{script}" "{started}" {{left}} {{right}}', []
    )
    a, b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    _ = a.write_bytes(b"x"), b.write_bytes(b"x")
    try:
        assert window.copies.compare_paths(a, b)
        wait_until(started.exists)
        pid = window.copies.viewers[0].process.pid
        system.windows[pid] = normal(0, 0, 800, 600)
        wait_until(lambda: system.calls == [("move", pid, 1920, 0), ("maximize", pid, 0, 0)])
        system.windows[pid] = normal(2300, 200, 3100, 800)  # Restored and moved.
        wait_until(lambda: window.settings.store.value("compare/window") == "2300,200,3100,800")
        system.windows[pid] = Placement(RIGHT_SCREEN, "fullscreen")
        wait_until(
            lambda: window.settings.store.value("compare/window") == "1920,0,4480,1400,fullscreen"
        )
        window.settings.store.sync()
        restarted = make_window(tmp_path).copies.windows.remembered
        assert restarted == Placement(RIGHT_SCREEN, "fullscreen")
    finally:
        for viewer in window.copies.viewers:
            viewer.process.kill()
            _ = viewer.process.wait()
        _ = window.close()
