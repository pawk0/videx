import pytest
from pydantic import ValidationError

from videx_contracts.api.commands import DetectionDismissal
from videx_contracts.api.previews import CollectionSave
from videx_contracts.detections import (
    CHECK_GROUPS,
    CODE_GROUPS,
    DETECTION_CODES,
    DETECTION_LABELS,
    ChecksRun,
    DetectionInput,
    DetectionSet,
    describe,
    display_order,
    format_bytes,
    format_seconds,
    replaces,
)
from videx_contracts.wire import canonical_value

OP = "80239d85-1254-43c1-9e95-200c743fa263"
HASH = "3fa9c1d2" * 8


RUN = {"version": 1, "complete": True}


def test_codes_have_labels() -> None:
    assert set(DETECTION_LABELS) == set(DETECTION_CODES)


def test_each_code_belongs_to_one_group() -> None:
    assert set(CODE_GROUPS) == set(DETECTION_CODES)
    assert set(CODE_GROUPS.values()) == set(CHECK_GROUPS)


def test_set_items_must_be_sorted_and_unique() -> None:
    a = {"code": "audio_missing"}
    z = {"code": "zero_filled_blocks", "details": {"blocks": 1, "first_offset": 0}}
    DetectionSet.model_validate({"probe": RUN, "read": RUN, "items": [a, z]})
    with pytest.raises(ValidationError):
        DetectionSet.model_validate({"probe": RUN, "read": RUN, "items": [z, a]})
    with pytest.raises(ValidationError):
        DetectionSet.model_validate({"probe": RUN, "read": RUN, "items": [a, a]})


def test_a_set_holds_only_codes_of_the_groups_that_ran() -> None:
    probed = DetectionSet.model_validate({"probe": RUN, "items": [{"code": "audio_missing"}]})
    assert (probed.run("probe"), probed.run("read")) == (ChecksRun(version=1, complete=True), None)
    DetectionSet.model_validate({"read": RUN, "items": [{"code": "timestamp_gaps"}]})
    with pytest.raises(ValidationError, match="needs the read checks"):
        DetectionSet.model_validate({"probe": RUN, "items": [{"code": "timestamp_gaps"}]})
    with pytest.raises(ValidationError, match="needs the probe checks"):
        DetectionSet.model_validate({"read": RUN, "items": [{"code": "truncated"}]})
    with pytest.raises(ValidationError, match="at least one group"):
        DetectionSet.model_validate({"items": []})


