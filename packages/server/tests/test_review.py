"""The in-memory review model: merging technical metadata into a file state."""

from pydantic import JsonValue

from videx_contracts.api.previews import Resolution
from videx_contracts.common import PrimaryVideo, TechnicalMetadata
from videx_server.services.review import FileState, Resolver, merge_technical, state_json


def _state(technical: TechnicalMetadata) -> FileState:
    return FileState(
        id=1,
        revision=1,
        video_id=None,
        hash_algorithm=None,
        full_hash=None,
        byte_size=None,
        assessment="unreviewed",
        derivation_type=None,
        notes=None,
        flaws=None,
        technical=technical,
        filenames=set(),
        origins={},
    )


def _technical(
    duration_us: int | None = None,
    codec: str | None = None,
    width: int | None = None,
    height: int | None = None,
) -> TechnicalMetadata:
    return TechnicalMetadata(
        duration_us=duration_us,
        container=None,
        primary_video=PrimaryVideo(video_codec=codec, width=width, height=height, scan_type=None),
        bitrate_bps=None,
    )


def test_unknown_values_are_filled_without_review() -> None:
    state = _state(_technical(codec="h264"))
    original = state.copy()
    resolver = Resolver([])
    merge_technical(
        state, _technical(duration_us=5, codec="h264", width=640, height=360), resolver, ""
    )
    assert resolver.conflicts == [] and not resolver.unresolved
    assert state.technical == _technical(duration_us=5, codec="h264", width=640, height=360)
    assert original.technical == _technical(codec="h264")  # Copies never share a change.


def test_conflicting_values_wait_for_a_resolution() -> None:
    state = _state(_technical(duration_us=5, width=640, height=360))
    resolver = Resolver([])
    merge_technical(state, _technical(duration_us=6, width=1280, height=720), resolver, "/c")
    assert [c.key for c in resolver.conflicts] == [
        "/c/technical/duration_us",
        "/c/technical/primary_video",
    ]
    assert resolver.unresolved
    assert state.technical == _technical(duration_us=5, width=640, height=360)


def test_a_chosen_primary_video_value_is_kept() -> None:
    state = _state(_technical(width=640, height=360))
    chosen = PrimaryVideo(video_codec="av1", width=800, height=450, scan_type="progressive")
    value: dict[str, JsonValue] = chosen.model_dump(mode="json")
    resolver = Resolver([Resolution(key="/technical/primary_video", choice="value", value=value)])
    merge_technical(state, _technical(width=1280, height=720), resolver, "")
    resolver.finish()
    assert state.technical.primary_video == chosen
    assert state_json(state)["technical"] == {
        "duration_us": None,
        "container": None,
        "bitrate_bps": None,
        "video_stream_bytes": None,
        "primary_video": value,
    }
