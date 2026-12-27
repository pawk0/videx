"""The Compare panel of a video: its unreviewed files beside the ones it keeps."""

from typing import Any

from sqlalchemy.orm import Session

from videx_contracts.common import ACCEPTED_ASSESSMENTS
from videx_server.services import browse
from videx_server.services import queries as q
from videx_server.services.matching import VideoStream
from videx_server.web.templating import short_duration

# Columns of the comparison panel that are marked where a file has the highest value.
COMPARED = ("pixels", "bitrate", "size")
# An unreviewed file whose duration is further than this from every file it is judged against
# is flagged. Encodes and remuxes of the same cut agree to well within a second, so more
# usually means a truncated download, a different cut, or a frame-rate conversion. Stricter
# than the possible-match tolerance, which only asks whether two files are the same video.
DURATION_MISMATCH_US = 2_000_000
# Files whose durations are all within this of each other share a letter in the Duration row.
# Tighter than ``DURATION_MISMATCH_US``, as the letters only show how the durations fall; so a
# file flagged against others never shares a letter with one of them.
DURATION_GROUP_US = 1_000_000


def _span(micros: int) -> str:
    """A duration difference for a sentence: ``5 s`` under a minute, else ``m:ss``."""
    seconds = round(micros / 1_000_000)
    return f"{seconds} s" if seconds < 60 else short_duration(seconds * 1_000_000)


def _duration_mismatches(
    unreviewed: list[Any], against: dict[int, list[int]], by_id: dict[int, Any]
) -> dict[int, str]:
    """For each unreviewed file whose known duration differs by more than
    ``DURATION_MISMATCH_US`` from every file it is judged against, how it differs from the
    closest one. Files without a known duration on either side are not judged."""
    out: dict[int, str] = {}
    for f in unreviewed:
        mine = f.technical.duration_us
        others = [
            (g, d) for g in against[f.id] if (d := by_id[g].technical.duration_us) is not None
        ]
        if mine is None or not others:
            continue
        other, theirs = min(others, key=lambda pair: abs(mine - pair[1]))
        difference = mine - theirs
        if abs(difference) > DURATION_MISMATCH_US:
            way = "shorter" if difference < 0 else "longer"
            out[f.id] = f"{_span(abs(difference))} {way} than #{other}"
    return out


def _numbered(groups: list[set[int]], shown: list[Any]) -> dict[int, int]:
    """For each file shown that is in one of the disjoint ``groups``, the number of its group,
    from 0 in the order the groups appear."""
    out: dict[int, int] = {}
    numbered = 0
    for f in shown:
        group = next((g for g in groups if f.id in g), None)
        if group is not None and f.id not in out:
            out.update(dict.fromkeys(group, numbered))
            numbered += 1
    return out


def _duration_groups(shown: list[Any]) -> dict[int, int]:
    """For each file shown with a known duration, the number of its group of files whose
    durations are within ``DURATION_GROUP_US`` of each other. A run of durations too long for one
    group is split at its widest gap, so that the closest ones stay together. Empty when all the
    known durations fall in one group, as there is then nothing to tell apart."""

    def split(run: list[tuple[int, int]]) -> list[set[int]]:
        if run[-1][0] - run[0][0] <= DURATION_GROUP_US:
            return [{fid for _, fid in run}]
        at = max(range(1, len(run)), key=lambda i: run[i][0] - run[i - 1][0])
        return [*split(run[:at]), *split(run[at:])]

    known = sorted((d, f.id) for f in shown if (d := f.technical.duration_us) is not None)
    groups = split(known) if known else []
    return _numbered(groups, shown) if len(groups) > 1 else {}


def _primary_mismatches(
    field: str, unreviewed: list[Any], against: dict[int, list[int]], by_id: dict[int, Any]
) -> dict[int, str]:
    """For each unreviewed file whose known primary-video ``field`` (``video_codec`` or
    ``scan_type``) differs from that of every file it is judged against, what those files have
    instead. Values are compared case-insensitively; files without a known value on either
    side are not judged."""

    def shown(f: Any) -> str | None:
        value: str | None = getattr(f.technical.primary_video, field)
        return value or None

    out: dict[int, str] = {}
    for f in unreviewed:
        mine = shown(f)
        others = [(g, v) for g in against[f.id] if (v := shown(by_id[g])) is not None]
        if mine is None or not others or any(v.lower() == mine.lower() for _, v in others):
            continue
        out[f.id] = ", ".join(f"#{g} is {v}" for g, v in others)
    return out


def _same_streams(unreviewed: list[Any], shown: list[Any]) -> dict[int, list[int]]:
    """For each unreviewed file, the other files shown whose video stream matches its own, by the
    test possible matches use (``VideoStream.same_encode``). Files without a measured stream are
    not judged."""

    def stream(f: Any) -> VideoStream | None:
        tech = f.technical
        if tech.video_stream_bytes is None:
            return None
        return VideoStream(
            tech.video_stream_bytes, tech.primary_video.video_codec, tech.duration_us
        )

    streams = {f.id: s for f in shown if (s := stream(f)) is not None}
    out: dict[int, list[int]] = {}
    for f in unreviewed:
        mine = streams.get(f.id)
        if mine is None:
            continue
        same = [g for g, theirs in streams.items() if g != f.id and mine.same_encode(theirs)]
        if same:
            out[f.id] = same
    return out


