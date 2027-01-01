"""Dates in filenames (naming/dates.py)."""

from datetime import date

import pytest

from videx_server.naming.dates import find_date

MAY_12 = date(2024, 5, 12)
DEC_5 = date(2024, 12, 5)


@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("Talk 2024-05-12", [MAY_12]),
        ("Talk_2024_05_12_1080p", [MAY_12]),
        ("Talk 2024 05 12", [MAY_12]),
        ("Talk 2024\u201305\u201312", [MAY_12]),
        ("Talk 2024-5-12", [MAY_12]),
        ("VID_20240512_143005", [MAY_12]),
        ("2024-05-12T14-30-05", [MAY_12]),
        ("Talk 12 May 2024", [MAY_12]),
        ("Talk 2024 May 12", [MAY_12]),
        ("Talk 12May2024", [MAY_12]),
        ("Talk May 12th, 2024", [MAY_12]),
        ("Talk Sept. 3, 2024", [date(2024, 9, 3)]),
        ("Talk 3-december-2024", [date(2024, 12, 3)]),
        ("Talk 05.12.2024", [DEC_5, MAY_12]),
        ("Talk 5-12-2024", [DEC_5, MAY_12]),
        ("Talk 05 12 2024", [DEC_5, MAY_12]),
        ("Talk 05.05.2024", [date(2024, 5, 5)]),
        ("Talk 25.12.2024", [date(2024, 12, 25)]),
        ("Talk 12-25-2024", [date(2024, 12, 25)]),
        ("Talk.24.05.12.1080p", [MAY_12, date(2012, 5, 24)]),
        ("Talk 10 06 11", [date(2010, 6, 11), date(2011, 6, 10), date(2011, 10, 6)]),
        ("Talk 31-12-99", [date(1999, 12, 31)]),
        ("Talk 10.11.12 2024-05-12", [MAY_12]),  # The least ambiguous one.
    ],
)
def test_readings_of_a_date(text: str, days: list[date]) -> None:
    found = find_date(text)
    assert found is not None
    assert [r.day for r in found.readings] == days
    assert all((r.order is not None) == (len(days) > 1) for r in found.readings)


@pytest.mark.parametrize(
    "text",
    [
        "Talk 2024",
        "Talk May 2024",
        "2019-2020 Season",
        "Talk 2023-02-30",
        "Talk 2024-25-12",
        "Talk 2024-05.12",
        "Talk.2019.5.1",
        "Talk 1 2 3",
        "Talk 14 30 55",
        "Talk 1-2-3",
        "Talk 240512",
        "Talk 1202405123",
        "Talk a20240512",
        "Talk 14-30-55",
    ],
)
def test_no_date(text: str) -> None:
    assert find_date(text) is None
