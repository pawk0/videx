"""Possible-match scoring (services/matching.py) and how the file page exposes it."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from server_helpers import HASH_A, HASH_B, Api, fingerprint, start_queue, technical
from test_web import sign_in
from videx_server.services import matching as m
from videx_server.services import queries, reads
from videx_server.services.context import Services

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "filenames" / "matching.json"
CASES: dict[str, Any] = json.loads(FIXTURES.read_text(encoding="utf-8"))
NO_WEIGHTS = m.Weights([])
MINUTE = 60_000_000


def name_similarity(a: m.Name, b: m.Name, weights: m.Weights = NO_WEIGHTS) -> float:
    return m.name_similarity(a, b, weights, m.near_words(a.loose, b.loose))


def similarity(a: str, b: str) -> float:
    return max(name_similarity(x, y) for x in m.name_forms(a) for y in m.name_forms(b))


def video(video_id: int, title: str, **metadata: Any) -> m.Candidate:
    candidate = m.Candidate("video", video_id)
    candidate.add_title(m.name_forms(title, has_extension=False))
    for name in metadata.pop("names", []):
        candidate.add_name(m.name_forms(name))
    candidate.add_duration(metadata.pop("duration", None))
    candidate.streams.extend(metadata.pop("streams", []))
    assert not metadata
    return candidate


def provisional(file_id: int, name: str, **fields: Any) -> m.Candidate:
    candidate = m.Candidate("provisional_file", file_id, **fields)
    candidate.add_name(m.name_forms(name))
    return candidate


def ranked(index: m.Index, query: m.Query) -> list[tuple[str, int, list[str]]]:
    return [(s.kind, s.id, list(s.reasons)) for s in index.suggest(query)]


@pytest.mark.parametrize(("a", "b"), CASES["same"])
def test_same_content_names_reach_the_threshold(a: str, b: str) -> None:
    assert similarity(a, b) >= m.THRESHOLD
    assert similarity(b, a) >= m.THRESHOLD


@pytest.mark.parametrize(("a", "b"), CASES["different"])
def test_different_content_names_stay_below_the_threshold(a: str, b: str) -> None:
    assert similarity(a, b) < m.THRESHOLD
    assert similarity(b, a) < m.THRESHOLD


@pytest.mark.parametrize("case", CASES["rankings"], ids=lambda case: case["file"])
def test_best_title_ranks_first(case: dict[str, Any]) -> None:
    titles: list[str] = case["videos"]
    index = m.Index([video(i, title) for i, title in enumerate(titles, 1)])
    suggestions = index.suggest(m.Query([case["file"]]))
    assert suggestions, "no suggestions"
    assert titles[suggestions[0].id - 1] == case["best"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        pytest.param(
            "Show.S02E05.1080p.WEB-DL.x264.DDP5.1 [vx-v1-abcd1234].mkv",
            {"text": "show s2 e5", "episode": (2, 5)},  # Same as "Show 2x05" or "Show S2 E5".
            id="release labels and tags",
        ),
        pytest.param("Talk Part IV.mp4", {"part": 4}, id="roman part"),
        pytest.param("Talk Pt.4.mp4", {"text": "talk part 4", "part": 4}, id="part abbreviation"),
        pytest.param("GardenTourPart2.mp4", {"text": "garden tour part 2"}, id="camel case"),
        pytest.param("Talk Ep 7.mp4", {"text": "talk e7", "episode": (None, 7)}, id="ep word"),
        pytest.param("Talk 2021 3.mp4", {"year": 2021, "numbers": frozenset({3})}, id="year"),
        pytest.param(
            "Talk_20240512_143005.mp4",
            {
                "text": "talk 2024 05-12 143005",
                "year": 2024,
                "day": date(2024, 5, 12),
                "numbers": frozenset({143005}),
            },
            id="date and time",
        ),
        pytest.param("Talk 5.1.2024.mp4", {"text": "talk 2024 01-05"}, id="date, not audio"),
        pytest.param("Talk.2019.5.1.mp4", {"text": "talk 2019"}, id="audio, not date"),
        pytest.param("Talk [v2 2024-05-12].mp4", {"text": "talk"}, id="tag with more than a date"),
    ],
)
def test_normalize_reads_markers(name: str, expected: dict[str, object]) -> None:
    normalized = m.normalize(name)
    assert {key: getattr(normalized, key) for key in expected} == expected


def test_normalize_without_extension() -> None:
    assert m.normalize("Some.Video.Name", has_extension=False).text == "some video name"


APOSTROPHES = {
    "straight": "'",
    "backtick": "`",
    "acute accent": "\u00b4",
    "modifier letter": "\u02bc",
    "left quote": "\u2018",
    "right quote": "\u2019",
}


@pytest.mark.parametrize(
    ("name", "forms"),
    [
        pytest.param(
            "Talk \u2014 Live: Q, A!.mp4", ["talk live q a"], id="em dash and punctuation"
        ),
        pytest.param("Talk\u2013Live.mp4", ["talk live"], id="en dash between letters"),
        pytest.param("Spider-Man.mp4", ["spider man", "spiderman"], id="hyphen compound"),
        pytest.param("Rock\u2019n\u2019Roll.mp4", ["rock n roll", "rocknroll"], id="apostrophes"),
        *(
            pytest.param(
                f"Don{mark}t Stop.mp4", ["don t stop", "dont stop"], id=f"apostrophe: {label}"
            )
            for label, mark in APOSTROPHES.items()
        ),
        pytest.param("Directors' Cut.mp4", ["directors cut"], id="apostrophe after word"),
        pytest.param("Show.S02E05.WEB-DL.mkv", ["show s2 e5"], id="identical forms merged"),
        pytest.param("2019-2020 Season.mp4", ["2019 2020 season"], id="digits not joined"),
        pytest.param(
            "Talk 05.12.2024.mp4", ["talk 2024 12-05", "talk 2024 05-12"], id="ambiguous date"
        ),
    ],
)
def test_name_forms(name: str, forms: list[str]) -> None:
    assert [form.text for form in m.name_forms(name)] == forms
    assert m.normalize(name).text == forms[0]


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        pytest.param("Spider-Man 1080p.mkv", 1, id="joined title"),
        pytest.param("Rock'n'Roll Night.mp4", 2, id="separate filename"),
    ],
)
def test_compound_forms_match_through_the_index(filename: str, expected: int) -> None:
    index = m.Index([video(1, "Spiderman"), video(2, "Garden", names=["Rock n Roll Night.mkv"])])
    assert [s.id for s in index.suggest(m.Query([filename]))] == [expected]


def test_each_distinct_name_counts_once_for_word_rarity() -> None:
    assert m.Candidate("video", 1).documents == []
    both = video(3, "Spider-Man", names=["Spider-Man.mkv", "spider man.mp4"])
    assert len(both.documents) == 2  # The title and one distinct name, with all their forms.


def test_rare_shared_words_count_more_than_common_ones() -> None:
    documents = [m.normalize(f"{place} vlog.mp4").tokens for place in "abcdefgh"]
    weights = m.Weights([*documents, m.normalize("paris trip.mp4").tokens])
    assert weights("vlog") < weights("paris") < weights("unseen")
    query = m.normalize("paris vlog.mp4")
    rare = name_similarity(query, m.normalize("paris trip.mp4"), weights)
    common = name_similarity(query, m.normalize("rome vlog.mp4"), weights)
    assert rare > common


def test_ambiguous_dates_in_opposite_orders_match_less() -> None:
    written = "Talk 05.12.2024.mp4"
    assert similarity(written, "Talk 05-12-2024.mp4") == 1.0
    assert similarity(written, "Talk 2024-05-12.mp4") == 1.0
    assert similarity(written, "Talk 2024-12-05.mp4") == 1.0
    assert similarity(written, "Talk 12.05.2024.mp4") == m.DATE_ORDER_CONFLICT
    # One name known both ways still matches fully: neither form hides the other.
    both = video(1, "Talk 12.05.2024", names=["Talk 2024-05-12.mp4"])
    assert m.Index([both]).suggest(m.Query([written]))[0].score == 1.0
    assert m.Index([both]).suggest(m.Query(["Talk 2024-12-05.mp4", written]))[0].score == 1.0


def test_duration_is_graded_and_conflicts_are_penalized() -> None:
    hour = 60 * MINUTE
    assert m.duration_score(hour, [hour + 1_000_000]) == m.DURATION_BONUS
    fading = m.duration_score(hour, [hour + 2 * 72_000_000])  # Twice the 2% tolerance.
    assert 0 < fading < m.DURATION_BONUS
    assert m.duration_score(hour, [int(hour * 0.8)]) == 0.0
    assert m.duration_score(hour, [10 * MINUTE]) == m.DURATION_PENALTY
    assert m.duration_score(hour, [10 * MINUTE, hour]) == m.DURATION_BONUS  # Best file counts.
    assert m.duration_score(None, [hour]) == 0.0


def test_same_duration_is_equal_to_the_millisecond() -> None:
    hour = 60 * MINUTE
    assert m.same_duration(hour + 123_400, [hour + 123_999])  # Both show 1:00:00.123.
    assert not m.same_duration(hour + 123_999, [hour + 124_000])
    assert m.same_duration(hour, [10 * MINUTE, hour])
    assert not m.same_duration(None, [hour])
    assert not m.same_duration(hour, [])


def test_duration_adjusts_ranking() -> None:
    index = m.Index(
        [
            video(1, "Garden Tour", duration=40 * MINUTE),
            video(2, "Garden Tour", duration=3 * MINUTE),
            video(3, "Garden Tour", duration=3 * MINUTE + 1_500_000),
        ]
    )
    query = m.Query(["garden tour.mp4"], duration_us=3 * MINUTE)
    assert ranked(index, query) == [
        ("video", 2, ["title_similarity", "duration_match"]),
        ("video", 3, ["title_similarity", "duration_similarity"]),
        ("video", 1, ["title_similarity", "duration_mismatch"]),
    ]


def test_duration_alone_does_not_suggest() -> None:
    index = m.Index([video(1, "Completely Different", duration=5 * MINUTE)])
    assert index.suggest(m.Query(["garden tour.mp4"], duration_us=5 * MINUTE)) == []


def test_provisional_fingerprint_evidence() -> None:
    index = m.Index(
        [
            provisional(1, "unrelated.mp4", full_hash=HASH_A),
            provisional(2, "also unrelated.mp4", byte_size=1000),
            provisional(3, "garden tour.mp4", full_hash=HASH_B),
            provisional(4, "garden tour.mp4", byte_size=999),
            provisional(5, "garden tour.mp4"),
            provisional(6, "garden tour.mp4", hash_algorithm="other", full_hash=HASH_B),
        ]
    )
    query = m.Query(["garden tour.mkv"], hash_algorithm="blake3", full_hash=HASH_A, byte_size=1000)
    suggestions = index.suggest(query)
    assert [(s.id, list(s.reasons)) for s in suggestions] == [
        (1, ["partial_hash_match"]),
        (5, ["filename_similarity"]),
        (6, ["filename_similarity"]),  # A hash from another algorithm is not comparable.
        (2, ["size_match"]),
        (3, ["filename_similarity", "fingerprint_conflict"]),
        (4, ["filename_similarity", "fingerprint_conflict"]),
    ]
    scores = [s.score for s in suggestions]
    assert scores[:3] == [1.0, 1.0, 1.0] and scores[4:] == [0.5, 0.5]
    assert m.SIZE_BONUS <= scores[3] < 1.0


def test_matching_hash_and_size_count_as_one_hash_match() -> None:
    index = m.Index([provisional(1, "unrelated.mp4", full_hash=HASH_A, byte_size=1000)])
    query = m.Query(["garden tour.mkv"], hash_algorithm="blake3", full_hash=HASH_A, byte_size=1000)
    assert ranked(index, query) == [("provisional_file", 1, ["partial_hash_match"])]


def test_word_index_still_finds_typos_and_skips_unrelated_videos() -> None:
    index = m.Index([video(1, "Documentary"), video(2, "Garden Tour"), video(3, "Doc")])
    assert [s.id for s in index.suggest(m.Query(["documentry.mp4"]))] == [1]
    assert index.suggest(m.Query(["unrelated words.mp4"])) == []


def test_exclusions_and_limit() -> None:
    index = m.Index([video(i, "Garden Tour") for i in range(1, 6)] + [provisional(9, "garden.mp4")])
    query = m.Query(["garden tour.mp4"], exclude_video_id=2, exclude_file_id=9)
    assert [s.id for s in index.suggest(query, limit=3)] == [1, 3, 4]


# ---------------------------------------------------------------- through the API and pages


def test_file_suggestions_return_scores_best_first(api: Api, services: Services) -> None:
    episode = {}
    for number in (3, 4, 5):
        episode[number] = api.mutate("POST", "/videos", name=f"Show S01E0{number}")["video_id"]
        api.mutate(
            "POST",
            "/files",
            fingerprint=fingerprint(f"{number:02x}" * 32),
            technical=technical(duration=20 * MINUTE),
            filenames=[f"Show.S01E0{number}.720p.mkv"],
            video_id=episode[number],
        )
    file_id = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint("ee" * 32),
        technical=technical(duration=20 * MINUTE),
        filenames=["Show S01E04 1080p WEB-DL.mkv"],
    )["file_id"]
    with services.database.read() as session:
        file = queries.get_file(session, file_id)
        # Neighbouring episodes drop out.
        [best] = reads.suggest_for_file(session, services.match_indexes, file)
    assert best.kind == "video" and best.id == episode[4]
    assert best.score == 1.0
    assert best.reasons == [
        "title_similarity",
        "filename_similarity",
        "duration_match",
    ]


def test_later_loads_reuse_names_and_see_a_renamed_video(api: Api, services: Services) -> None:
    video_id = api.mutate("POST", "/videos", name="Quiet Harbour")["video_id"]
    query = m.Query(["Loud Mountain.mkv"])
    m.name_forms.cache_clear()
    with services.database.read() as session:
        assert m.load_index(session).suggest(query) == []
        normalized = m.name_forms.cache_info().misses
        assert m.load_index(session).suggest(query) == []
        assert m.name_forms.cache_info().misses == normalized
    api.mutate("PATCH", f"/videos/{video_id}", expected_revision=1, name="Loud Mountain")
    with services.database.read() as session:
        assert [s.id for s in m.load_index(session).suggest(query)] == [video_id]


def test_index_is_loaded_again_only_after_the_catalog_changes(
    client: TestClient, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.mutate("POST", "/videos", name="Quiet Harbour")
    first, second = (
        api.mutate("POST", "/files", fingerprint=fingerprint(h), filenames=[name])["file_id"]
        for h, name in ((HASH_A, "Garden Tour.mkv"), (HASH_B, "Loud Mountain.mkv"))
    )
    loads = 0
    load_index = m.load_index

    def counted(session: Session) -> m.Index:
        nonlocal loads
        loads += 1
        return load_index(session)

    monkeypatch.setattr(m, "load_index", counted)
    sign_in(client)
    # Going from file to file, as with Skip in the review queue, changes nothing.
    location = start_queue(client, "/files?video=unidentified")
    assert client.get(location).status_code == 200
    assert "similar to the video title" not in client.get(f"/files/{second}").text
    assert client.get(f"/files/{first}").status_code == 200
    assert loads == 1
    # Any change to the catalog shows on the next page.
    video_id = api.mutate("POST", "/videos", name="Loud Mountain")["video_id"]
    assert "similar to the video title" in client.get(f"/files/{second}").text
    assert loads == 2
    api.mutate("PATCH", f"/videos/{video_id}", expected_revision=1, name="Something Else")
    assert "similar to the video title" not in client.get(f"/files/{second}").text
    assert loads == 3


def test_file_page_shows_score_and_hides_merge_for_a_contradicting_record(
    client: TestClient, api: Api
) -> None:
    collected = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(HASH_A, 1000),
        filenames=["Garden Tour.mkv"],
    )["file_id"]
    matching_record = api.mutate("POST", "/files", filenames=["garden tour.mp4"])["file_id"]
    contradicting = api.mutate(
        "POST",
        "/files",
        filenames=["garden tour (old).mp4"],
        fingerprint={"hash_algorithm": None, "full_hash": None, "byte_size": 5},
    )["file_id"]
    sign_in(client)
    page = client.get(f"/files/{collected}").text
    assert "<th>Score</th>" in page
    assert "100%" in page
    assert "different hash or size than the provisional record" in page
    merges = page.count('name="action" value="merge_provisional"')
    assert f'name="file_id" value="{matching_record}"' in page
    assert f'name="file_id" value="{contradicting}"' not in page
    assert merges == 1


def test_equal_video_stream_suggests_a_video_whatever_its_names() -> None:
    stored = m.VideoStream(5_000_000, "h264", 20 * MINUTE)
    index = m.Index([video(1, "Garden Tour", streams=[stored]), video(2, "Harbour Walk")])

    def found(stream: m.VideoStream | None) -> list[tuple[str, int, list[str]]]:
        return ranked(index, m.Query(["a8f31c.mkv"], stream=stream))

    match = [("video", 1, ["video_stream_match"])]
    # Replacing the audio can move the duration slightly.
    assert found(m.VideoStream(5_000_000, "H264", 20 * MINUTE + 500_000)) == match
    assert found(m.VideoStream(5_000_000)) == match  # Unknown codec and duration.
    assert found(None) == []
    assert found(m.VideoStream(5_000_001, "h264", 20 * MINUTE)) == []
    assert found(m.VideoStream(5_000_000, "hevc", 20 * MINUTE)) == []
    assert found(m.VideoStream(5_000_000, "h264", 5 * MINUTE)) == []


def test_equal_video_stream_outranks_a_similar_name() -> None:
    stream = m.VideoStream(5_000_000, "h264", 20 * MINUTE)
    index = m.Index([video(1, "Garden Tour"), video(2, "Garden Walk", streams=[stream])])
    best = index.suggest(m.Query(["Garden Tours.mkv"], stream=stream))[0]
    assert (best.id, best.reasons[-1]) == (2, "video_stream_match")


def test_file_page_suggests_the_video_of_a_remux(client: TestClient, api: Api) -> None:
    stream = {**technical(), "video_stream_bytes": 912_345}
    known = api.mutate("POST", "/videos", name="Garden Tour")["video_id"]
    api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(HASH_A),
        technical=stream,
        filenames=["Garden Tour.mp4"],
        video_id=known,
    )
    remux = api.mutate(
        "POST",
        "/files",
        fingerprint=fingerprint(HASH_B),
        technical=stream,
        filenames=["a8f31c.mkv"],
    )["file_id"]
    sign_in(client)
    page = client.get(f"/files/{remux}").text
    assert "same video stream size, same duration" in page
    assert f"v{known}" in page
    assert "912,345" in page
