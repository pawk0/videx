"""Detected issues in the browser catalog (docs/DESIGN.md "Detected issues")."""

import html
import re
import uuid
from typing import Any

from fastapi.testclient import TestClient

from server_helpers import HASH_A, HASH_B, Api, fingerprint, start_queue
from test_web import overview_tile, sign_in
from videx_contracts.detections import PROBE_CHECKS_VERSION, READ_CHECKS_VERSION

SILENT = {"code": "audio_missing"}
CUT = {"code": "truncated", "details": {"declared_us": 120_000_000, "ends_at_us": 90_000_000}}
CUT_SENTENCE = (
    "The video ends at 1:30, 30.0 s before the 2:00 the file declares: it may be cut off."
)
OLDER_NOTE = "Checked by an older collector; collect the file again to run the current checks."


def run(version: int = 1, complete: bool = True) -> dict[str, Any]:
    return {"version": version, "complete": complete}


def collect(
    api: Api,
    full_hash: str,
    *items: dict[str, Any],
    complete: bool = True,
    runs: dict[str, Any] | None = None,
) -> int:
    """Collect a file with a set of ``items``; ``runs`` are the groups of checks that ran, by
    default both, of version 1 and ``complete``."""
    if runs is None:
        runs = {"probe": run(1, complete), "read": run(1, complete)}
    file_id: int = api.mutate(
        "POST",
        "/collections",
        fingerprint=fingerprint(full_hash),
        filename=f"{full_hash[:4]}.mkv",
        detections={**runs, "items": list(items)},
    )["file_id"]
    return file_id


def assess(api: Api, file_id: int, assessment: str) -> None:
    revision = api.file(file_id)["revision"]
    api.mutate(
        "POST",
        f"/files/{file_id}/assessment",
        expected_revision=revision,
        assessment=assessment,
    )


def listed_files(client: TestClient, url: str) -> set[int]:
    """The files the file list at ``url`` shows."""
    body = client.get(url).text.split("<tbody>", 1)[1]
    return {int(m) for m in re.findall(r'<td><a href="/files/(\d+)"[^>]*>#', body)}


def form(page: str, action: str, code: str) -> dict[str, str]:
    """The fields of the form posting to ``action`` for ``code`` on ``page``."""
    forms = re.finditer(r'<form method="post" action="([^"]+)"[^>]*>(.*?)</form>', page, re.DOTALL)
    for match in forms:
        if match.group(1) == action and f'name="code" value="{code}"' in match.group(2):
            fields = re.findall(
                r'<input type="hidden" name="([^"]+)" value="([^"]*)"', match.group(2)
            )
            return {k: html.unescape(v) for k, v in fields}
    raise AssertionError(f"no {action} form for {code}")


def test_file_page_lists_detected_issues(client: TestClient, api: Api) -> None:
    file_id = collect(api, HASH_A, SILENT, CUT, complete=False)
    unchecked = api.mutate("POST", "/files", filenames=["Manual.mkv"])["file_id"]
    sign_in(client)
    page = html.unescape(client.get(f"/files/{file_id}").text)
    assert "⚠ The file has no audio track." in page
    assert f"⚠ {CUT_SENTENCE}" in page
    # In display order, not code order: a cut-off file before a silent one.
    assert page.index(CUT_SENTENCE) < page.index("The file has no audio track.")
    assert "Some checks could not run" in page
    files = html.unescape(client.get("/files").text)
    assert files.index(CUT_SENTENCE) < files.index("The file has no audio track.")
    page = client.get(f"/files/{unchecked}").text
    assert "Not checked" in page


def test_dismiss_and_restore(client: TestClient, api: Api) -> None:
    file_id = collect(api, HASH_A, SILENT)
    sign_in(client)
    action = f"/files/{file_id}/detections"
    fields = form(client.get(f"/files/{file_id}").text, action, "audio_missing")
    assert fields["dismissed"] == "1"
    response = client.post(action, data=fields, follow_redirects=False)
    assert response.status_code == 303
    assert api.file(file_id)["detections"][0]["dismissed"] is True
    page = client.get(f"/files/{file_id}").text
    assert "dismissed</span>" in page
    fields = form(page, action, "audio_missing")
    assert fields["dismissed"] == "0"
    client.post(action, data=fields, follow_redirects=False)
    assert api.file(file_id)["detections"][0]["dismissed"] is False


