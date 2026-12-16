"""Detected issues: replacement on collection, dismissal, filtering, and deletion
(docs/DESIGN.md "Detected issues", docs/API.md sections 5 and 6)."""

import uuid
from typing import Any

from server_helpers import HASH_A, Api, error_code, fingerprint, technical

ZERO = {"code": "zero_filled_blocks", "details": {"blocks": 2, "first_offset": 1048576}}
SILENT = {"code": "audio_missing"}
CUT = {"code": "truncated", "details": {"declared_us": 120_000_000, "ends_at_us": 90_000_000}}


def run(version: int, complete: bool) -> dict[str, Any]:
    return {"version": version, "complete": complete}


def detections(version: int, complete: bool, *items: dict[str, Any]) -> dict[str, Any]:
    """A set from both groups of checks, of the same version and completeness."""
    both = run(version, complete)
    return {"probe": both, "read": both, "items": list(items)}


def runs(file: dict[str, Any]) -> tuple[Any, Any]:
    return file["probe_checks"], file["read_checks"]


def collect(api: Api, found: dict[str, Any] | None, **body: Any) -> dict[str, Any]:
    body.setdefault("fingerprint", fingerprint())
    body.setdefault("filename", "Example.mkv")
    if found is not None:
        body["detections"] = found
    return api.mutate("POST", "/collections", **body)


def codes(file: dict[str, Any]) -> list[tuple[str, bool]]:
    return [(d["code"], d["dismissed"]) for d in file["detections"]]


def dismiss(api: Api, file_id: int, code: str, dismissed: bool = True) -> Any:
    revision = api.file(file_id)["revision"]
    return api.send(
        "POST",
        f"/files/{file_id}/detection-dismissals",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": revision,
            "code": code,
            "dismissed": dismissed,
        },
    )


def test_a_new_file_stores_its_set(api: Api) -> None:
    saved = collect(api, detections(1, True, SILENT, ZERO))
    file = api.file(saved["file_id"])
    assert runs(file) == (run(1, True), run(1, True))
    assert file["detections_complete"] is True
    assert file["detections"] == [
        {"code": "audio_missing", "details": {}, "dismissed": False},
        {"code": "zero_filled_blocks", "details": ZERO["details"], "dismissed": False},
    ]


def test_a_file_without_a_set(api: Api) -> None:
    file = api.file(collect(api, None)["file_id"])
    assert (*runs(file), file["detections_complete"], file["detections"]) == (None, None, None, [])
    # An empty set is still a set: the checks ran and found nothing.
    collect(api, detections(1, True))
    file = api.file(file["id"])
    assert (*runs(file), file["detections_complete"], file["detections"]) == (
        run(1, True),
        run(1, True),
        True,
        [],
    )


def test_omitting_detections_keeps_the_stored_set(api: Api) -> None:
    first = collect(api, detections(1, True, SILENT))
    again = collect(api, None)
    assert again["revision"] == first["revision"]
    assert codes(api.file(first["file_id"])) == [("audio_missing", False)]


def test_a_complete_set_is_kept_against_partial_and_older_ones(api: Api) -> None:
    first = collect(api, detections(2, True, SILENT))
    for found in (detections(3, False, CUT), detections(2, True, CUT), detections(1, True, CUT)):
        result = collect(api, found)
        assert result["revision"] == first["revision"]
    file = api.file(first["file_id"])
    assert (runs(file), codes(file)) == ((run(2, True),) * 2, [("audio_missing", False)])


def test_newer_and_complete_sets_replace(api: Api) -> None:
    first = collect(api, detections(2, False, SILENT))
    # Incomplete: replaced by a complete set even from an older version.
    second = collect(api, detections(1, True, ZERO))
    assert second["revision"] == first["revision"] + 1
    file = api.file(first["file_id"])
    assert (runs(file), file["detections_complete"]) == ((run(1, True),) * 2, True)
    assert codes(file) == [("zero_filled_blocks", False)]
    third = collect(api, detections(2, True, CUT))
    assert third["revision"] == second["revision"] + 1
    assert codes(api.file(first["file_id"])) == [("truncated", False)]


