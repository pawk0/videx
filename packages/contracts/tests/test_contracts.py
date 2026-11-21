import json

import pytest
from pydantic import ValidationError

from videx_contracts.api.commands import FileCreate, FileEdit, VideoEdit
from videx_contracts.api.previews import (
    CollectionSave,
    RenamePreviewRequest,
    RenameReport,
    Resolution,
)
from videx_contracts.common import Fingerprint, OriginInput, PartialFingerprint, PrimaryVideo
from videx_contracts.tags import parse_identity_tag
from videx_contracts.wire import canonical_value

OP = "80239d85-1254-43c1-9e95-200c743fa263"
HASH = "3fa9c1d2" * 8


def js(**fields: object) -> str:
    return json.dumps(fields)


def test_integers_are_strict() -> None:
    with pytest.raises(ValidationError):
        Fingerprint.model_validate_json(js(hash_algorithm="blake3", full_hash=HASH, byte_size=1.0))
    with pytest.raises(ValidationError):
        Fingerprint.model_validate_json(js(hash_algorithm="blake3", full_hash=HASH, byte_size="1"))
    with pytest.raises(ValidationError):
        Fingerprint.model_validate_json(js(hash_algorithm="blake3", full_hash=HASH, byte_size=True))


def test_uppercase_hash_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Fingerprint(hash_algorithm="blake3", full_hash=HASH.upper(), byte_size=1)


def test_partial_fingerprint_pairs_algorithm_and_hash() -> None:
    with pytest.raises(ValidationError):
        PartialFingerprint(hash_algorithm="blake3", full_hash=None, byte_size=None)
    partial = PartialFingerprint(hash_algorithm=None, full_hash=None, byte_size=5)
    assert partial.is_provisional


def test_dimensions_are_paired() -> None:
    with pytest.raises(ValidationError):
        PrimaryVideo(video_codec=None, width=1920, height=None, scan_type=None)


def test_unknown_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        FileEdit.model_validate_json(js(operation_id=OP, expected_revision=1, path="/x"))


def test_uuid_and_timestamp_normalization() -> None:
    report = RenameReport.model_validate_json(
        js(
            operation_id=OP.upper(),
            event_id=OP,
            execution_permit="p",
            completed_at="2026-11-14T13:04:02+01:00",
        )
    )
    assert report.operation_id == OP
    assert report.model_dump(mode="json")["completed_at"] == "2026-11-14T12:04:02.000000Z"
    with pytest.raises(ValidationError):
        RenameReport.model_validate_json(
            js(
                operation_id=OP,
                event_id=OP,
                execution_permit="p",
                completed_at="2026-11-14T13:04:02",
            )
        )


def test_basenames_reject_paths() -> None:
    for bad in ["", ".", "..", "a/b", "a\\b", "a\x00b"]:
        with pytest.raises(ValidationError):
            FileCreate(operation_id=OP, filenames=[bad])


def test_manual_file_needs_identity() -> None:
    with pytest.raises(ValidationError):
        FileCreate(operation_id=OP)


def test_origin_values_are_trimmed_and_validated() -> None:
    origin = OriginInput(kind="url", value="  https://Example.com/a?b=1&a=2/  ")
    assert origin.value == "https://Example.com/a?b=1&a=2/"
    with pytest.raises(ValidationError):
        OriginInput(kind="url", value="ftp://example.com")
    with pytest.raises(ValidationError):
        OriginInput(kind="magnet", value="magnet:")
    with pytest.raises(ValidationError):
        OriginInput(kind="website", value="   ")


def test_patch_forbids_null_for_required_fields() -> None:
    with pytest.raises(ValidationError):
        VideoEdit.model_validate_json(js(operation_id=OP, expected_revision=1, name=None))
    edit = VideoEdit.model_validate_json(js(operation_id=OP, expected_revision=1, notes=None))
    assert edit.model_fields_set == {"operation_id", "expected_revision", "notes"}


def test_resolution_value_presence() -> None:
    with pytest.raises(ValidationError):
        Resolution(key="/x", choice="value")
    assert Resolution(key="/x", choice="value", value=None).value is None
    with pytest.raises(ValidationError):
        Resolution(key="/x", choice="current", value=1)


def test_rename_preview_mode_requires_restore_name() -> None:
    fp = {"hash_algorithm": "blake3", "full_hash": HASH, "byte_size": 1}
    with pytest.raises(ValidationError):
        RenamePreviewRequest.model_validate(
            {"mode": "restore", "file_id": 1, "fingerprint": fp, "current_filename": "a.mkv"},
            strict=False,
        )


def test_canonical_value_materializes_defaults_but_keeps_presence() -> None:
    save = CollectionSave.model_validate_json(
        js(
            operation_id=OP,
            fingerprint={"hash_algorithm": "blake3", "full_hash": HASH, "byte_size": 1},
            filename="a.mkv",
            origins=[
                {"origin": {"kind": "website", "value": " Site "}, "associate_filename": True}
            ],
        )
    )
    value = canonical_value(save)
    assert value["preview_token"] is None
    assert value["technical"] is not None
    origins = value["origins"]
    assert isinstance(origins, list)
    assert origins[0] == {
        "origin": {"kind": "website", "value": "Site"},
        "associate_filename": True,
    }
    edit = VideoEdit.model_validate_json(js(operation_id=OP, expected_revision=2))
    assert canonical_value(edit) == {"operation_id": OP, "expected_revision": 2}


@pytest.mark.parametrize(
    ("name", "status", "video_id", "prefix"),
    [
        ("plain.mkv", "absent", None, None),
        ("a [1080p][vx-v42-3fa9c1d2].mkv", "valid", 42, "3fa9c1d2"),
        ("a [vx-v42-3fa9c1d2aa].mkv", "valid", 42, "3fa9c1d2aa"),
        ("a [vx-v42-3fa9].mkv", "malformed", None, None),
        ("a [VX-v42-3fa9c1d2].mkv", "malformed", None, None),
        ("a [vx-v042-3fa9c1d2].mkv", "malformed", None, None),
        ("a [vx-v42-3FA9C1D2].mkv", "malformed", None, None),
        ("a [vx-v1-3fa9c1d2][vx-v2-3fa9c1d2].mkv", "multiple", None, None),
        ("a [vxyz].mkv", "absent", None, None),
    ],
)
def test_identity_tag_parsing(
    name: str, status: str, video_id: int | None, prefix: str | None
) -> None:
    parsed = parse_identity_tag(name)
    assert parsed.status == status
    if video_id is None:
        assert parsed.tag is None
    else:
        assert parsed.tag is not None
        assert (parsed.tag.video_id, parsed.tag.hash_prefix) == (video_id, prefix)