def test_copy_to_flaws_appends_the_sentence(client: TestClient, api: Api) -> None:
    file_id = collect(api, HASH_A, CUT)
    revision = api.file(file_id)["revision"]
    api.mutate(
        "PATCH", f"/files/{file_id}", expected_revision=revision, flaws="Watermark top left."
    )
    sign_in(client)
    action = f"/files/{file_id}/detections/copy"
    fields = form(client.get(f"/files/{file_id}").text, action, "truncated")
    response = client.post(action, data=fields, follow_redirects=False)
    assert response.status_code == 303
    file = api.file(file_id)
    assert file["flaws"] == f"Watermark top left.\n{CUT_SENTENCE}"
    assert file["detections"][0]["dismissed"] is False  # The detected issue stays.
    # Once copied, the button is gone.
    assert f'action="{action}"' not in client.get(f"/files/{file_id}").text


def test_copy_to_flaws_refuses_a_stale_page(client: TestClient, api: Api) -> None:
    file_id = collect(api, HASH_A, CUT)
    sign_in(client)
    action = f"/files/{file_id}/detections/copy"
    fields = form(client.get(f"/files/{file_id}").text, action, "truncated")
    revision = api.file(file_id)["revision"]
    api.mutate("PATCH", f"/files/{file_id}", expected_revision=revision, notes="Changed.")
    response = client.post(action, data=fields, follow_redirects=False)
    assert response.status_code == 409
    assert api.file(file_id)["flaws"] is None


def test_file_list_shows_and_filters_by_issue(client: TestClient, api: Api) -> None:
    silent = collect(api, HASH_A, SILENT)
    cut = collect(api, HASH_B, CUT)
    sign_in(client)
    page = html.unescape(client.get("/files").text)
    assert "⚠ The file has no audio track." in page
    assert f"⚠ {CUT_SENTENCE}" in page
    page = client.get("/files", params={"issue": "truncated"}).text
    assert f'href="/files/{cut}"' in page
    assert f'href="/files/{silent}"' not in page
    # An unknown value is ignored rather than refused.
    page = client.get("/files", params={"issue": "made_up"}).text
    assert f'href="/files/{silent}"' in page


def test_file_list_filters_by_any_issue(client: TestClient, api: Api) -> None:
    silent = collect(api, HASH_A, SILENT)
    clean = collect(api, HASH_B)
    sign_in(client)
    page = client.get("/files", params={"issue": "any"}).text
    assert f'href="/files/{silent}"' in page
    assert f'href="/files/{clean}"' not in page
    assert '<option value="any" selected>' in page
    # A dismissed issue no longer counts.
    file = api.file(silent)
    api.mutate(
        "POST",
        f"/files/{silent}/detection-dismissals",
        expected_revision=file["revision"],
        code="audio_missing",
        dismissed=True,
    )
    page = client.get("/files", params={"issue": "any"}).text
    assert f'href="/files/{silent}"' not in page


def test_file_list_filters_by_no_issue(client: TestClient, api: Api) -> None:
    silent = collect(api, HASH_A, SILENT)
    clean = collect(api, HASH_B)
    sign_in(client)
    page = client.get("/files", params={"issue": "none"}).text
    assert f'href="/files/{clean}"' in page
    assert f'href="/files/{silent}"' not in page
    assert '<option value="none" selected>No detected issue</option>' in page
    assert 'Issue: <select name="issue">' in page
    # A dismissed issue no longer counts.
    api.mutate(
        "POST",
        f"/files/{silent}/detection-dismissals",
        expected_revision=api.file(silent)["revision"],
        code="audio_missing",
        dismissed=True,
    )
    page = client.get("/files", params={"issue": "none"}).text
    assert f'href="/files/{silent}"' in page