def _stream_groups(same_stream: dict[int, list[int]], shown: list[Any]) -> dict[int, int]:
    """For each file shown that is in ``same_stream`` or named there, the number of its group of
    files with the same video stream, from 0 in the order the groups appear. Durations need only
    be similar, so two files of a group may match only through a third."""
    groups: list[set[int]] = []
    for fid, others in same_stream.items():
        group = {fid, *others}
        for g in [g for g in groups if g & group]:
            group |= g
            groups.remove(g)
        groups.append(group)
    return _numbered(groups, shown)


def _check_notes(f: Any) -> list[tuple[str, str]]:
    """Why a file may have more issues than the detected ones listed, each reason with a longer
    explanation: the collector never checked it, could not run every check, or was an older one.
    Empty when every current check ran, so only then does no listed issue mean none found."""
    if f.detections_complete is None:
        return [
            (
                "Not checked",
                "The file has not been collected since the collector began checking for issues",
            )
        ]
    notes: list[tuple[str, str]] = []
    if not f.detections_complete:
        notes.append(
            (
                "Some checks didn't run",
                "Collect the file with “Re-read known files” and FFmpeg available to run them all",
            )
        )
    if browse.checked_by_older(f):
        notes.append(
            (
                "Checked by an older collector",
                "Collect the file again to run the current checks",
            )
        )
    return notes


def comparison(session: Session, video_files: list[Any]) -> dict[str, object] | None:
    """Unreviewed files beside the accepted ones, or each other, for deciding which to keep.

    ``None`` unless the video has an unreviewed file and something to compare it with: an
    accepted file, or another unreviewed one. The unreviewed files come after the accepted ones,
    best first (``browse.best_first``). Each file's highest values among those shown are
    listed in ``best``; ties mark every file that shares the value, and a value nobody else has
    to compare with is not marked. ``watch`` lists the files each unreviewed one can be watched
    beside: every other file shown. ``mismatch`` says how an unreviewed file's duration differs
    from the accepted files, or from the other unreviewed ones if none is accepted, when it
    differs from all of them, and ``duration_group`` numbers the groups of similar durations among
    the files shown, if there is more than one; ``codec_mismatch`` and ``scan_mismatch`` say what
    they have instead when its video codec or scan type matches none of theirs. ``same_stream``
    names the files shown that have the same video stream as an unreviewed one, and
    ``stream_group`` numbers the groups of files they make, accepted files included, so that each
    group can be shown alike. ``check_notes`` says of every file whose detected issues may not be
    all it has, why.
    """

    def values(f: Any) -> dict[str, int | None]:
        pv = f.technical.primary_video
        return {
            "pixels": pv.width * pv.height if pv.width and pv.height else None,
            "bitrate": f.technical.bitrate_bps,
            "size": f.fingerprint.byte_size,
        }

    by_file = {f.id: values(f) for f in video_files}
    accepted = [f for f in video_files if f.assessment in ACCEPTED_ASSESSMENTS]
    # Best first, in the order the easy-call score ranks files.
    unreviewed = sorted(
        (f for f in video_files if f.assessment == "unreviewed"),
        key=lambda f: browse.best_first(by_file[f.id]["pixels"], by_file[f.id]["bitrate"], f.id),
    )
    if not unreviewed or len(accepted) + len(unreviewed) < 2:
        return None
    shown = [*accepted, *unreviewed]
    by_file = {f.id: by_file[f.id] for f in shown}
    best: dict[int, list[str]] = {f.id: [] for f in shown}
    for key in COMPARED:
        known = [x for v in by_file.values() if (x := v[key])]
        if len(known) < 2 or len(set(known)) < 2:
            continue
        top = max(known)
        for fid, v in by_file.items():
            if v[key] == top:
                best[fid].append(key)
    # Files each unreviewed one can be watched beside in the collector (docs/DESIGN.md
    # "Comparing local copies"): the accepted ones, then the other unreviewed ones.
    watch = {f.id: [g.id for g in shown if g.id != f.id] for f in unreviewed}
    # Files its duration, codec and scan type are judged against: the accepted ones, or the
    # other unreviewed ones if none is.
    against = {f.id: [g.id for g in (accepted or unreviewed) if g.id != f.id] for f in unreviewed}
    by_id = {f.id: f for f in shown}
    same_stream = _same_streams(unreviewed, shown)
    return {
        "accepted": accepted,
        "unreviewed": unreviewed,
        "files": shown,
        "best": best,
        "watch": watch,
        "mismatch": _duration_mismatches(unreviewed, against, by_id),
        "duration_group": _duration_groups(shown),
        "codec_mismatch": _primary_mismatches("video_codec", unreviewed, against, by_id),
        "scan_mismatch": _primary_mismatches("scan_type", unreviewed, against, by_id),
        "same_stream": same_stream,
        "stream_group": _stream_groups(same_stream, shown),
        "check_notes": {f.id: _check_notes(f) for f in shown},
        "names": q.first_filenames(session, (f.id for f in shown)),
    }
