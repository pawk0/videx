import pytest

from videx_server.naming.titles import plain_title, suggested_title


@pytest.mark.parametrize(
    ("filename", "title"),
    [
        ("file.name.something.mkv", "File Name Something"),
        ("file_name_something [1080p][x264].mkv", "File Name Something"),
        ("Some.Talk.2019.1080p.mkv", "Some Talk 2019 1080p"),
        ("Talk \u2014 Live.mkv", "Talk - Live"),
        ("Talk\u2013Live.mkv", "Talk-Live"),
        ("don\u2019t stop.mkv", "Don't Stop"),
        # A downloader's duplicate number.
        ("Filename (1).mkv", "Filename"),
        ("Filename(2) [1080p].mkv", "Filename"),
        ("file.name.something [1080p] (1).mkv", "File Name Something"),
        ("Filename (1) (1).mkv", "Filename"),
        ("Filename (2019).mkv", "Filename (2019)"),
        ("Filename (1) Extra.mkv", "Filename (1) Extra"),
        ("(1).mkv", "(1)"),
        # Dots that are not separators.
        ("Mr. Smith goes.home.mkv", "Mr. Smith goes.home"),
        ("Mr._Smith.mkv", "Mr. Smith"),
        ("Trip.2024.01.15.Lake.mkv", "Trip 2024.01.15 Lake"),
        ("Trip.15.01.2024.mkv", "Trip 15.01.2024"),
        ("demo.v1.5.h.264.mkv", "Demo v1.5 H.264"),
        # Case is only added to names without capitalized words.
        ("talk about NASA.mkv", "Talk About NASA"),
        ("some.show.s01e03.1080p.WEB-DL.x264.mkv", "Some Show S01E03 1080p WEB-DL x264"),
        ("iPhone review.mkv", "iPhone review"),
        ("The Lord of the Dance.mkv", "The Lord of the Dance"),
        ("cafe\u0301te\u0301ria.tour.mkv", "Caf\u00e9t\u00e9ria Tour"),
        ("[only a tag].mkv", ""),
    ],
)
def test_suggested_title(filename: str, title: str) -> None:
    assert suggested_title(filename) == title


def test_plain_title_keeps_the_name_as_written() -> None:
    assert plain_title("file.name\u2014x [1080p].mkv") == "file.name\u2014x"