def test_unidentified_queue_keeps_the_issue_filter(client: TestClient, api: Api) -> None:
    first = collect(api, HASH_A, SILENT)
    clean = collect(api, HASH_B)  # Between the two, but left out by the filter.
    last = collect(api, "c" * 64, SILENT, CUT)
    csrf = sign_in(client)
    listing = client.get("/files?video=unidentified&issue=audio_missing").text
    assert f">#{first}</a>" in listing and f">#{clean}</a>" not in listing

    opened = start_queue(client, "/files?video=unidentified&issue=audio_missing")
    assert opened == f"/files/{first}?queue=1"
    page = client.get(opened).text
    assert "Unidentified · 1 of 2 · 2 left" in page
    assert f'href="/files/{last}?queue=1">Skip' in page
    assert 'href="/files?video=unidentified&amp;issue=audio_missing">Back to list' in page

    # Assigning moves on to the next file in the filtered list, skipping the clean one.
    video = api.mutate("POST", "/videos", name="Target")["video_id"]
    response = client.post(
        f"/files/{first}/assign",
        data={
            "csrf_token": csrf,
            "operation_id": str(uuid.uuid4()),
            "expected_revision": str(api.file(first)["revision"]),
            "video_id": str(video),
            "queue": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"/files/{last}?queue=1&done={first}"
    # "Any issue" is carried too, and an unknown value is dropped.
    page = client.get(start_queue(client, "/files?video=unidentified&issue=any")).text
    assert "Unidentified · 1 of 1 · 1 left" in page
    page = client.get(start_queue(client, "/files?video=unidentified&issue=made_up")).text
    assert "Unidentified · 1 of 2 · 2 left" in page  # The clean file and this one.


def compared_issues(client: TestClient, video: int) -> list[str]:
    """The "Detected issues" cells of a video's Compare panel."""
    panel = html.unescape(client.get(f"/videos/{video}").text.split('id="compare"', 1)[1])
    row = re.findall(r"<th>Detected issues</th>(.*?)</tr>", panel, re.DOTALL)[0]
    return re.findall(r'<td class="wrap">(.*?)</td>', row, re.DOTALL)


def test_compare_panel_shows_detected_issues(client: TestClient, api: Api) -> None:
    video = api.mutate("POST", "/videos", name="Issues")["video_id"]
    current = {"probe": run(PROBE_CHECKS_VERSION), "read": run(READ_CHECKS_VERSION)}
    kept = collect(api, HASH_A, runs=current)
    cut = collect(api, HASH_B, CUT, runs=current)
    for file_id, assessment in ((kept, "kept"), (cut, None)):
        revision = api.file(file_id)["revision"]
        api.mutate("PATCH", f"/files/{file_id}", expected_revision=revision, video_id=video)
        if assessment:
            api.mutate(
                "POST",
                f"/files/{file_id}/assessment",
                expected_revision=revision + 1,
                assessment=assessment,
            )
    sign_in(client)
    cells = compared_issues(client, video)
    assert cells[0] == "—"
    assert CUT_SENTENCE in cells[1]
    assert "muted" not in cells[1]  # Every current check ran: nothing to note.


def test_compare_panel_notes_missing_and_older_checks(client: TestClient, api: Api) -> None:
    probe, read = PROBE_CHECKS_VERSION, READ_CHECKS_VERSION
    not_checked, not_run = "Not checked", "Some checks didn't run"
    older = "Checked by an older collector"
    cases: list[tuple[dict[str, Any], list[dict[str, Any]], set[str]]] = [
        ({"probe": run(probe), "read": run(read)}, [], set()),
        ({"probe": run(probe), "read": run(read - 1)}, [], {older}),
        ({"probe": run(probe - 1), "read": run(read)}, [CUT], {older}),
        ({"probe": run(probe)}, [], {not_run}),
        ({"probe": run(probe), "read": run(read - 1, False)}, [], {not_run, older}),
    ]
    video = api.mutate("POST", "/videos", name="Checks")["video_id"]
    ids = [
        collect(api, f"{n:064x}", *items, runs=runs)
        for n, (runs, items, _) in enumerate(cases, start=1)
    ]
    ids.append(api.mutate("POST", "/files", filenames=["Manual.mkv"])["file_id"])
    for file_id in ids:
        revision = api.file(file_id)["revision"]
        api.mutate("PATCH", f"/files/{file_id}", expected_revision=revision, video_id=video)
    sign_in(client)
    # Equally good files are listed by number, so in the order they were made.
    cells = compared_issues(client, video)
    expected = [(bool(items), notes) for _, items, notes in cases] + [(False, {not_checked})]
    assert len(cells) == len(expected)
    for cell, (has_issue, notes) in zip(cells, expected, strict=True):
        assert {n for n in (not_checked, not_run, older) if f">{n}</div>" in cell} == notes
        assert (CUT_SENTENCE in cell) == has_issue
        assert ("—" in cell) == (not has_issue and not notes)


def test_file_list_filters_by_checks(client: TestClient, api: Api) -> None:
    clean = collect(api, HASH_A)
    partial = collect(api, HASH_B, complete=False)
    flagged = collect(api, "c" * 64, SILENT)
    unread = collect(api, "d" * 64, SILENT, runs={"probe": run()})
    half_read = collect(api, "e" * 64, runs={"probe": run(), "read": run(1, False)})
    manual = api.mutate("POST", "/files", filenames=["Manual.mkv"])["file_id"]
    sign_in(client)

    def listed(query: str) -> set[int]:
        body = client.get(f"/files?{query}").text.split("<tbody>", 1)[1]
        return {int(m) for m in re.findall(r'<td><a href="/files/(\d+)">#', body)}

    assert listed("checks=not_checked") == {manual}
    # A group that never ran, or did not run every check, leaves the file incomplete.
    assert listed("checks=incomplete") == {partial, unread, half_read}
    assert listed("checks=complete") == {clean, flagged}
    # Fully checked and nothing found, apart from files never checked.
    assert listed("checks=complete&issue=none") == {clean}
    assert listed("checks=bogus") == {clean, partial, flagged, unread, half_read, manual}

    page = client.get("/files?video=unidentified&checks=incomplete").text
    assert '<option value="incomplete" selected>Some checks didn&#39;t run</option>' in page
    assert f">#{partial}</a>" in page
    assert '<a href="/files">Clear filters</a>' in page


def test_file_list_finds_files_checked_by_an_older_collector(client: TestClient, api: Api) -> None:
    probe, read = PROBE_CHECKS_VERSION, READ_CHECKS_VERSION
    listed_files = {
        # Either group run by an older collector.
        "older probe": {"probe": run(probe - 1), "read": run(read)},
        "older read": {"probe": run(probe), "read": run(read - 1, False)},
        "older read only": {"read": run(read - 1)},
    }
    unlisted_files = {
        "current": {"probe": run(probe), "read": run(read)},
        "current partial": {"probe": run(probe), "read": run(read, False)},
        # Never read: incomplete, not older.
        "current probe only": {"probe": run(probe)},
    }
    ids = {
        name: collect(api, f"{n:064x}", runs=runs)
        for n, (name, runs) in enumerate({**listed_files, **unlisted_files}.items(), start=1)
    }
    # Not checked at all.
    manual = api.mutate("POST", "/files", filenames=["Manual.mkv"])["file_id"]
    sign_in(client)
    page = client.get("/files?checks=older").text
    for name in listed_files:
        assert f'href="/files/{ids[name]}"' in page, name
        assert OLDER_NOTE in client.get(f"/files/{ids[name]}").text, name
    for name in unlisted_files:
        assert f'href="/files/{ids[name]}"' not in page, name
        assert OLDER_NOTE not in client.get(f"/files/{ids[name]}").text, name
    assert "Manual.mkv" not in page
    assert OLDER_NOTE not in client.get(f"/files/{manual}").text
    assert '<option value="older" selected>Checked by an older collector</option>' in page


def test_overview_counts_files_with_issues(client: TestClient, api: Api) -> None:
    collect(api, HASH_A)
    silent = collect(api, HASH_B, SILENT)
    kept, upgrade, superseded, rejected = (
        collect(api, digit * 64, SILENT, CUT) for digit in "cdef"
    )
    assess(api, kept, "kept")
    assess(api, upgrade, "needs_upgrade")
    assess(api, superseded, "superseded")
    assess(api, rejected, "rejected")
    sign_in(client)

    href, count = overview_tile(client.get("/").text, "Files with detected issues")
    assert count == 3
    assert listed_files(client, href) == {silent, kept, upgrade}
    page = client.get(href).text
    assert '<option value="in_use" selected>not superseded or rejected</option>' in page
    # It is a filter only, not an assessment to give a file.
    assert page.count('value="in_use"') == 1

    api.mutate(
        "POST",
        f"/files/{silent}/detection-dismissals",
        expected_revision=api.file(silent)["revision"],
        code="audio_missing",
        dismissed=True,
    )
    assert overview_tile(client.get("/").text, "Files with detected issues") == (href, 2)
    assert listed_files(client, href) == {kept, upgrade}


def test_overview_counts_files_with_missing_or_outdated_checks(
    client: TestClient, api: Api
) -> None:
    probe, read = PROBE_CHECKS_VERSION, READ_CHECKS_VERSION
    current = {"probe": run(probe), "read": run(read)}
    outdated = {
        collect(api, f"{n:064x}", runs=runs)
        for n, runs in enumerate(
            (
                {"probe": run(probe - 1), "read": run(read)},
                {"probe": run(probe), "read": run(read - 1)},
                # A group that never ran.
                {"probe": run(probe)},
                {"read": run(read)},
            ),
            start=1,
        )
    }
    outdated.add(api.mutate("POST", "/files", filenames=["Manual.mkv"])["file_id"])
    collect(api, HASH_A, runs=current)
    # Collecting an unreadable file again never completes its checks.
    collect(
        api,
        HASH_B,
        {"code": "unreadable"},
        runs={"probe": run(probe, False), "read": run(read, False)},
    )
    assess(api, collect(api, "c" * 64), "rejected")
    assess(api, collect(api, "d" * 64), "superseded")
    sign_in(client)

    href, count = overview_tile(client.get("/").text, "Missing or outdated checks")
    assert count == 5
    assert listed_files(client, href) == outdated

    # Collecting a file again with the current checks takes it off the list.
    again = collect(api, f"{1:064x}", runs=current)
    assert again in outdated
    assert overview_tile(client.get("/").text, "Missing or outdated checks") == (href, 4)
    assert listed_files(client, href) == outdated - {again}
