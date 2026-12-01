# Backlog

Ideas and feedback set aside for later. Not commitments; check the code before starting one, as
details may have changed.

## Tuning possible-match scoring

Scoring lives in `packages/server/src/videx_server/services/matching.py`; its weights and
thresholds were set on synthetic names (`fixtures/filenames/matching.json`). When a real
filename is misranked, add the pair or ranking there first, then adjust. Language-specific
episode/part words (only English ones are recognized) are a likely first addition.

## Possible duplicate videos page

A page listing pairs of already-identified videos that look alike (names, their files' names,
durations), each linking to the existing merge flow (`services/video_merge.py`). Comparing all
pairs grows quadratically, so group candidates first (duration bucket, shared tokens) or compute
on demand and cache. `matching.Index` already keeps a word index that finds the videos sharing
a word with a given name.

## Match column on the unidentified files page

A sortable column on the unidentified view with the number of possible matches or the best match
score. Load one `matching.Index` per page and call `suggest` for each listed file (a few
milliseconds per file on a 5,000-video synthetic catalog); store a refreshed best score only if
that proves too slow.

## Keep the match index in memory

Every identification request (one per collected file) rebuilds `matching.Index` by loading and
normalizing every video name and filename; scoring itself takes a few milliseconds. On a
synthetic 5,000-video catalog that is about 0.2 s per file (0.05 s at 1,000 videos), which
dominates re-collecting files already in the collector's hash cache.

Keep the built index in the server process and rebuild it only when data that affects matching
changed: video names, filenames, durations and technical metadata of assigned files, video
assignments, and provisional records. Saving a new unassigned complete file does not affect it,
so ordinary collection would not force a rebuild per file. Options: a cheap catalog fingerprint
query (counts and revision sums of the relevant rows, if every relevant change bumps a
revision) or invalidation from the write services. Multiple server workers would each keep
their own copy.