@pytest.mark.parametrize(
    "details",
    [
        {"Bad": 1},
        {"x": 1.5},
        {"x": None},
        {"x": [1]},
        {"x": "a" * 201},
        {f"k{i}": i for i in range(17)},
    ],
)
def test_details_are_small_flat_values(details: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DetectionInput.model_validate({"code": "truncated", "details": details})


def test_unknown_codes_and_versions_are_rejected() -> None:
    with pytest.raises(ValidationError):
        DetectionInput.model_validate({"code": "made_up"})
    with pytest.raises(ValidationError):
        DetectionSet.model_validate({"probe": {"version": 0, "complete": True}})
    # The single version of collectors up to 0.19.0 is no longer accepted.
    with pytest.raises(ValidationError):
        DetectionSet.model_validate({"detector_version": 7, "complete": True})


def test_details_keep_booleans_apart_from_integers() -> None:
    item = DetectionInput.model_validate({"code": "truncated", "details": {"a": True, "b": 1}})
    assert item.details["a"] is True
    assert item.details["b"] == 1 and item.details["b"] is not True


@pytest.mark.parametrize(
    ("incoming", "stored", "expected"),
    [
        ((1, False), None, True),
        ((1, True), (1, True), False),
        ((2, True), (1, True), True),
        ((2, False), (1, True), False),
        ((1, True), (2, True), False),
        ((1, True), (1, False), True),
        ((1, True), (2, False), True),
        ((2, False), (1, False), True),
        ((1, False), (1, False), False),
    ],
)
def test_replacement_rule(
    incoming: tuple[int, bool], stored: tuple[int, bool] | None, expected: bool
) -> None:
    def run(pair: tuple[int, bool]) -> ChecksRun:
        return ChecksRun(version=pair[0], complete=pair[1])

    assert replaces(run(incoming), None if stored is None else run(stored)) is expected


def test_collection_carries_detections_and_digests_them() -> None:
    body = {
        "operation_id": OP,
        "fingerprint": {"hash_algorithm": "blake3", "full_hash": HASH, "byte_size": 1},
        "filename": "a.mkv",
    }
    without = CollectionSave.model_validate(body)
    assert without.detections is None
    assert canonical_value(without.collection())["detections"] is None
    detections = {"probe": {"version": 1, "complete": False}, "items": [{"code": "audio_missing"}]}
    save = CollectionSave.model_validate({**body, "detections": detections})
    assert save.collection().detections == save.detections
    assert canonical_value(save.collection())["detections"] == {
        "probe": {"version": 1, "complete": False},
        "read": None,
        "items": [{"code": "audio_missing", "details": {}}],
    }


def test_dismissal_names_a_known_code() -> None:
    DetectionDismissal.model_validate(
        {"operation_id": OP, "expected_revision": 1, "code": "truncated", "dismissed": True}
    )
    with pytest.raises(ValidationError):
        DetectionDismissal.model_validate(
            {"operation_id": OP, "expected_revision": 1, "code": "nope", "dismissed": True}
        )


def test_display_order_follows_the_list_of_codes() -> None:
    found = [DetectionInput.model_validate({"code": c}) for c in sorted(DETECTION_CODES)]
    assert [d.code for d in display_order(found)] == list(DETECTION_CODES)
    # The set itself keeps code order.
    run = ChecksRun(version=1, complete=True)
    assert [d.code for d in DetectionSet(probe=run, read=run, items=found).items] == (
        sorted(DETECTION_CODES)
    )


def test_describe_uses_details() -> None:
    assert describe("zero_filled_blocks", {"blocks": 48, "first_offset": 700 * 1024**2}) == (
        "48 MiB of the file is zero bytes, starting at 700 MiB: probably an unfinished download."
    )
    assert describe("truncated", {"declared_us": 3_600_000_000, "ends_at_us": 3_000_000_000}) == (
        "The video ends at 50:00, 10:00 before the 1:00:00 the file declares: it may be cut off."
    )
    assert (
        describe(
            "audio_video_length_mismatch",
            {"video_ends_at_us": 60_000_000, "audio_ends_at_us": 55_500_000},
        )
        == "Audio ends 4.5 s early: audio ends at 0:56, video at 1:00."
    )
    assert describe("mixed_interlacing", {"interlaced_frames": 3, "sampled_frames": 30}) == (
        "Interlaced and progressive frames are mixed: 3 of 30 sampled frames are interlaced."
    )
    gap = {"gaps": 1, "first_at_us": 754_000_000, "longest_us": 2_000_000}
    assert describe("timestamp_gaps", {**gap, "in_all_streams": True, "backward_jumps": 0}) == (
        "The timestamps jump 2.0 s at 12:34: part of the download may be missing."
    )
    assert describe(
        "timestamp_gaps",
        {**gap, "gaps": 3, "longest_us": 6_000_000, "in_all_streams": False, "backward_jumps": 2},
    ) == (
        "The timestamps jump forward 3 times, first at 12:34, by up to 6.0 s: parts of the "
        "download may be missing. Not every track jumps, so it may be a dropout at the source. "
        "The timestamps also jump backwards, as at a spliced-in ad, so the jumps may be splices "
        "rather than lost segments."
    )
    holes: dict[str, bool | int | str] = {"missing": 1, "holes": 1, "first_offset": 12 * 1024**2}
    assert describe("missing_fragments", holes) == (
        "One fragment is missing from the numbering, 12 MiB into the file: part of the download "
        "may be missing."
    )
    assert describe("missing_fragments", {**holes, "missing": 5, "holes": 3}) == (
        "5 fragments are missing from the numbering in 3 places, the first 12 MiB into the file: "
        "parts of the download may be missing."
    )
    assert describe("continuity_breaks", {"breaks": 1, "first_at_us": 3_800_000}) == (
        "The MPEG-TS continuity counters break at 0:04: part of the download may be missing."
    )
    assert describe("continuity_breaks", {"breaks": 3}) == (
        "The MPEG-TS continuity counters break 3 times: parts of the download may be missing."
    )
    assert describe("unreadable", {}) == (
        "FFmpeg cannot read the file: it is damaged or not a video."
    )
    five_minutes = {"declared_us": 300_000_000}
    assert describe("truncated", {**five_minutes, "ends_before_us": 240_000_000}) == (
        "The video ends before 4:00, more than 1:00 before the 5:00 the file declares: it may be "
        "cut off."
    )
    assert describe("truncated", {**five_minutes, "ends_before_us": 0}) == (
        "Nothing of the 5:00 the file declares could be read: it may be cut off."
    )
    missing = {"missing_bytes": 28 * 1024**2}
    assert describe("truncated", {**missing}) == (
        "The file is cut off: the last 28 MiB it declares are missing."
    )
    assert describe("truncated", {**missing, **five_minutes, "ends_at_us": 150_000_000}) == (
        "The file is cut off: the last 28 MiB it declares are missing. The video ends at 2:30, "
        "2:30 before the 5:00 the file declares."
    )
    ended = {"video_ends_before_us": 240_000_000, "audio_ends_at_us": 300_000_000}
    assert describe("audio_video_length_mismatch", {**ended}) == (
        "Video ends before 4:00, more than 1:00 before the audio, which ends at 5:00."
    )
    # One of several audio tracks is named.
    second = {"audio_track": 2, "audio_tracks": 3, "tracks_apart": 1}
    video_end = {"video_ends_at_us": 120_000_000}
    mismatch = "audio_video_length_mismatch"
    assert describe(mismatch, {**video_end, "audio_ends_at_us": 70_000_000, **second}) == (
        "Audio track 2 of 3 ends 50.0 s early: audio ends at 1:10, video at 2:00."
    )
    assert describe(
        mismatch, {**video_end, "audio_ends_at_us": 124_000_000, **second, "tracks_apart": 2}
    ) == (
        "Video ends 4.0 s early: audio track 2 of 3 ends at 2:04, video at 2:00. 2 of the 3 audio "
        "tracks do not end with the video."
    )
    assert describe(mismatch, {**video_end, "audio_ends_before_us": 60_000_000, **second}) == (
        "Audio track 2 of 3 ends before 1:00, more than 1:00 before the video, which ends at 2:00."
    )
    assert describe(mismatch, {**ended, **second}) == (
        "Video ends before 4:00, more than 1:00 before audio track 2 of 3, which ends at 5:00."
    )
    # A track without a single packet in a file short enough to be read whole.
    assert describe(mismatch, {**video_end, "audio_ends_before_us": 0, **second}) == (
        "Nothing of audio track 2 of 3 could be read; the video ends at 2:00."
    )
    assert describe(mismatch, {**video_end, "audio_ends_before_us": 0}) == (
        "Nothing of the audio could be read; the video ends at 2:00."
    )
    assert describe(
        "repeated_video", {"repeats": 1, "first_at_us": 24_000_000, "longest_us": 4_000_000}
    ) == (
        "4.0 s of video at 0:24 is in the file twice in a row: part of the download may have been "
        "written twice."
    )
    assert describe(
        "repeated_video", {"repeats": 2, "first_at_us": 24_000_000, "longest_us": 4_000_000}
    ) == (
        "2 pieces of video are in the file twice in a row, the first at 0:24, up to 4.0 s long: "
        "parts of the download may have been written twice."
    )
    # Missing details still give a sentence.
    for code in DETECTION_CODES:
        assert describe(code, {}).endswith(".")


def test_formatting_helpers() -> None:
    assert format_bytes(512) == "512 bytes"
    assert format_bytes(1536) == "1.5 KiB"
    assert format_bytes(3 * 1024**3) == "3 GiB"
    assert format_seconds(59_600_000) == "1:00"
    assert format_seconds(3_723_000_000) == "1:02:03"
