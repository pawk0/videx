import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from keyring.backends.fail import Keyring
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from videx_collector.cache import CachedFile, HashCache
from videx_collector.client import ApiError
from videx_collector.comparing import CompareSettings, compare_argv, launch
from videx_collector.credentials import KeyStore
from videx_collector.hashing import LocalSnapshot
from videx_collector.links import compare_link, is_link, parse_compare_link
from videx_collector.locating import Candidate, Located, Target, best, locate, search
from videx_collector.ui.dialogs import SettingsDialog
from videx_collector.ui.instance import LinkServer, forward
from videx_collector.ui.main_window import MainWindow
from videx_contracts.api.resources import File
from videx_contracts.common import UNKNOWN_TECHNICAL, Fingerprint

HASH = "3fa9c1d2" + "ab" * 28
OTHER_HASH = "3fa9c1d2" + "cd" * 28


def record(file_id: int, size: int | None, filenames: list[str], full_hash: str = HASH) -> File:
    return File.model_validate(
        {
            "id": file_id,
            "revision": 1,
            "video_id": 42,
            "fingerprint": {"hash_algorithm": "blake3", "full_hash": full_hash, "byte_size": size},
            "is_provisional": size is None,
            "assessment": "unreviewed",
            "derivation_type": None,
            "technical": UNKNOWN_TECHNICAL.model_dump(),
            "flaws": None,
            "notes": None,
            "parent_file_ids": [],
            "filenames": filenames,
            "origins": [],
        }
    )


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def wait_until(condition: object, seconds: float = 5) -> None:
    qt = QApplication.instance() or QApplication([])
    deadline = time.monotonic() + seconds
    while not (callable(condition) and condition()) and time.monotonic() < deadline:
        qt.processEvents()
        time.sleep(0.01)


# ------------------------------------------------------------ command line


def test_compare_command_replaces_both_placeholders() -> None:
    left, right = Path("/v/a b.mkv"), Path("/v/c.mkv")
    assert compare_argv("", "", left, right) == ["video-compare", str(left), str(right)]
    assert compare_argv(" /opt/vc ", '-m hstack -t 0.08 "{right}" {left}', left, right) == [
        "/opt/vc",
        "-m",
        "hstack",
        "-t",
        "0.08",
        str(right),
        str(left),
    ]
    assert compare_argv("vc", "--left={left} --right={right}", left, right)[1:] == [
        f"--left={left}",
        f"--right={right}",
    ]


def test_compare_command_substitutes_paths_only_once() -> None:
    tricky = Path("/v/{right}.mkv")
    assert compare_argv("vc", "{left} {right}", tricky, Path("/v/b.mkv"))[1:] == [
        str(tricky),
        str(Path("/v/b.mkv")),
    ]


@pytest.mark.parametrize(
    "arguments", ["{left}", "-x {right}", "{left} {middle}", '"{left} {right}']
)
def test_unusable_compare_arguments_are_rejected(arguments: str) -> None:
    with pytest.raises(ValueError, match="compare arguments"):
        _ = compare_argv("vc", arguments, Path("a"), Path("b"))


def test_a_viewer_that_fails_reports_its_output() -> None:
    script = "import sys; print('cannot open', sys.argv[1]); sys.exit(3)"
    viewer = launch([sys.executable, "-c", script, "left.mkv"])
    wait_until(viewer.finished)
    failure = viewer.failure()
    assert failure is not None
    assert "code 3" in failure and "cannot open left.mkv" in failure
    viewer.close()

    fine = launch([sys.executable, "-c", "pass"])
    wait_until(fine.finished)
    assert fine.failure() is None
    fine.close()


def test_a_missing_viewer_raises_os_error(tmp_path: Path) -> None:
    with pytest.raises(OSError):  # noqa: PT011 — the platform decides which OSError
        _ = launch([str(tmp_path / "no-such-viewer")])


# ------------------------------------------------------------ links


def test_compare_links_carry_two_file_numbers_only() -> None:
    assert parse_compare_link(compare_link(12, 34)) == (12, 34)
    assert parse_compare_link("VIDEX-COLLECTOR://Compare/?left=1&right=2") == (1, 2)
    assert is_link("videx-collector://anything")
    assert not is_link("https://example.com")


