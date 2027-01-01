"""Phrases left out when names are compared (docs/DESIGN.md "Ignored phrases")."""

import html
import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server_helpers import HASH_A, Api, fingerprint
from test_web import sign_in
from videx_server.naming.ignored import ignored_pattern
from videx_server.services import matching as m

SITE = "Video Featured Blah"


def texts(name: str, *phrases: str) -> set[str]:
    return {form.text for form in m.name_forms(name, ignored=ignored_pattern(phrases))}


@pytest.mark.parametrize(
    ("name", "phrase"),
    [
        pytest.param("Video Featured Blah Garden Tour.mp4", SITE, id="start"),
        pytest.param("Garden Tour - Video Featured Blah.mp4", SITE, id="end"),
        pytest.param("Garden Video Featured Blah Tour.mp4", SITE, id="middle"),
        pytest.param("video.featured_BLAH-Garden.Tour.mp4", SITE, id="case and separators"),
        pytest.param("VideoFeaturedBlahGardenTour.mp4", SITE, id="camel case name"),
        pytest.param("Video Featured Blah Garden Tour.mp4", "VideoFeaturedBlah", id="camel phrase"),
        pytest.param("Garden Tour - Video Featured Blah (1).mp4", SITE, id="copy suffix"),
        pytest.param("Vid\u00e9os Caf\u00e9 Garden Tour.mp4", "videos cafe", id="accents in name"),
        pytest.param("Videos Cafe Garden Tour.mp4", "Vide\u0301os Caf\u00e9", id="in phrase"),
        pytest.param("Bob\u2019s Videos Garden Tour.mp4", "Bob's Videos", id="apostrophe"),
        pytest.param("site24.example.com_Garden_Tour.mp4", "site24.example.com", id="address"),
        pytest.param("Site (HD)+ Garden Tour.mp4", "Site (HD)+", id="regex characters"),
    ],
)
def test_phrase_is_left_out(name: str, phrase: str) -> None:
    assert texts(name, phrase) == {"garden tour"}


@pytest.mark.parametrize(
    ("name", "phrase", "expected"),
    [
        pytest.param("Blahs Garden.mp4", "Blah", {"blahs garden"}, id="longer word"),
        pytest.param("Channel 70 Garden.mp4", "Channel 7", {"channel 70 garden"}, id="number"),
        pytest.param("Garden 710.mp4", "7 10", {"garden 710"}, id="numbers together"),
        pytest.param("Don't Stop.mp4", "Don", {"don t stop", "dont stop"}, id="contraction"),
        pytest.param("Video Garden Blah.mp4", SITE, {"video garden blah"}, id="other words"),
    ],
)
def test_only_the_whole_phrase_is_left_out(name: str, phrase: str, expected: set[str]) -> None:
    assert texts(name, phrase) == expected


def test_longest_phrase_wins_and_every_occurrence_goes() -> None:
    assert texts("Blah Blah Site Garden Blah.mp4", "Blah", "Blah Site") == {"garden"}


def test_numbers_of_a_phrase_are_not_read_as_markers() -> None:
    forms = m.name_forms("Channel 7 Garden 3.mp4", ignored=ignored_pattern(["Channel 7"]))
    assert [(f.text, f.numbers) for f in forms] == [("garden 3", {3})]


def video(video_id: int, title: str, filename: str, ignored: re.Pattern[str] | None) -> m.Candidate:
    candidate = m.Candidate("video", video_id)
    candidate.add_title(m.name_forms(title, has_extension=False, ignored=ignored))
    candidate.add_name(m.name_forms(filename, ignored=ignored))
    return candidate


def test_shared_phrase_no_longer_suggests_an_unrelated_video() -> None:
    def suggested(filename: str, *phrases: str) -> list[tuple[int, float]]:
        ignored = ignored_pattern(phrases)
        index = m.Index(
            [
                video(1, "Kettle", f"{SITE} Kettle.mp4", ignored),
                video(2, "Zebra", "Zebra.mp4", ignored),
            ],
            ignored,
        )
        return [(s.id, s.score) for s in index.suggest(m.Query([filename]))]

    assert [i for i, _ in suggested(f"{SITE} Zebra.mkv")] == [1]  # Wrong, and misses video 2.
    assert suggested(f"{SITE} Zebra.mkv", SITE) == [(2, 1.0)]
    assert suggested(f"{SITE}.mkv", SITE) == []  # Nothing else in the name to compare.


def change(client: TestClient, csrf: str, path: str = "", **fields: str) -> Any:
    return client.post(
        f"/ignored-phrases{path}",
        data={"csrf_token": csrf, "operation_id": str(uuid.uuid4()), **fields},
        follow_redirects=False,
    )


def phrase_ids(client: TestClient) -> list[str]:
    return re.findall(r"/ignored-phrases/(\d+)/remove", client.get("/ignored-phrases").text)


