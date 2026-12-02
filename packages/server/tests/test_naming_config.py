"""Loading the operator's naming file (VIDEX_NAMING_CONFIG): what it accepts and rejects."""

import json
from pathlib import Path
from typing import Any

import pytest

from server_helpers import env
from videx_server.config import ConfigError, Settings
from videx_server.naming.config import DEFAULT_NAMING, ResolutionBucket, load_naming_config


def default_as_json() -> dict[str, Any]:
    """The file an operator would write to reproduce ``DEFAULT_NAMING``."""
    return {
        "version": DEFAULT_NAMING.version,
        "tolerance": DEFAULT_NAMING.tolerance,
        "resolutions": [
            {
                "tag": bucket.tag,
                "sizes": [list(size) for size in bucket.sizes],
                "widescreen": list(bucket.widescreen) if bucket.widescreen else None,
                "interlaced_tag": bucket.interlaced_tag,
            }
            for bucket in DEFAULT_NAMING.resolutions
        ],
    }


def write(tmp_path: Path, config: object) -> Path:
    path = tmp_path / "naming.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def minimal(**changes: object) -> dict[str, object]:
    return {"version": 2, "resolutions": [{"tag": "1080p", "sizes": [[1920, 1080]]}], **changes}


def test_the_default_table_round_trips_with_the_same_digest(tmp_path: Path) -> None:
    loaded = load_naming_config(write(tmp_path, default_as_json()))
    assert loaded == DEFAULT_NAMING
    assert loaded.digest == DEFAULT_NAMING.digest


def test_optional_fields_take_their_defaults(tmp_path: Path) -> None:
    loaded = load_naming_config(write(tmp_path, minimal()))
    assert loaded.version == 2
    assert loaded.tolerance == 0.02
    assert loaded.resolutions == (ResolutionBucket("1080p", ((1920, 1080),), None, "1080i"),)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"tag": "1080P"}, "1080I"),
        ({"tag": "FHD"}, None),
        ({"interlaced_tag": None}, None),
        ({"interlaced_tag": "1080 interlaced"}, "1080 interlaced"),
    ],
)
def test_interlaced_tag_default_and_override(
    tmp_path: Path, fields: dict[str, object], expected: str | None
) -> None:
    entry = {"tag": "1080p", "sizes": [[1920, 1080]], **fields}
    loaded = load_naming_config(write(tmp_path, minimal(resolutions=[entry])))
    assert loaded.resolutions[0].interlaced_tag == expected


def test_the_digest_covers_interlaced_tags(tmp_path: Path) -> None:
    base = load_naming_config(write(tmp_path, minimal()))
    other = load_naming_config(write(tmp_path, bucket(interlaced_tag="1080x")))
    assert base.digest != other.digest


def test_an_integer_tolerance_is_accepted_as_a_number(tmp_path: Path) -> None:
    loaded = load_naming_config(write(tmp_path, minimal(tolerance=0)))
    assert loaded.tolerance == 0.0 and isinstance(loaded.tolerance, float)


def test_the_digest_changes_with_the_table(tmp_path: Path) -> None:
    base = load_naming_config(write(tmp_path, minimal()))
    tolerant = load_naming_config(write(tmp_path, minimal(tolerance=0.03)))
    assert base.digest != tolerant.digest != DEFAULT_NAMING.digest


def bucket(**fields: object) -> dict[str, object]:
    return minimal(resolutions=[{"tag": "1080p", "sizes": [[1920, 1080]], **fields}])


