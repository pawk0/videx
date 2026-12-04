import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from qt_helpers import make_window, wait_until
from videx_collector.comparing import CompareSettings
from videx_collector.viewer_windows import FIND_WINDOW_FOR, Rect, ViewerWindows, placed

LEFT_SCREEN = Rect(0, 0, 1920, 1040)
RIGHT_SCREEN = Rect(1920, 0, 4480, 1400)


@dataclass
class FakeWindows:
    """Displays side by side, and windows by process number."""

    screens: list[Rect] = field(default_factory=lambda: [LEFT_SCREEN, RIGHT_SCREEN])
    windows: dict[int, Rect | None] = field(default_factory=dict[int, Rect | None])
    moves: list[tuple[int, int, int]] = field(default_factory=list[tuple[int, int, int]])

    def main_window(self, pid: int) -> int | None:
        return pid if pid in self.windows else None

    def rect(self, window: int) -> Rect | None:
        return self.windows.get(window)

    def exists(self, window: int) -> bool:
        return window in self.windows

    def work_area(self, rect: Rect) -> Rect | None:
        for screen in self.screens:
            if screen.left <= rect.left + rect.width // 2 < screen.right:
                return screen
        return None

    def move(self, window: int, x: int, y: int) -> None:
        old = self.windows[window]
        assert old is not None
        self.windows[window] = Rect(x, y, x + old.width, y + old.height)
        self.moves.append((window, x, y))


def keeper(system: FakeWindows, remembered: Rect | None) -> tuple[ViewerWindows, list[Rect]]:
    saved: list[Rect] = []
    return ViewerWindows(system, remembered, saved.append), saved


def running() -> bool:
    return False


def test_rect_text_round_trips_and_rejects_anything_else() -> None:
    rect = Rect(-1900, 20, -100, 900)
    assert Rect.parse(rect.text()) == rect
    for text in ("", "1,2,3", "a,b,c,d", "10,10,5,20", "1,2,3,4,5"):
        assert Rect.parse(text) is None


def test_placed_keeps_the_corner_unless_the_window_would_leave_the_area() -> None:
    window = Rect(0, 0, 800, 600)
    assert placed(window, Rect(2000, 100, 2100, 200), RIGHT_SCREEN) == (2000, 100)
    assert placed(window, Rect(4000, 1200, 4100, 1300), RIGHT_SCREEN) == (3680, 800)
    assert placed(window, Rect(-8, -8, 1928, 1048), LEFT_SCREEN) == (0, 0)
    huge = Rect(0, 0, 5000, 3000)
    assert placed(huge, Rect(2500, 300, 2600, 400), RIGHT_SCREEN) == (1920, 0)


def test_a_new_window_moves_where_the_last_one_was() -> None:
    system = FakeWindows()
    windows, saved = keeper(system, Rect(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    assert windows.placing()
    assert windows.tick(0.05)  # Not shown yet.
    system.windows[7] = Rect(100, 100, 900, 700)  # The viewer opens on the first display.
    assert windows.tick(0.1)
    assert system.moves == [(7, 2200, 150)]
    assert not windows.placing()
    assert saved == []  # Where it was put is where it already was remembered.


def test_moving_the_window_is_remembered_until_it_closes() -> None:
    system = FakeWindows(windows={7: Rect(100, 100, 900, 700)})
    windows, saved = keeper(system, None)
    windows.watch(7, running, now=0)
    assert windows.tick(0)
    assert system.moves == []  # Nothing remembered yet: the window stays.
    assert saved == [Rect(100, 100, 900, 700)]
    system.windows[7] = None  # Minimized: its last place is kept.
    assert windows.tick(1)
    system.windows[7] = Rect(2500, 0, 3300, 600)
    assert windows.tick(2)
    assert windows.tick(3)
    assert saved == [Rect(100, 100, 900, 700), Rect(2500, 0, 3300, 600)]
    del system.windows[7]
    assert not windows.tick(4)
    assert windows.remembered == Rect(2500, 0, 3300, 600)


def test_a_disconnected_display_leaves_the_window_where_the_viewer_put_it() -> None:
    system = FakeWindows(screens=[LEFT_SCREEN], windows={7: Rect(100, 100, 900, 700)})
    windows, _saved = keeper(system, Rect(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    _ = windows.tick(0)
    assert system.moves == []


def test_viewers_without_a_window_are_given_up() -> None:
    system = FakeWindows()
    windows, _saved = keeper(system, Rect(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    windows.watch(8, lambda: True, now=0)  # Exited before showing a window.
    assert windows.tick(1)
    assert len(windows.watched) == 1
    assert not windows.tick(FIND_WINDOW_FOR + 1)


def test_without_a_window_system_nothing_is_followed() -> None:
    windows = ViewerWindows(None, None, lambda _rect: None)
    windows.watch(7, running, now=0)
    assert not windows.tick(0)
    assert not windows.watched


@pytest.mark.usefixtures("qapp")
def test_the_collector_places_its_viewer_and_keeps_the_position(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    system = FakeWindows()
    window.viewer_windows.system = system
    window.viewer_windows.remembered = Rect(2200, 150, 3000, 750)
    script = "import sys, time; open(sys.argv[1], 'w').close(); time.sleep(30)"
    started = tmp_path / "started"
    window.save_compare_settings(
        CompareSettings(sys.executable, f'-c "{script}" "{started}" {{left}} {{right}}', [])
    )
    a, b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    _ = a.write_bytes(b"x"), b.write_bytes(b"x")
    try:
        assert window.compare_paths(a, b)
        wait_until(started.exists)
        pid = window.viewers[0].process.pid
        system.windows[pid] = Rect(0, 0, 800, 600)
        wait_until(lambda: system.moves == [(pid, 2200, 150)])
        system.windows[pid] = Rect(2300, 200, 3100, 800)
        wait_until(lambda: window.settings.value("compare/window") == "2300,200,3100,800")
        window.settings.sync()
        assert make_window(tmp_path).viewer_windows.remembered == Rect(2300, 200, 3100, 800)
    finally:
        for viewer in window.viewers:
            viewer.process.kill()
            _ = viewer.process.wait()
        _ = window.close()