@pytest.mark.parametrize(
    "link",
    [
        "videx-collector://compare?left=12&right=12",
        "videx-collector://compare?left=0&right=3",
        "videx-collector://compare?left=-1&right=3",
        "videx-collector://compare?left=1&right=2&program=calc",
        "videx-collector://compare?left=1&left=2&right=3",
        "videx-collector://compare?left=1",
        "videx-collector://compare?left=%C2%B2&right=3",  # A superscript digit.
        "videx-collector://compare?left=1&right=99999999999999999999",
        "videx-collector://compare/C:/Windows?left=1&right=2",
        "videx-collector://compare?left=1&right=2#x",
        "videx-collector://rename?left=1&right=2",
        "videx-collector://compare?left=1&right=2" + "&" * 300,
        "https://compare?left=1&right=2",
    ],
)
def test_anything_else_in_a_link_is_refused(link: str) -> None:
    assert parse_compare_link(link) is None


def in_another_collector(code: str, name: str) -> subprocess.Popen[bytes]:
    """Run ``code`` in a separate process, as a second collector would; ``name`` is the
    socket name. It exits with 0 when ``result`` ends up true."""
    script = (
        "import sys\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "from videx_collector.ui.instance import LinkServer, forward\n"
        "app = QCoreApplication([])\n"
        "name = sys.argv[1]\n"
        f"{code}\n"
        "sys.exit(0 if result else 1)\n"
    )
    return subprocess.Popen([sys.executable, "-c", script, name])


def finish(process: subprocess.Popen[bytes]) -> int:
    """Wait for ``process`` while this process keeps answering on its socket."""
    wait_until(lambda: process.poll() is not None, seconds=20)
    return process.wait(timeout=5)


def test_a_link_reaches_the_running_collector() -> None:
    _ = QApplication.instance() or QApplication([])
    received: list[str] = []
    name = f"videx-collector-test-{os.getpid()}"
    server = LinkServer(received.append, name=name)
    assert server.listen()
    link = compare_link(5, 6)
    assert finish(in_another_collector(f"result = forward({link!r}, name)", name)) == 0
    wait_until(lambda: received)
    assert received == [link]
    # A second collector finds the first one answering and leaves the name to it.
    second = "result = not LinkServer(print, name=name).listen()"
    assert finish(in_another_collector(second, name)) == 0
    server.server.close()
    assert not forward(link, name)


# ------------------------------------------------------------ finding local copies


def test_folders_are_searched_by_identity_tag_and_known_filename(tmp_path: Path) -> None:
    library, downloads = tmp_path / "library", tmp_path / "downloads"
    tagged = write(library / "deep" / "Show [1080p][vx-v7-3fa9c1d2].mkv", 10)
    named = write(downloads / "RELEASE.MKV", 10)
    _ = write(library / "Show [vx-v42-ffffffff].mkv", 10)  # Another file's tag.
    _ = write(library / "wrong size [vx-v42-3fa9c1d2].mkv", 11)
    _ = write(library / "release.mkv.part", 10)  # Not a video file.
    target = Target.of(record(1, 10, ["release.mkv"]))
    found = search([target], [library, downloads, library / "deep"], None)
    assert sorted(found.found[1], key=lambda c: c.path) == [
        Candidate(named, "filename", False),
        Candidate(tagged, "tag", False),  # Listed once, though two folders contain it.
    ]
    assert best(found.found[1]) == [Candidate(tagged, "tag", False)]
    assert found.problems == []


def test_hash_cache_confirms_or_excludes_candidates(tmp_path: Path) -> None:
    cache = HashCache(tmp_path / "cache.sqlite3")
    same = write(tmp_path / "lib" / "a [vx-v1-3fa9c1d2].mkv", 10)
    different = write(tmp_path / "lib" / "b [vx-v1-3fa9c1d2].mkv", 10)
    unknown = write(tmp_path / "lib" / "c [vx-v1-3fa9c1d2].mkv", 10)
    for path, full_hash in ((same, HASH), (different, OTHER_HASH)):
        snapshot = LocalSnapshot.of(path)
        cache.store(
            path,
            CachedFile(
                Fingerprint(hash_algorithm="blake3", full_hash=full_hash, byte_size=10),
                snapshot,
                snapshot.mtime_ns + 10_000_000_000,
            ),
        )
    found = search([Target.of(record(1, 10, []))], [tmp_path / "lib"], cache).found[1]
    assert sorted(found, key=lambda c: c.path) == [
        Candidate(same, "tag", True),
        Candidate(unknown, "tag", False),
    ]
    assert best(found) == [Candidate(same, "tag", True)]


