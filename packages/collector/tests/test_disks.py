"""Telling whether two files are on different disks (``videx_collector.disks``)."""

import sys
from pathlib import Path

import pytest

from videx_collector import disks
from videx_collector.disks import on_different_disks


def test_a_file_shares_its_disk_with_itself_and_an_unknown_one(tmp_path: Path) -> None:
    path = tmp_path / "a.mkv"
    _ = path.write_bytes(b"")
    assert not on_different_disks(path, path)
    assert not on_different_disks(path, tmp_path / "missing.mkv")


@pytest.mark.parametrize(
    ("one", "other", "different"),
    [
        ({"sda"}, {"sdb"}, True),
        ({"sda"}, {"sda"}, False),
        ({"sda", "sdb"}, {"sdb", "sdc"}, False),
        ({"sda"}, {disks.NETWORK}, True),
        ({disks.NETWORK}, {disks.NETWORK}, False),
        ({"sda"}, set[str](), False),
        (set[str](), {"sda"}, False),
        (set[str](), set[str](), False),
    ],
)
def test_only_disks_known_to_differ_count(
    monkeypatch: pytest.MonkeyPatch, one: set[str], other: set[str], different: bool
) -> None:
    found = {"a": frozenset(one), "b": frozenset(other)}

    def named(path: Path) -> frozenset[str]:
        return found[path.name]

    monkeypatch.setattr(disks, "_disks", named)
    assert on_different_disks(Path("a"), Path("b")) is different


if sys.platform == "win32":

    def test_windows_names_the_disk_of_a_volume(tmp_path: Path) -> None:
        found = disks._disks(tmp_path)
        assert found and all(disk.isdecimal() for disk in found)


elif sys.platform == "linux":
    import os
    from types import SimpleNamespace

    @pytest.fixture
    def _system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """What Linux says of its devices and mounts."""
        pci, virtual = "devices/pci0/block", "devices/virtual/block"
        devices = {
            "8:1": f"{pci}/sda/sda1",
            "8:2": f"{pci}/sda/sda2",
            "8:16": f"{pci}/sdb",
            "8:33": f"{pci}/sdc/sdc1",
            "253:0": f"{virtual}/dm-0",  # Encrypted, on sda2.
            "253:1": f"{virtual}/dm-1",  # A logical volume on dm-0 and sdb.
            "253:2": f"{virtual}/dm-2",  # On sdb and a mounted image.
            "7:0": f"{virtual}/loop0",
        }
        below = {"dm-0": ["8:2"], "dm-1": ["253:0", "8:16"], "dm-2": ["8:16", "7:0"]}
        sys_folder = tmp_path / "sys"
        numbers = sys_folder / "dev/block"
        numbers.mkdir(parents=True)
        for number, place in devices.items():
            folder = sys_folder / place
            (folder / "slaves").mkdir(parents=True)
            if folder.name[-1].isdecimal() and folder.name.startswith("sd"):
                (folder / "slaves").rmdir()
                _ = (folder / "partition").write_text("1\n")
            (numbers / number).symlink_to(folder)
        for name, parts in below.items():
            for part in parts:
                target = sys_folder / devices[part]
                (sys_folder / virtual / name / "slaves" / target.name).symlink_to(target)
        mounts = tmp_path / "mountinfo"
        _ = mounts.write_text(
            "28 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
            "40 28 0:50 / /mnt/nas rw,relatime shared:7 master:2 - cifs //nas/films rw\n"
            "41 28 0:51 / /mnt/other rw,relatime - nfs4 nas:/films rw\n"
            "42 28 0:52 / /mnt/pool rw,relatime - btrfs /dev/sdc1 rw\n"
        )

        monkeypatch.setattr(disks, "_SYS", sys_folder)
        monkeypatch.setattr(disks, "_MOUNTS", mounts)

    @pytest.mark.usefixtures("_system")
    @pytest.mark.parametrize(
        ("one", "other", "different"),
        [
            ("8:1", "8:16", True),
            ("8:1", "8:2", False),  # Two partitions of one disk.
            ("253:0", "8:1", False),
            ("253:0", "8:16", True),
            ("253:1", "8:1", False),
            ("253:1", "8:16", False),
            ("253:1", "8:33", True),
            ("253:2", "8:33", False),  # Partly unknown.
            ("7:0", "8:16", False),
            ("0:50", "8:1", True),
            ("0:50", "0:51", False),  # Two shares, maybe of one server.
            ("0:52", "8:1", False),  # Btrfs has no device number of its own.
            ("0:52", "0:50", False),
            ("8:99", "8:1", False),
        ],
    )
    def test_linux_names_the_disks_below_a_volume(
        monkeypatch: pytest.MonkeyPatch, one: str, other: str, different: bool
    ) -> None:
        # Only for the two files, named after their devices: finding these follows real links.
        found = {
            name: SimpleNamespace(st_dev=os.makedev(*map(int, name.split(":"))))
            for name in (one, other)
        }
        real = Path.stat

        def stat(path: Path, *, follow_symlinks: bool = True) -> object:
            return found.get(str(path)) or real(path, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", stat)
        assert on_different_disks(Path(one), Path(other)) is different
        assert on_different_disks(Path(other), Path(one)) is different
