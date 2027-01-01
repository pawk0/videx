"""Possible matches of an unidentified file, as its page offers them."""

from sqlalchemy.orm import Session

from videx_contracts.common import ACCEPTED_ASSESSMENTS
from videx_server.db.models import File
from videx_server.services import queries as q
from videx_server.services import reads
from videx_server.services.matching import IndexCache

MATCH_REASONS = {
    "title_similarity": "similar to the video title",
    "filename_similarity": "similar to a known filename",
    "video_stream_match": "same video stream size",
    "duration_match": "same duration",
    "duration_similarity": "similar duration",
    "duration_mismatch": "very different duration",
    "partial_hash_match": "same hash as the provisional record",
    "size_match": "same size as the provisional record",
    "fingerprint_conflict": "different hash or size than the provisional record",
}


def suggested_matches(session: Session, indexes: IndexCache, file: File) -> list[dict[str, object]]:
    """The suggested videos and provisional records, best first, each with the files to watch
    it beside and the decisions offered."""
    matches: list[dict[str, object]] = []
    suggestions = reads.suggest_for_file(session, indexes, file)
    suggested_videos = [x.id for x in suggestions if x.kind == "video"]
    suggested_files = [x.id for x in suggestions if x.kind != "video"]
    video_names = q.video_names(session, suggested_videos)
    counts = q.file_counts(session, suggested_videos)
    not_wanted = q.not_wanted_videos(session, suggested_videos)
    # The decisions offered beside Assign: replace an accepted file, or, when there is
    # none, keep this one and reject the unreviewed ones it was watched beside.
    reviewable = q.files_with_assessments(
        session, suggested_videos, [*ACCEPTED_ASSESSMENTS, "unreviewed"]
    )
    file_names = q.first_filenames(session, suggested_files)
    for suggestion in suggestions:
        if suggestion.kind == "video":
            ref, label = f"v{suggestion.id}", video_names[suggestion.id]
            count = counts[suggestion.id]
            extra = f"{count} file{'s' if count != 1 else ''}"
        else:
            ref, label = f"#{suggestion.id}", file_names[suggestion.id]
            extra = "provisional record"
        files_there = reviewable.get(suggestion.id, []) if suggestion.kind == "video" else []
        accepted = [i for i, a, _ in files_there if a in ACCEPTED_ASSESSMENTS]
        unreviewed = [(i, r) for i, a, r in files_there if a == "unreviewed"]
        matches.append(
            {
                "kind": suggestion.kind,
                "id": suggestion.id,
                "ref": ref,
                "label": label,
                "extra": extra,
                "not_wanted": suggestion.kind == "video" and suggestion.id in not_wanted,
                "score": round(suggestion.score * 100),
                # Files to watch this one beside in the collector (docs/DESIGN.md
                # "Comparing local copies"): the video's accepted ones, or its
                # unreviewed ones. Rejected and superseded files are often deleted, so
                # they are never offered.
                "watch": accepted or [i for i, _ in unreviewed],
                "accepted": accepted,
                "unreviewed": [f"{i}:{r}" for i, r in unreviewed],
                "conflict": "fingerprint_conflict" in suggestion.reasons,
                "reasons": [MATCH_REASONS.get(x, x) for x in suggestion.reasons],
            }
        )
    return matches
