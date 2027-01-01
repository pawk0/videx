import pytest

from videx_server.naming.ignored import ignored_pattern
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


@pytest.mark.parametrize(
    ("filename", "title"),
    [
        ("Video Featured Blah Garden Tour.mp4", "Garden Tour"),
        ("Video Featured Blah - Garden Tour.mp4", "Garden Tour"),
        ("Garden Tour - video.featured.blah (1).mp4", "Garden Tour"),
        ("Garden Tour (Video Featured Blah).mp4", "Garden Tour"),
        ("Garden Tour (Video Featured Blah 2019).mp4", "Garden Tour (2019)"),
        ("VideoFeaturedBlahGarden Tour.mp4", "Garden Tour"),
        ("Video Featured Blah - Channel 7 - Garden Tour.mp4", "Garden Tour"),
        # One separator stays between what is left.
        ("Garden Video Featured Blah Tour.mp4", "Garden Tour"),
        ("Garden - Video Featured Blah - Tour.mp4", "Garden - Tour"),
        ("Garden \u2014 Video Featured Blah Tour.mp4", "Garden - Tour"),
        ("Garden Video Featured Blah - Channel 7 Tour.mp4", "Garden Tour"),
        # The rest is tidied as if the phrase had not been there.
        ("video.featured.blah.garden.tour.mp4", "Garden Tour"),
        ("garden.video.featured.blah.tour.mp4", "Garden Tour"),
        ("Video Featured Blah - garden.tour.mp4", "Garden Tour"),
        ("Video Featured Blah garden tour.mp4", "Garden Tour"),
        # Accents and punctuation of the rest stay.
        ("Cafe\u0301 \u2026 Tour Site\u0301.mp4", "Caf\u00e9 \u2026 Tour"),
        ("Mr. Smith Jr. - Video Featured Blah.mp4", "Mr. Smith Jr."),
        ("What Now? Video Featured Blah.mp4", "What Now?"),
        # Nothing else is left.
        ("Video Featured Blah.mp4", "Video Featured Blah"),
        ("Video Featured Blah - Channel 7.mp4", "Video Featured Blah - Channel 7"),
        # Not the phrase.
        ("Channel 70 Garden.mp4", "Channel 70 Garden"),
    ],
)
def test_suggested_title_leaves_out_ignored_phrases(filename: str, title: str) -> None:
    ignored = ignored_pattern(["Video Featured Blah", "Channel 7", "Site"])
    assert suggested_title(filename, ignored) == title


def test_plain_title_keeps_the_name_as_written() -> None:
    assert plain_title("file.name\u2014x [1080p].mkv") == "file.name\u2014x"