@pytest.mark.parametrize(
    ("config", "message"),
    [
        pytest.param([], "must be a JSON object", id="not-an-object"),
        pytest.param({"resolutions": []}, "positive integer version", id="no-version"),
        pytest.param(minimal(version=0), "positive integer version", id="version-zero"),
        pytest.param(minimal(version="1"), "positive integer version", id="version-string"),
        pytest.param(minimal(version=True), "positive integer version", id="version-bool"),
        pytest.param(minimal(version=1.0), "positive integer version", id="version-float"),
        pytest.param(minimal(tolerance="0.02"), "tolerance", id="tolerance-string"),
        pytest.param(minimal(tolerance=-0.01), "tolerance", id="tolerance-negative"),
        pytest.param(minimal(tolerance=0.5), "tolerance", id="tolerance-too-large"),
        pytest.param(minimal(tolerance=None), "tolerance", id="tolerance-null"),
        pytest.param({"version": 1}, "resolutions must be", id="no-resolutions"),
        pytest.param(minimal(resolutions=[]), "resolutions must be", id="resolutions-empty"),
        pytest.param(minimal(resolutions={}), "resolutions must be", id="resolutions-object"),
        pytest.param(minimal(resolutions=["1080p"]), r"resolutions\[0\] must be", id="entry"),
        pytest.param(bucket(tag=None), r"resolutions\[0\]\.tag", id="tag-missing"),
        pytest.param(bucket(tag=""), r"resolutions\[0\]\.tag", id="tag-empty"),
        pytest.param(bucket(tag="[4k]"), r"resolutions\[0\]\.tag", id="tag-brackets"),
        pytest.param(bucket(tag=1080), r"resolutions\[0\]\.tag", id="tag-number"),
        pytest.param(bucket(sizes=[]), r"resolutions\[0\]\.sizes", id="sizes-empty"),
        pytest.param(bucket(sizes=[1920, 1080]), r"resolutions\[0\]\.sizes", id="sizes-flat"),
        pytest.param(bucket(sizes=[[1920]]), r"resolutions\[0\]\.sizes", id="size-short"),
        pytest.param(bucket(sizes=[[1, 2, 3]]), r"resolutions\[0\]\.sizes", id="size-long"),
        pytest.param(bucket(sizes=[[0, 1080]]), r"resolutions\[0\]\.sizes", id="size-zero"),
        pytest.param(bucket(sizes=[[1920, -1]]), r"resolutions\[0\]\.sizes", id="size-negative"),
        pytest.param(bucket(sizes=[[1920.0, 1080]]), r"resolutions\[0\]\.sizes", id="size-float"),
        pytest.param(bucket(sizes=[[True, 1080]]), r"resolutions\[0\]\.sizes", id="size-bool"),
        pytest.param(bucket(widescreen=[1920]), r"resolutions\[0\]\.widescreen", id="wide-short"),
        pytest.param(bucket(widescreen="16:9"), r"resolutions\[0\]\.widescreen", id="wide-text"),
        pytest.param(
            bucket(interlaced_tag=""), r"resolutions\[0\]\.interlaced_tag", id="interlaced-empty"
        ),
        pytest.param(
            bucket(interlaced_tag="1080p"), "also a resolution tag", id="interlaced-collides"
        ),
    ],
)
def test_invalid_tables_are_rejected_with_where_and_why(
    tmp_path: Path, config: object, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _ = load_naming_config(write(tmp_path, config))


def test_errors_name_the_entry_at_fault(tmp_path: Path) -> None:
    good = {"tag": "720p", "sizes": [[1280, 720]]}
    config = minimal(resolutions=[good, good, {"tag": "x", "sizes": [[1, 0]]}])
    with pytest.raises(ValueError, match=r"^resolutions\[2\]\.sizes "):
        _ = load_naming_config(write(tmp_path, config))


def test_the_server_uses_the_configured_table(tmp_path: Path) -> None:
    path = write(tmp_path, minimal())
    settings = Settings.from_env(env(tmp_path, VIDEX_NAMING_CONFIG=str(path)))
    assert settings.naming == load_naming_config(path)
    assert Settings.from_env(env(tmp_path)).naming == DEFAULT_NAMING


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(None, id="missing-file"),
        pytest.param("{not json", id="not-json"),
        pytest.param('{"version": 1}', id="invalid-table"),
        pytest.param(b"\xff\xfe", id="not-utf8"),
    ],
)
def test_a_bad_naming_file_stops_the_server_from_starting(
    tmp_path: Path, contents: str | bytes | None
) -> None:
    path = tmp_path / "naming.json"
    if isinstance(contents, str):
        _ = path.write_text(contents, encoding="utf-8")
    elif isinstance(contents, bytes):
        _ = path.write_bytes(contents)
    with pytest.raises(ConfigError, match=r"^VIDEX_NAMING_CONFIG: "):
        _ = Settings.from_env(env(tmp_path, VIDEX_NAMING_CONFIG=str(path)))