def test_each_group_of_checks_is_replaced_on_its_own(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT, ZERO))["file_id"]
    # Newer probe checks, from a collection that did not read the file: the read checks'
    # codes stay.
    collect(api, {"probe": run(2, True), "items": [CUT]})
    file = api.file(file_id)
    assert runs(file) == (run(2, True), run(1, True))
    assert codes(file) == [("truncated", False), ("zero_filled_blocks", False)]
    # Older read checks are ignored, with their codes, while the newer probe checks replace.
    collect(api, {"probe": run(3, True), "read": run(1, False), "items": [SILENT]})
    file = api.file(file_id)
    assert runs(file) == (run(3, True), run(1, True))
    assert codes(file) == [("audio_missing", False), ("zero_filled_blocks", False)]
    # Newer read checks without probe checks (no ffprobe) replace only the read codes.
    collect(api, {"read": run(2, True), "items": []})
    file = api.file(file_id)
    assert runs(file) == (run(3, True), run(2, True))
    assert codes(file) == [("audio_missing", False)]


def test_a_group_that_never_ran_takes_any_run(api: Api) -> None:
    file_id = collect(api, {"probe": run(2, True), "items": [SILENT]})["file_id"]
    file = api.file(file_id)
    assert (runs(file), file["detections_complete"]) == ((run(2, True), None), False)
    collect(api, {"read": run(1, False), "items": [ZERO]})
    file = api.file(file_id)
    assert (runs(file), file["detections_complete"]) == ((run(2, True), run(1, False)), False)
    assert codes(file) == [("audio_missing", False), ("zero_filled_blocks", False)]
    collect(api, {"read": run(1, True), "items": []})
    file = api.file(file_id)
    assert (runs(file), file["detections_complete"]) == ((run(2, True), run(1, True)), True)
    assert codes(file) == [("audio_missing", False)]


def test_a_set_must_hold_only_codes_of_the_groups_that_ran(api: Api) -> None:
    nothing: list[dict[str, Any]] = []
    for found in (
        {"read": run(1, True), "items": [SILENT]},
        {"items": nothing},
        # The one version of collectors up to 0.19.0.
        {"detector_version": 7, "complete": True, "items": nothing},
    ):
        response = api.send(
            "POST",
            "/collections",
            {
                "operation_id": str(uuid.uuid4()),
                "fingerprint": fingerprint(),
                "filename": "Example.mkv",
                "detections": found,
            },
        )
        assert response.status_code == 422, found


def test_replacement_keeps_dismissals_of_codes_in_both_sets(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT, ZERO))["file_id"]
    assert dismiss(api, file_id, "audio_missing").status_code == 200
    assert dismiss(api, file_id, "zero_filled_blocks").status_code == 200
    collect(api, detections(2, True, SILENT, CUT))
    assert codes(api.file(file_id)) == [("audio_missing", True), ("truncated", False)]
    # A later set without the code drops it, dismissal included.
    collect(api, detections(3, True))
    collect(api, detections(4, True, ZERO))
    assert codes(api.file(file_id)) == [("zero_filled_blocks", False)]


def test_detections_never_need_review(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT), technical=technical())["file_id"]
    # A technical conflict refuses the save, and the detections with it.
    response = api.send(
        "POST",
        "/collections",
        {
            "operation_id": str(uuid.uuid4()),
            "fingerprint": fingerprint(),
            "filename": "Example.mkv",
            "technical": technical(codec="h264"),
            "detections": detections(2, True, CUT),
        },
    )
    assert error_code(response) == "collection_review_required"
    conflicts = response.json()["error"]["details"]["conflicts"]
    assert [c["key"] for c in conflicts] == ["/technical/primary_video"]
    assert codes(api.file(file_id)) == [("audio_missing", False)]


