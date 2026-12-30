"""Whether two files are on different disks, so that reading one does not slow down the other
(docs/DESIGN.md "Comparing local copies").

A hard disk that reads two files at once spends most of the time moving between them. The device
number of a file does not tell: it is that of the volume, and one disk can hold several. So the
disks below the volume are asked for, on Windows and Linux. Whatever cannot be told counts as the
same disk, which costs less when wrong than the other way round.
"""

import os
import sys
from pathlib import Path

# Stands for the disks of all network drives: two of them can be shares of one server.
NETWORK = "network"


def on_different_disks(one: Path, other: Path) -> bool:
    """Whether the two files are known to have no disk in common."""
    try:
        first = _disks(one)
        return bool(first) and bool(second := _disks(other)) and first.isdisjoint(second)
    except OSError, ValueError:
        return False


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _DRIVE_REMOTE = 4
    _SHARE_READ_WRITE = 3
    _OPEN_EXISTING = 3
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _GET_VOLUME_DISK_EXTENTS = 0x560000
    _MAX_EXTENTS = 64
    _MAX_PATH = 32768
    _VOLUME_NAME_LENGTH = 50  # What Windows documents as enough.

    class _DiskExtent(ctypes.Structure):
        _fields_ = (
            ("DiskNumber", wintypes.DWORD),
            ("StartingOffset", wintypes.LARGE_INTEGER),
            ("ExtentLength", wintypes.LARGE_INTEGER),
        )

    class _VolumeDiskExtents(ctypes.Structure):
        _fields_ = (
            ("NumberOfDiskExtents", wintypes.DWORD),
            ("Extents", _DiskExtent * _MAX_EXTENTS),
        )

    _kernel32.GetVolumePathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    _kernel32.GetVolumePathNameW.restype = wintypes.BOOL
    _kernel32.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    _kernel32.GetDriveTypeW.restype = wintypes.UINT
    _kernel32.GetVolumeNameForVolumeMountPointW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
    )
    _kernel32.GetVolumeNameForVolumeMountPointW.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.DeviceIoControl.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    )
    _kernel32.DeviceIoControl.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _disks(path: Path) -> frozenset[str]:
        """The disks ``path`` is on, none when unknown."""
        # Resolved, as a link or a ``subst`` drive leads to another volume.
        root = ctypes.create_unicode_buffer(_MAX_PATH)
        if not _kernel32.GetVolumePathNameW(str(path.resolve(strict=True)), root, _MAX_PATH):
            raise ctypes.WinError(ctypes.get_last_error())
        if _kernel32.GetDriveTypeW(root.value) == _DRIVE_REMOTE:
            return frozenset({NETWORK})
        name = ctypes.create_unicode_buffer(_VOLUME_NAME_LENGTH)
        if not _kernel32.GetVolumeNameForVolumeMountPointW(root.value, name, _VOLUME_NAME_LENGTH):
            raise ctypes.WinError(ctypes.get_last_error())
        # Without the backslash it is the volume, not its top folder. Asking for no access to
        # what it holds needs no extra rights.
        volume = _kernel32.CreateFileW(
            name.value.rstrip("\\"), 0, _SHARE_READ_WRITE, None, _OPEN_EXISTING, 0, None
        )
        if volume == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            found, size = _VolumeDiskExtents(), wintypes.DWORD()
            if not _kernel32.DeviceIoControl(
                volume,
                _GET_VOLUME_DISK_EXTENTS,
                None,
                0,
                ctypes.byref(found),
                ctypes.sizeof(found),
                ctypes.byref(size),
                None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _ = _kernel32.CloseHandle(volume)
        extents = found.Extents[: found.NumberOfDiskExtents]
        return frozenset(str(extent.DiskNumber) for extent in extents)

elif sys.platform == "linux":
    _SYS = Path("/sys")
    _MOUNTS = Path("/proc/self/mountinfo")
    _NETWORK_FILESYSTEMS = {"cifs", "nfs", "nfs4", "smb3"}

    def _disks(path: Path) -> frozenset[str]:
        """The disks ``path`` is on, none when unknown."""
        device = path.stat().st_dev
        number = f"{os.major(device)}:{os.minor(device)}"
        if os.major(device):
            return _disks_below((_SYS / "dev/block" / number).resolve(strict=True))
        # No block device: a network drive, or a filesystem that does not say, such as Btrfs.
        for line in _MOUNTS.read_text(errors="replace").splitlines():
            fields = line.split()
            if fields[2] == number and fields[fields.index("-") + 1] in _NETWORK_FILESYSTEMS:
                return frozenset({NETWORK})
        return frozenset()

    def _disks_below(device: Path) -> frozenset[str]:
        """The disks a block device (its folder in /sys) is made of, none when any is unknown."""
        if (device / "partition").exists():
            device = device.parent
        parts = device / "slaves"  # Of an encrypted, logical or RAID volume.
        if parts.is_dir() and (below := [_disks_below(p.resolve()) for p in parts.iterdir()]):
            return frozenset().union(*below) if all(below) else frozenset()
        # Any other virtual one, such as a mounted image, says nothing about where it is stored.
        virtual = device.parent == _SYS / "devices/virtual/block"
        return frozenset() if virtual else frozenset({device.name})

else:

    def _disks(path: Path) -> frozenset[str]:  # noqa: ARG001 — same call on every system
        return frozenset()
