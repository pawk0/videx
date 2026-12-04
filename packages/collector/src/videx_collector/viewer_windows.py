"""Open the comparison viewer where its window was last (docs/DESIGN.md "Comparing local copies").

Viewers such as video-compare open on a fixed display and forget where they were moved. While a
viewer the collector started is running, its window's position is remembered; the next viewer's
window is moved there as soon as it appears, and fitted to that display when the last one filled
it. Windows only: elsewhere nothing is followed.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

FIND_WINDOW_FOR = 15.0  # Seconds to wait for a started viewer to show its window.
# A window spanning this much of its display's work area across or down was fitted to it. Window
# frames and title bars take some room, and so do the borders Windows keeps outside the visible
# edges, so a fitted window is a little smaller (or, when maximized, larger) than the area.
FIT_SHARE = 0.95
# A window moved to a display with other scaling may be resized by Windows or by the viewer
# just after the move; for this long a window that is not where it was put is put there again.
SETTLE_FOR = 1.0
PLACE_ATTEMPTS = 3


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

    def text(self) -> str:
        return f"{self.left},{self.top},{self.right},{self.bottom}"

    @staticmethod
    def parse(text: str) -> Rect | None:
        """The rectangle written by ``text()``, or None when ``text`` is not one."""
        parts = text.split(",")
        try:
            left, top, right, bottom = (int(p) for p in parts)
        except ValueError:
            return None
        if right <= left or bottom <= top:
            return None
        return Rect(left, top, right, bottom)


def placed(window: Rect, at: Rect, area: Rect) -> tuple[int, int]:
    """Where ``window``'s top-left corner goes: at ``at``'s, moved as little as needed to keep
    the window inside ``area``. A window larger than ``area`` starts at its top-left corner."""
    x = max(area.left, min(at.left, area.right - window.width))
    y = max(area.top, min(at.top, area.bottom - window.height))
    return x, y


def fills(window: Rect, area: Rect) -> bool:
    """Whether ``window`` was sized to fit ``area``: it spans nearly all of it across or down."""
    return window.width >= area.width * FIT_SHARE or window.height >= area.height * FIT_SHARE


def fitted(window: Rect, client: tuple[int, int], area: Rect) -> Rect | None:
    """``window`` made as large as fits in ``area``, centred there, keeping the shape of its
    client area (the picture), whose size is ``client``; None when the sizes are unusable."""
    width, height = client
    frame_width, frame_height = window.width - width, window.height - height
    if width <= 0 or height <= 0 or frame_width < 0 or frame_height < 0:
        return None
    scale = min((area.width - frame_width) / width, (area.height - frame_height) / height)
    if scale <= 0:
        return None
    outer_width = round(width * scale) + frame_width
    outer_height = round(height * scale) + frame_height
    x = area.left + (area.width - outer_width) // 2
    y = area.top + (area.height - outer_height) // 2
    return Rect(x, y, x + outer_width, y + outer_height)


class WindowSystem(Protocol):
    """The few window operations needed; ``Win32Windows`` provides them on Windows."""

    def main_window(self, pid: int) -> int | None:
        """The visible top-level window of process ``pid``, or None while it has none."""
        ...

    def rect(self, window: int) -> Rect | None:
        """Where ``window`` is, or None when it is minimized or gone."""
        ...

    def client_size(self, window: int) -> tuple[int, int] | None:
        """The size of ``window``'s client area, inside its frame, or None when unknown."""
        ...

    def exists(self, window: int) -> bool: ...

    def work_area(self, rect: Rect) -> Rect | None:
        """The work area of the display ``rect`` is mostly on, or None when it is on none."""
        ...

    def set_rect(self, window: int, rect: Rect) -> None:
        """Move and size ``window`` to ``rect``; errors are ignored."""
        ...


@dataclass(slots=True)
class _Watched:
    pid: int
    finished: Callable[[], bool]
    since: float
    window: int | None = None
    # Where the window was put, while it may still be moved or resized by others.
    target: Rect | None = None
    placed_at: float = 0.0
    attempts: int = 0


