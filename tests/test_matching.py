from pathlib import Path

import pytest
from pydantic import BaseModel

from videx.server.matching import (
    NAME_FLOOR,
    THRESHOLD,
    Candidate,
    duration_bonus,
    normalize,
    similarity,
    suggest,
)


class Ranking(BaseModel):
    file: str
    videos: list[str]
    best: str


class Cases(BaseModel):
    same: list[tuple[str, str]]
    different: list[tuple[str, str]]
    rankings: list[Ranking]


CASES = Cases.model_validate_json((Path(__file__).parent / "matching_cases.json").read_bytes())


@pytest.mark.parametrize(("a", "b"), CASES.same)
def test_same_names_reach_the_threshold(a: str, b: str) -> None:
    assert similarity(normalize(a), normalize(b)) >= THRESHOLD


@pytest.mark.parametrize(("a", "b"), CASES.different)
def test_different_names_stay_below_it(a: str, b: str) -> None:
    assert similarity(normalize(a), normalize(b)) < THRESHOLD


@pytest.mark.parametrize("case", CASES.rankings)
def test_the_right_title_ranks_first(case: Ranking) -> None:
    candidates = [Candidate(i, [normalize(t)], []) for i, t in enumerate(case.videos)]
    best = suggest([normalize(case.file)], None, candidates)[0]
    assert case.videos[best.video_id] == case.best


def test_normalizing_gives_one_spelling() -> None:
    assert normalize("Show.S01E03.1080p [vx-v1-abcdef12].mkv") == normalize("show 1x3")
    assert normalize("Part IV").numbers == (4,)


def test_duration_supports_a_name_but_never_makes_one() -> None:
    assert duration_bonus(60_000_000, [61_000_000]) > 0
    assert duration_bonus(60_000_000, [200_000_000]) < 0
    assert duration_bonus(None, [1]) == 0
    weak = Candidate(1, [normalize("completely other words")], [60_000_000])
    assert suggest([normalize("this file")], 60_000_000, [weak]) == []
    assert NAME_FLOOR < THRESHOLD