def test_best_keeps_equally_good_unconfirmed_candidates_but_one_confirmed() -> None:
    a, b = Candidate(Path("a"), "tag", False), Candidate(Path("b"), "tag", False)
    assert best([Candidate(Path("c"), "filename", False), a, b]) == [a, b]
    confirmed = [Candidate(Path("d"), "filename", True), Candidate(Path("e"), "filename", True)]
    assert best([a, *confirmed]) == confirmed[:1]
    assert best([]) == []


def test_records_without_size_and_missing_folders(tmp_path: Path) -> None:
    _ = write(tmp_path / "x.mkv", 10)
    found = search([Target.of(record(1, None, ["x.mkv"]))], [tmp_path], None)
    assert found.found == {1: []}
    missing = search([Target.of(record(1, 10, ["x.mkv"]))], [tmp_path / "gone"], None)
    assert missing.found == {1: []}
    assert missing.problems == [f"{tmp_path / 'gone'}: not a folder"]


class FakeSource:
    def __init__(self, records: dict[int, File]) -> None:
        self.records = records
        self.asked: list[int] = []

    def file(self, file_id: int) -> File:
        self.asked.append(file_id)
        if file_id not in self.records:
            raise ApiError(404, "not_found", "No such file.", {}, retryable=False)
        return self.records[file_id]


def test_locate_uses_the_list_first_and_reads_records_for_the_rest(tmp_path: Path) -> None:
    listed = write(tmp_path / "listed.mkv", 3)
    other = write(tmp_path / "lib" / "other.mkv", 4)
    source = FakeSource({2: record(2, 4, ["other.mkv"])})
    results, problems = locate(source, [1, 2, 3], {1: listed}, [tmp_path / "lib"])
    assert source.asked == [2, 3]
    assert problems == []
    assert results[0].candidates == [Candidate(listed, "listed", True)]
    assert results[1].record is not None
    assert results[1].candidates == [Candidate(other, "filename", False)]
    assert results[2].error is not None and results[2].error.startswith("#3: ")


# ------------------------------------------------------------ the collector window


def make_window(tmp_path: Path) -> MainWindow:
    _ = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    return MainWindow(KeyStore(backend=Keyring()), settings)


def recording_viewer(window: MainWindow, out: Path) -> None:
    """Configure a 'viewer' that writes the paths it was given to ``out``."""
    script = "import sys; open(sys.argv[1], 'w').write('\\n'.join(sys.argv[2:]))"
    window.save_compare_settings(
        CompareSettings(sys.executable, f'-c "{script}" "{out}" {{left}} {{right}}', [])
    )


def test_compare_settings_survive_a_restart(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    saved = CompareSettings("C:/Tools/video-compare.exe", "-m hstack {left} {right}", ["D:/V"])
    window.save_compare_settings(saved)
    window.settings.sync()
    assert make_window(tmp_path).compare_settings == saved
    dialog = SettingsDialog(None, "", "", KeyStore(backend=Keyring()), saved)
    assert dialog.compare_settings() == saved


def test_two_listed_files_open_in_the_viewer(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    out = tmp_path / "args.txt"
    recording_viewer(window, out)
    a, b = write(tmp_path / "a.mkv", 1), write(tmp_path / "b b.mkv", 1)
    window.add_paths([a, b])
    window.table.selectAll()
    window.compare_selected()
    wait_until(out.exists)
    assert out.read_text().splitlines() == [str(a), str(b)]
    assert "Comparing a.mkv (left) with b b.mkv (right)" in window.status.text()


def test_located_files_are_compared_with_a_note_when_unconfirmed(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    out = tmp_path / "args.txt"
    recording_viewer(window, out)
    a, b = write(tmp_path / "a.mkv", 1), write(tmp_path / "b.mkv", 1)
    window.compare_located(
        [
            Located(1, None, [Candidate(a, "listed", True)]),
            Located(2, record(2, 1, ["b.mkv"]), [Candidate(b, "tag", False)]),
        ],
        [],
        searched=True,
    )
    wait_until(out.exists)
    assert out.read_text().splitlines() == [str(a), str(b)]
    assert "#2 was matched by its identity tag and size, not by hash." in window.status.text()


def test_links_other_than_comparisons_are_ignored(tmp_path: Path) -> None:
    window = make_window(tmp_path)
    window.open_link("videx-collector://compare?left=1&right=2&program=calc")
    assert window.status.text() == "Ignored a link that is not a comparison request."