@dataclass(slots=True)
class ViewerWindows:
    """Follow the windows of started viewers. ``tick`` does the work, called from a timer."""

    system: WindowSystem | None
    remembered: Rect | None
    remember: Callable[[Rect], None]
    watched: list[_Watched] = field(default_factory=list[_Watched])

    def watch(self, pid: int, finished: Callable[[], bool], now: float) -> None:
        """Place the window of the viewer just started as process ``pid``, then follow it."""
        if self.system is not None:
            self.watched.append(_Watched(pid, finished, now))

    def placing(self) -> bool:
        """Whether a viewer's window is still awaited or settling, so ``tick`` should come soon."""
        return any(w.window is None or w.target is not None for w in self.watched)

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
                watched.placed_at = now
                self._place(system, watched)
            rect = system.rect(watched.window)
            if rect is None:
                if watched.finished() or not system.exists(watched.window):
                    self.watched.remove(watched)
                continue
            if watched.target is not None:
                if rect == watched.target or now - watched.placed_at > SETTLE_FOR:
                    watched.target = None
                elif watched.attempts < PLACE_ATTEMPTS:
                    self._place(system, watched)
                    continue
                else:
                    watched.target = None
            if rect != self.remembered:
                self.remembered = rect
                self.remember(rect)
        return bool(self.watched)

    def stop(self) -> None:
        """Follow no more windows; the viewers keep running."""
        self.watched.clear()

    def _place(self, system: WindowSystem, watched: _Watched) -> None:
        """Put the window where the remembered one was, fitted to its display if that was."""
        window = watched.window
        remembered = self.remembered
        if window is None or remembered is None or (rect := system.rect(window)) is None:
            return
        area = system.work_area(remembered)
        if area is None:  # That display is no longer connected.
            return
        target = None
        if fills(remembered, area) and (client := system.client_size(window)) is not None:
            target = fitted(rect, client, area)
        if target is None:
            x, y = placed(rect, remembered, area)
            target = Rect(x, y, x + rect.width, y + rect.height)
        watched.attempts += 1
        watched.target = None
        if target != rect:
            system.set_rect(window, target)
            watched.target = target


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _GW_OWNER = 4
    _MONITOR_DEFAULTTONULL = 0
    _SWP_NOZORDER, _SWP_NOACTIVATE = 0x0004, 0x0010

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
    _user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    _user32.GetClientRect.restype = wintypes.BOOL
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

    def _rect(r: wintypes.RECT) -> Rect:
        return Rect(r.left, r.top, r.right, r.bottom)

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

        def rect(self, window: int) -> Rect | None:
            if not _user32.IsWindow(window) or _user32.IsIconic(window):
                return None
            r = wintypes.RECT()
            if not _user32.GetWindowRect(window, ctypes.byref(r)):
                return None
            return _rect(r)

        def client_size(self, window: int) -> tuple[int, int] | None:
            r = wintypes.RECT()
            if not _user32.GetClientRect(window, ctypes.byref(r)):
                return None
            return r.right - r.left, r.bottom - r.top

        def exists(self, window: int) -> bool:
            return bool(_user32.IsWindow(window))

        def work_area(self, rect: Rect) -> Rect | None:
            r = wintypes.RECT(rect.left, rect.top, rect.right, rect.bottom)
            monitor = _user32.MonitorFromRect(ctypes.byref(r), _MONITOR_DEFAULTTONULL)
            if not monitor:
                return None
            info = _MonitorInfo()
            info.cbSize = ctypes.sizeof(_MonitorInfo)
            if not _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return None
            return _rect(info.rcWork)

        def set_rect(self, window: int, rect: Rect) -> None:
            flags = _SWP_NOZORDER | _SWP_NOACTIVATE
            _ = _user32.SetWindowPos(
                window, None, rect.left, rect.top, rect.width, rect.height, flags
            )

    def window_system() -> WindowSystem | None:
        return Win32Windows()

else:

    def window_system() -> WindowSystem | None:
        return None
