"""Guards on the code itself: modules small enough to read whole, and no silenced type checks."""

from pathlib import Path

import pytest

SOURCES = sorted((Path(__file__).parents[1] / "src").rglob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_module(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count("\n") <= 400, "split the module rather than growing it"
    assert "type: ignore" not in text
    assert "pyrefly: ignore" not in text