def test_adding_and_removing_a_phrase_changes_the_matches(client: TestClient, api: Api) -> None:
    kettle = api.mutate("POST", "/videos", name=f"{SITE} Kettle")["video_id"]
    zebra = api.mutate("POST", "/videos", name="Zebra")["video_id"]
    name = f"{SITE} Zebra.mp4"
    file_id = api.mutate("POST", "/files", fingerprint=fingerprint(HASH_A), filenames=[name])[
        "file_id"
    ]
    csrf = sign_in(client)

    def matches() -> set[int]:
        page = client.get(f"/files/{file_id}").text
        assert name in page  # The recorded filename stays as it is.
        return {video for video in (kettle, zebra) if f'href="/videos/{video}"' in page}

    assert matches() == {kettle}
    assert change(client, csrf, phrase=f" {SITE} ").status_code == 303
    assert SITE in client.get("/ignored-phrases").text
    assert matches() == {zebra}
    (phrase_id,) = phrase_ids(client)
    assert change(client, csrf, f"/{phrase_id}/remove").status_code == 303
    assert "No phrases are ignored" in client.get("/ignored-phrases").text
    assert matches() == {kettle}


def test_new_video_name_leaves_out_the_phrase(client: TestClient, api: Api) -> None:
    name = f"{SITE} - Zebra"
    file_id = api.mutate(
        "POST", "/files", fingerprint=fingerprint(HASH_A), filenames=[f"{name}.mp4"]
    )["file_id"]
    csrf = sign_in(client)
    assert f'<input name="name" value="{name}"' in client.get(f"/files/{file_id}").text
    change(client, csrf, phrase=SITE)
    page = client.get(f"/files/{file_id}").text
    assert '<input name="name" value="Zebra"' in page
    assert f'data-swap-name="{name}"' in page  # One click gives the name as in the file.


def test_a_provisional_record_is_compared_without_the_phrase(client: TestClient, api: Api) -> None:
    record = api.mutate("POST", "/files", filenames=[f"{SITE} Kettle.mp4"])["file_id"]
    file_id = api.mutate(
        "POST", "/files", fingerprint=fingerprint(HASH_A), filenames=[f"{SITE} Zebra.mp4"]
    )["file_id"]
    csrf = sign_in(client)
    assert f'href="/files/{record}"' in client.get(f"/files/{file_id}").text
    change(client, csrf, phrase=SITE)
    assert f'href="/files/{record}"' not in client.get(f"/files/{file_id}").text


@pytest.mark.parametrize(
    ("phrase", "status", "message"),
    [
        pytest.param("", 422, "at least one letter or digit", id="empty"),
        pytest.param(" - ", 422, "at least one letter or digit", id="no words"),
        pytest.param("[Blah]", 422, "cannot contain brackets", id="brackets"),
        pytest.param("video.featured_BLAH", 409, f"already ignored, as “{SITE}”", id="repeated"),
    ],
)
def test_unusable_phrases_are_refused(
    client: TestClient, phrase: str, status: int, message: str
) -> None:
    csrf = sign_in(client)
    assert change(client, csrf, phrase=SITE).status_code == 303
    response = change(client, csrf, phrase=phrase)
    assert response.status_code == status
    assert message in html.unescape(response.text)
    assert len(phrase_ids(client)) == 1


def test_a_removed_phrases_number_is_not_reused(client: TestClient) -> None:
    csrf = sign_in(client)
    change(client, csrf, phrase="Blah")
    (first,) = phrase_ids(client)
    change(client, csrf, f"/{first}/remove")
    change(client, csrf, phrase="Other")
    assert change(client, csrf, f"/{first}/remove").status_code == 404  # From an old page.
    assert "Other" in client.get("/ignored-phrases").text


def test_the_list_keeps_the_way_back_to_the_file(client: TestClient, api: Api) -> None:
    file_id = api.mutate(
        "POST", "/files", fingerprint=fingerprint(HASH_A), filenames=["Zebra.mp4"]
    )["file_id"]
    csrf = sign_in(client)
    link = f"/ignored-phrases?back=/files/{file_id}"
    assert f'href="{link}"' in client.get(f"/files/{file_id}").text
    assert f'<a href="/files/{file_id}">← Back</a>' in client.get(link).text
    added = change(client, csrf, phrase="Blah", back=f"/files/{file_id}")
    assert f'<a href="/files/{file_id}">← Back</a>' in client.get(added.headers["location"]).text
    assert "← Back" not in client.get("/ignored-phrases?back=//example.com").text


def test_the_page_needs_a_sign_in_and_changes_a_csrf_token(client: TestClient) -> None:
    response = client.get("/ignored-phrases", follow_redirects=False)
    assert response.headers["location"] == "/sign-in"
    sign_in(client)
    assert change(client, "wrong", phrase="Blah").status_code == 403
    assert phrase_ids(client) == []
