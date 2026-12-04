"""Open the comparison viewer where its window was last (docs/DESIGN.md "Comparing local copies").

Viewers such as video-compare open on a fixed display and forget where they were moved. While a
viewer the collector started is running, its window's position, and whether it is maximized or
full screen, is remembered; the next viewer's window is moved there as soon as it appears, then
maximized or made full screen again. Windows only: elsewhere nothing is followed.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

FIND_WINDOW_FOR = 15.0  # Seconds to wait for a started viewer to show its window.
# A window moved to a display with other scaling may be moved or resized again just after, and
# a viewer asked to maximize or go full screen does so when it gets to it. For this long after a
# window is placed, where it is is not remembered, and a normal window that is not where it was
# put is put there again, up to PLACE_ATTEMPTS moves in all.
SETTLE_FOR = 1.0
PLACE_ATTEMPTS = 3

type WindowState = Literal["normal", "maximized", "fullscreen"]
STATES: tuple[WindowState, ...] = ("normal", "maximized", "fullscreen")


@dataclass(frozen=True, slots=True)
class Rect:
    """A rectangle in desktop coordinates; ``right`` and ``bottom`` are exclusive."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass(frozen=True, slots=True)
class Placement:
    """Where a window is, and whether it is maximized or full screen there."""

    rect: Rect
    state: WindowState = "normal"

    def text(self) -> str:
        r = self.rect
        corners = f"{r.left},{r.top},{r.right},{r.bottom}"
        return corners if self.state == "normal" else f"{corners},{self.state}"

    @staticmethod
    def parse(text: str) -> Placement | None:
        """The placement written by ``text()``, or None when ``text`` is not one."""
        parts = text.split(",")
        name = parts.pop() if len(parts) == 5 else "normal"
        state = next((s for s in STATES if s == name), None)
        try:
            left, top, right, bottom = (int(p) for p in parts)
        except ValueError:
            return None
        if state is None or right <= left or bottom <= top:
            return None
        return Placement(Rect(left, top, right, bottom), state)


def placed(window: Rect, at: Rect, area: Rect) -> tuple[int, int]:
    """Where ``window``'s top-left corner goes: at ``at``'s, moved as little as needed to keep
    the window inside ``area``. A window larger than ``area`` starts at its top-left corner."""
    x = max(area.left, min(at.left, area.right - window.width))
    y = max(area.top, min(at.top, area.bottom - window.height))
    return x, y


class WindowSystem(Protocol):
    """The few window operations needed; ``Win32Windows`` provides them on Windows."""

    def main_window(self, pid: int) -> int | None:
        """The visible top-level window of process ``pid``, or None while it has none."""
        ...

    def placement(self, window: int) -> Placement | None:
        """Where ``window`` is, or None when it is minimized or gone."""
        ...

    def exists(self, window: int) -> bool: ...

    def work_area(self, rect: Rect) -> Rect | None:
        """The work area of the display ``rect`` is mostly on, or None when it is on none."""
        ...

    def move(self, window: int, x: int, y: int) -> None:
        """Move ``window``'s top-left corner, keeping its size; errors are ignored."""
        ...

    def maximize(self, window: int) -> None:
        """Maximize ``window`` on the display it is on; errors are ignored."""
        ...

    def fullscreen(self, window: int) -> None:
        """Ask the viewer to make ``window`` full screen, by sending it Alt+Enter."""
        ...


@dataclass(slots=True)
class _Watched:
    pid: int
    finished: Callable[[], bool]
    since: float
    window: int | None = None
    settle_until: float | None = None  # Set when the window was placed.
    target: tuple[int, int] | None = None  # Where a normal window's corner was put.
    moves: int = 0


