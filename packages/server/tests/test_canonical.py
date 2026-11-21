import json
from pathlib import Path
from typing import Any

import pytest

from videx_server.receipts.canonical import JsonInputError, canonical_json, parse_strict_json

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "canonicalization" / "cases.json"
CASES: list[dict[str, Any]] = json.loads(FIXTURES.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_canonical_fixtures(case: dict[str, Any]) -> None:
    assert canonical_json(case["value"]).decode("utf-8") == case["canonical"]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":1,"a":2}',
        b'{"a":1.0}',
        b'{"a":1e3}',
        b'{"a":NaN}',
        b'"\\ud800"',
        b"\xef\xbb\xbf{}",
    ],
)
def test_strict_parser_rejects(raw: bytes) -> None:
    with pytest.raises(JsonInputError):
        parse_strict_json(raw)


def test_large_integers_survive() -> None:
    assert parse_strict_json(b'{"a":9223372036854775807}') == {"a": 2**63 - 1}
