# Backlog

Ideas and feedback set aside for later. Not commitments; check the code before starting one, as
details may have changed.

## Better possible-match scoring

The identify panel's suggestions come from `_score` in
`packages/server/src/videx_server/services/reads.py`. It already computes a score (best of
title/filename similarity, +0.2 for close duration; +1.0 for a provisional hash match), but
`_ranked` drops it and only the reasons are shown.

Ideas:

- Expose the score on `Suggestion` and show it in the identify table.
- Add token-based similarity (word overlap) next to `difflib`'s character ratio, so reordered
  titles and episode/part numbers compare better.
- Make duration a graded component, and penalize clearly conflicting durations rather than only
  rewarding close ones.
- Small weights for matching resolution/codec.
- One threshold on the combined score instead of per-signal 0.6/0.3 cut-offs.

Performance: every call loads all videos and filenames. Fine for one file page, too slow for
per-row use (see the unidentified-page column below). Prerequisite for the two items below.

## Possible duplicate videos page

A page listing pairs of already-identified videos that look alike (names, their files' names,
durations), each linking to the existing merge flow (`services/video_merge.py`). Comparing all
pairs grows quadratically, so group candidates first (duration bucket, shared tokens) or compute
on demand and cache. Builds on the scoring work above.

## Match column on the unidentified files page

A sortable column on the unidentified view with the number of possible matches or the best match
score. Needs suggestions for every listed file, so it depends on making scoring cheap enough, or
on storing a best score that is refreshed when files or videos change.
