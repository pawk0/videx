"""Detected issues: checks of a file's bytes for defects that need no judgment (docs/DESIGN.md
"Detected issues").

The checks fall in two groups, each in its own module with its own version in
``videx_contracts.detections``, shared with the server:

- ``probe``: found with the media inspection (unreadable, truncated, no audio, audio and video
  lengths, mixed interlacing), with ``structure`` reading the sizes the container declares. Any
  collection runs them again, also from the hash cache, so raising ``PROBE_CHECKS_VERSION`` only
  inspects known files again.
- ``read``: found where the whole file is read (zero-filled blocks while hashing, then the
  timeline: timestamp gaps, fragment numbers, MPEG-TS continuity, and video stored twice, in
  ``repeats``). Raising ``READ_CHECKS_VERSION`` makes the collector read known files in full
  again.

Each module's docstring specifies its checks, their details, and when to raise its version.
``detection_set`` puts together what one collection sends: each group that ran, with whether
every check of it did, and the issues found.
"""

from videx_collector.detection.read import Timeline, ZeroBlocks
from videx_contracts.detections import (
    PROBE_CHECKS_VERSION,
    READ_CHECKS_VERSION,
    ChecksRun,
    DetectionInput,
    DetectionSet,
)


def detection_set(
    zeros: ZeroBlocks | None,
    probed: tuple[DetectionInput, ...] | None,
    timeline: Timeline | None = None,
    unreadable: tuple[DetectionInput, ...] = (),
) -> DetectionSet | None:
    """The set a collection sends, or None when no check ran (no claim at all).

    The probe checks ran when ``probed`` is known; they run all together or not at all. Those
    of a file ffprobe could not open are ``unreadable`` instead, an incomplete run. The
    read checks ran when the file was read under the current read version, which gives
    ``zeros`` (and the timeline, unless it could not be checked); they are complete only when
    the timeline was checked and would have seen a skipped segment."""
    probe = None if probed is None else ChecksRun(version=PROBE_CHECKS_VERSION, complete=True)
    if probed is None and unreadable:
        probe = ChecksRun(version=PROBE_CHECKS_VERSION, complete=False)
        probed = unreadable
    read = None
    if zeros is not None or timeline is not None:
        complete = zeros is not None and timeline is not None and timeline.complete
        read = ChecksRun(version=READ_CHECKS_VERSION, complete=complete)
    if probe is None and read is None:
        return None
    items = [*(probed or ())]
    zero = None if zeros is None else zeros.detection()
    if zero is not None:
        items.append(zero)
    if timeline is not None:
        items.extend(timeline.detections())
    return DetectionSet(probe=probe, read=read, items=sorted(items, key=lambda d: d.code))