@dataclass(slots=True)
class ViewerWindows:
    """Follow the windows of started viewers. ``tick`` does the work, called from a timer."""

    system: WindowSystem | None
    remembered: Placement | None
    remember: Callable[[Placement], None]
    watched: list[_Watched] = field(default_factory=list[_Watched])

    def watch(self, pid: int, finished: Callable[[], bool], now: float) -> None:
        """Place the window of the viewer just started as process ``pid``, then follow it."""
        if self.system is not None:
            self.watched.append(_Watched(pid, finished, now))

    def placing(self) -> bool:
        """Whether a viewer's window is still awaited or settling, so ``tick`` should come soon."""
        return any(w.window is None or w.settle_until is not None for w in self.watched)

    def tick(self, now: float) -> bool:
        """Place new windows and note where followed ones are; False once none is left."""
        system = self.system
        if system is None:
            return False
        for watched in list(self.watched):
            if watched.window is None:
                if watched.finished() or now - watched.since > FIND_WINDOW_FOR:
                    self.watched.remove(watched)
                    continue
                if (window := system.main_window(watched.pid)) is None:
                    continue
                watched.window = window
                self._place(system, watched, now)
            current = system.placement(watched.window)
            if current is None:
                if watched.finished() or not system.exists(watched.window):
                    self.watched.remove(watched)
                continue
            if watched.settle_until is not None:
                if now <= watched.settle_until:
                    self._keep_in_place(system, watched, current)
                    continue
                watched.settle_until = None
            if current != self.remembered:
                self.remembered = current
                self.remember(current)
        return bool(self.watched)

    def stop(self) -> None:
        """Follow no more windows; the viewers keep running."""
        self.watched.clear()

    def _place(self, system: WindowSystem, watched: _Watched, now: float) -> None:
        """Put a new window where the remembered one was, maximized or full screen if that was.
        A window the viewer opened maximized or full screen itself is left as it is."""
        window, remembered = watched.window, self.remembered
        if window is None or remembered is None:
            return
        current = system.placement(window)
        if current is None or current.state != "normal":
            return
        area = system.work_area(remembered.rect)
        if area is None:  # That display is no longer connected.
            return
        x, y = placed(current.rect, remembered.rect, area)
        watched.settle_until = now + SETTLE_FOR
        if remembered.state == "normal":
            watched.target = (x, y)
        if (x, y) != (current.rect.left, current.rect.top):
            watched.moves += 1
            system.move(window, x, y)
        if remembered.state == "maximized":
            system.maximize(window)
        elif remembered.state == "fullscreen":
            system.fullscreen(window)

    def _keep_in_place(self, system: WindowSystem, watched: _Watched, current: Placement) -> None:
        """Put a settling normal window back where it was put, if it has moved since."""
        target, window = watched.target, watched.window
        if target is None or window is None or current.state != "normal":
            return
        if (current.rect.left, current.rect.top) != target and watched.moves < PLACE_ATTEMPTS:
            watched.moves += 1
            system.move(window, *target)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _GW_OWNER = 4
    _MONITOR_DEFAULTTONULL = 0
    _SWP_NOSIZE, _SWP_NOZORDER, _SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
    _SW_MAXIMIZE = 3
    _WM_KEYUP, _WM_SYSKEYDOWN, _WM_SYSKEYUP = 0x0101, 0x0104, 0x0105
    _VK_RETURN, _VK_MENU = 0x0D, 0x12
    _MAPVK_VK_TO_VSC = 0

    class _MonitorInfo(ctypes.Structure):
        _fields_ = (
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        )

    _user32.EnumWindows.argtypes = (_ENUM_PROC, wintypes.LPARAM)
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = (wintypes.HWND,)
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = (wintypes.HWND,)
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = (wintypes.HWND,)
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.MonitorFromRect.argtypes = (ctypes.POINTER(wintypes.RECT), wintypes.DWORD)
    _user32.MonitorFromRect.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo))
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = (
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    )
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    _user32.ShowWindowAsync.restype = wintypes.BOOL
    _user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
    _user32.MapVirtualKeyW.restype = wintypes.UINT
    _user32.PostMessageW.argtypes = (
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )
    _user32.PostMessageW.restype = wintypes.BOOL

    def _rect(r: wintypes.RECT) -> Rect:
        return Rect(r.left, r.top, r.right, r.bottom)

    def _monitor(rect: Rect) -> _MonitorInfo | None:
        r = wintypes.RECT(rect.left, rect.top, rect.right, rect.bottom)
        monitor = _user32.MonitorFromRect(ctypes.byref(r), _MONITOR_DEFAULTTONULL)
        if not monitor:
            return None
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        if not _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        return info

    def _key(window: int, message: int, key: int, alt: bool, up: bool) -> None:
        """Post one keystroke message, with the flags Windows gives a typed one."""
        scan = _user32.MapVirtualKeyW(key, _MAPVK_VK_TO_VSC)
        flags = 1 | (scan & 0xFF) << 16  # A repeat count of one, and the key's scan code.
        if alt:
            flags |= 1 << 29  # Alt is held.
        if up:
            flags |= 1 << 30 | 1 << 31  # The key was down and is being released.
        _ = _user32.PostMessageW(window, message, key, flags)

    class Win32Windows:
        """Window operations through user32. Coordinates are physical pixels, since Qt makes
        the collector aware of each display's scaling."""

        def main_window(self, pid: int) -> int | None:
            found: list[int] = []

            def visit(hwnd: int | None, _param: int) -> bool:
                owner = wintypes.DWORD()
                _ = _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if (
                    hwnd
                    and owner.value == pid
                    and _user32.IsWindowVisible(hwnd)
                    and not _user32.GetWindow(hwnd, _GW_OWNER)
                ):
                    found.append(hwnd)
                    return False  # Stop enumerating.
                return True

            _ = _user32.EnumWindows(_ENUM_PROC(visit), 0)
            return found[0] if found else None

        def placement(self, window: int) -> Placement | None:
            if not _user32.IsWindow(window) or _user32.IsIconic(window):
                return None
            r = wintypes.RECT()
            if not _user32.GetWindowRect(window, ctypes.byref(r)):
                return None
            rect = _rect(r)
            if _user32.IsZoomed(window):
                return Placement(rect, "maximized")
            # Full screen as video-compare makes it: a borderless window over the whole display.
            info = _monitor(rect)
            if info is not None and _rect(info.rcMonitor) == rect:
                return Placement(rect, "fullscreen")
            return Placement(rect)

        def exists(self, window: int) -> bool:
            return bool(_user32.IsWindow(window))

        def work_area(self, rect: Rect) -> Rect | None:
            info = _monitor(rect)
            return None if info is None else _rect(info.rcWork)

        def move(self, window: int, x: int, y: int) -> None:
            flags = _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE
            _ = _user32.SetWindowPos(window, None, x, y, 0, 0, flags)

        def maximize(self, window: int) -> None:
            _ = _user32.ShowWindowAsync(window, _SW_MAXIMIZE)

        def fullscreen(self, window: int) -> None:
            # video-compare toggles full screen on Alt+Enter, as many players do. The keys are
            # posted to its window rather than typed, so nothing else receives them.
            _key(window, _WM_SYSKEYDOWN, _VK_MENU, alt=True, up=False)
            _key(window, _WM_SYSKEYDOWN, _VK_RETURN, alt=True, up=False)
            _key(window, _WM_SYSKEYUP, _VK_RETURN, alt=True, up=True)
            _key(window, _WM_KEYUP, _VK_MENU, alt=False, up=True)

    def window_system() -> WindowSystem | None:
        return Win32Windows()

else:

    def window_system() -> WindowSystem | None:
        return None