def test_collection_preview_shows_the_resulting_set(api: Api) -> None:
    collect(api, detections(1, True, SILENT))
    preview = api.ok(
        "POST",
        "/collection-previews",
        {
            "collection": {
                "fingerprint": fingerprint(),
                "filename": "Other.mkv",
                "detections": detections(2, True, CUT),
            }
        },
    )
    proposal = preview["proposal"]
    assert proposal["before"]["detections"]["items"][0]["code"] == "audio_missing"
    assert proposal["after"]["detections"] == detections(2, True, dict(CUT, dismissed=False))


def test_dismissal(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT))["file_id"]
    revision = api.file(file_id)["revision"]
    response = dismiss(api, file_id, "audio_missing")
    assert response.status_code == 200
    assert response.json()["operation_kind"] == "file.detection.dismiss.v1"
    assert response.json()["result"] == {"file_id": file_id, "revision": revision + 1}
    assert codes(api.file(file_id)) == [("audio_missing", True)]
    # The same value again changes nothing.
    response = dismiss(api, file_id, "audio_missing")
    assert response.json()["result"]["revision"] == revision + 1
    assert dismiss(api, file_id, "audio_missing", dismissed=False).status_code == 200
    assert codes(api.file(file_id)) == [("audio_missing", False)]


def test_dismissing_a_code_the_file_lacks(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT))["file_id"]
    response = dismiss(api, file_id, "truncated")
    assert response.status_code == 404
    assert response.json()["error"]["details"] == {"resource_kind": "detection", "id": "truncated"}
    assert dismiss(api, file_id, "made_up").status_code == 422


def test_dismissal_checks_the_revision(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT))["file_id"]
    response = api.send(
        "POST",
        f"/files/{file_id}/detection-dismissals",
        {
            "operation_id": str(uuid.uuid4()),
            "expected_revision": 99,
            "code": "audio_missing",
            "dismissed": True,
        },
    )
    assert error_code(response) == "revision_conflict"


def test_filter_files_by_detected_issue(api: Api) -> None:
    silent = collect(api, detections(1, True, SILENT))["file_id"]
    cut = collect(
        api, detections(1, True, SILENT, CUT), fingerprint=fingerprint("b" * 64), filename="B.mkv"
    )["file_id"]
    collect(api, None, fingerprint=fingerprint("c" * 64), filename="C.mkv")

    def listed(code: str) -> list[int]:
        response = api.get("/files", detection=code)
        assert response.status_code == 200, response.text
        return [f["id"] for f in response.json()["items"]]

    assert listed("audio_missing") == [silent, cut]
    assert listed("truncated") == [cut]
    dismiss(api, silent, "audio_missing")
    assert listed("audio_missing") == [cut]
    assert api.get("/files", detection="made_up").status_code == 422


def test_manual_files_take_no_detections(api: Api) -> None:
    response = api.send(
        "POST",
        "/files",
        {
            "operation_id": str(uuid.uuid4()),
            "filenames": ["Manual.mkv"],
            "detections": detections(1, True, SILENT),
        },
    )
    assert response.status_code == 422


def test_completing_a_provisional_record_records_the_set(api: Api) -> None:
    manual = api.mutate("POST", "/files", filenames=["Manual.mkv"])["file_id"]
    collection = {
        "fingerprint": fingerprint(HASH_A),
        "filename": "Manual.mkv",
        "detections": detections(1, False, SILENT),
    }
    preview = api.ok(
        "POST",
        "/collection-previews",
        {"collection": collection, "complete_file_id": manual},
    )
    assert preview["status"] == "ready"
    collect(api, None, **collection, preview_token=preview["preview_token"])
    file = api.file(manual)
    assert (file["detections_complete"], codes(file)) == (False, [("audio_missing", False)])


def test_deleting_a_file_removes_its_detections(api: Api) -> None:
    file_id = collect(api, detections(1, True, SILENT))["file_id"]
    revision = api.file(file_id)["revision"]
    api.mutate("DELETE", f"/files/{file_id}", expected_revision=revision)
    # Collected again, the same bytes start without a set.
    again = collect(api, None)
    assert api.file(again["file_id"])["detections"] == []
