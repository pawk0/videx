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
    Rect,
    ViewerWindows,
    fills,
    fitted,
    placed,
)

LEFT_SCREEN = Rect(0, 0, 1920, 1040)
RIGHT_SCREEN = Rect(1920, 0, 4480, 1400)
FRAME = (16, 39)  # Borders and title bar around a window's client area.


@dataclass
class FakeWindows:
    """Displays side by side, and windows by process number."""

    screens: list[Rect] = field(default_factory=lambda: [LEFT_SCREEN, RIGHT_SCREEN])
    windows: dict[int, Rect | None] = field(default_factory=dict[int, Rect | None])
    moves: list[tuple[int, Rect]] = field(default_factory=list[tuple[int, Rect]])
    # Called after each move, as Windows or the viewer may resize a window that changed display.
    after_move: Callable[[int], None] = lambda _window: None

    def main_window(self, pid: int) -> int | None:
        return pid if pid in self.windows else None

    def rect(self, window: int) -> Rect | None:
        return self.windows.get(window)

    def client_size(self, window: int) -> tuple[int, int] | None:
        rect = self.windows.get(window)
        return None if rect is None else (rect.width - FRAME[0], rect.height - FRAME[1])

    def exists(self, window: int) -> bool:
        return window in self.windows

    def work_area(self, rect: Rect) -> Rect | None:
        for screen in self.screens:
            if screen.left <= rect.left + rect.width // 2 < screen.right:
                return screen
        return None

    def set_rect(self, window: int, rect: Rect) -> None:
        self.windows[window] = rect
        self.moves.append((window, rect))
        self.after_move(window)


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
    assert system.moves == [(7, Rect(2200, 150, 3000, 750))]
    assert not windows.placing()
    assert saved == []  # Where it was put is where it already was remembered.


def test_fills_counts_a_window_spanning_nearly_all_of_the_area_either_way() -> None:
    assert fills(Rect(1920, 0, 2900, 1380), RIGHT_SCREEN)  # Fitted to the height.
    assert fills(Rect(1913, -7, 4487, 1407), RIGHT_SCREEN)  # Maximized.
    assert fills(Rect(1920, 300, 4440, 900), RIGHT_SCREEN)  # Fitted to the width.
    assert not fills(Rect(2000, 100, 3900, 1200), RIGHT_SCREEN)


def test_fitted_keeps_the_picture_shape_and_centres_the_window() -> None:
    window = Rect(0, 0, 640 + 16, 360 + 39)  # A 16:9 picture.
    # 1361 / 360 is less than 2544 / 640, so the height decides: 2420 x 1361 inside the frame.
    assert fitted(window, (640, 360), RIGHT_SCREEN) == Rect(1982, 0, 1982 + 2420 + 16, 1400)
    wide = Rect(0, 0, 1280 + 16, 400 + 39)  # A 16:5 picture: the width decides.
    assert fitted(wide, (1280, 400), RIGHT_SCREEN) == Rect(1920, 283, 4480, 283 + 795 + 39)
    assert fitted(window, (0, 360), RIGHT_SCREEN) is None
    assert fitted(window, (700, 360), RIGHT_SCREEN) is None  # Client wider than the window.


def test_a_window_is_fitted_to_the_display_the_last_one_filled() -> None:
    system = FakeWindows(windows={7: Rect(100, 100, 400 + 16 + 100, 800 + 39 + 100)})
    windows, saved = keeper(system, Rect(2000, 0, 3000, 1400))  # Fitted to the height.
    windows.watch(7, running, now=0)
    assert windows.tick(0)
    fitted_rect = Rect(2852, 0, 2852 + 680 + 16, 1400)  # 400 x 800 scaled to 1361 high.
    assert system.moves == [(7, fitted_rect)]
    assert saved == [fitted_rect]


def test_a_window_resized_on_its_new_display_is_fitted_again_while_it_settles() -> None:
    def rescale(window: int) -> None:
        old = system.windows[window]
        assert old is not None
        if len(system.moves) == 1:  # The new display's scaling shrinks it, once.
            system.windows[window] = Rect(old.left, old.top, old.left + 664, old.top + 399)

    system = FakeWindows(windows={7: Rect(100, 100, 100 + 1296, 100 + 759)}, after_move=rescale)
    windows, saved = keeper(system, Rect(1913, -7, 4487, 1407))  # Maximized there.
    windows.watch(7, running, now=0)
    assert windows.tick(0)
    first = system.moves[0][1]
    assert first.height == 1400
    assert windows.placing()
    assert saved == []  # Not where it was put: not remembered.
    assert windows.tick(0.05)
    assert len(system.moves) == 2
    again = system.moves[1][1]
    assert again.height == 1400  # Fitted again, with the shape it has now.
    assert windows.tick(0.1)
    assert not windows.placing()
    assert saved == [again]


def test_a_window_already_where_it_belongs_after_a_resize_is_left_there() -> None:
    def rescale(window: int) -> None:
        old = system.windows[window]
        assert old is not None
        if len(system.moves) == 1:  # The new display's scaling enlarges it, once.
            system.windows[window] = Rect(old.left, old.top, old.right + 300, old.bottom + 200)

    system = FakeWindows(windows={7: Rect(100, 100, 900, 700)}, after_move=rescale)
    windows, saved = keeper(system, Rect(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    assert windows.tick(0)
    assert windows.tick(0.05)  # Its corner is still in place: only the size changed.
    assert len(system.moves) == 1
    assert not windows.placing()
    assert saved == [Rect(2200, 150, 3300, 950)]


def test_a_window_that_keeps_changing_is_left_alone_after_a_while() -> None:
    def wander(window: int) -> None:
        old = system.windows[window]
        assert old is not None
        system.windows[window] = Rect(old.left + 10, old.top, old.right + 10, old.bottom)

    system = FakeWindows(windows={7: Rect(100, 100, 900, 700)}, after_move=wander)
    windows, saved = keeper(system, Rect(2200, 150, 3000, 750))
    windows.watch(7, running, now=0)
    for step in range(10):
        _ = windows.tick(step * 0.05)
    assert len(system.moves) == 3
    assert not windows.placing()
    assert saved == [Rect(2210, 150, 3010, 750)]
    _ = windows.tick(SETTLE_FOR + 1)
    assert len(system.moves) == 3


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
        wait_until(lambda: system.moves == [(pid, Rect(2200, 150, 3000, 750))])
        system.windows[pid] = Rect(2300, 200, 3100, 800)
        wait_until(lambda: window.settings.value("compare/window") == "2300,200,3100,800")
        window.settings.sync()
        assert make_window(tmp_path).viewer_windows.remembered == Rect(2300, 200, 3100, 800)
    finally:
        for viewer in window.viewers:
            viewer.process.kill()
            _ = viewer.process.wait()
        _ = window.close()
