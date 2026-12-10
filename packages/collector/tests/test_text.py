from videx_collector.ui.text import notes_line, notes_lines, sentence


def test_parts_end_as_sentences() -> None:
    assert sentence("Added to the catalog") == "Added to the catalog."
    assert sentence(" Done. ") == "Done."
    assert sentence("Really?") == "Really?"
    assert sentence("Already in the catalog (unchanged; not read again)") == (
        "Already in the catalog (unchanged; not read again)."
    )
    assert sentence("") == ""


def test_notes_skip_empty_parts() -> None:
    parts = ["", "Saved", "Detected: The file has no audio track."]
    assert notes_line(parts) == "Saved. Detected: The file has no audio track."
    assert notes_lines(parts) == "Saved.\nDetected: The file has no audio track."
    assert notes_line([]) == ""
