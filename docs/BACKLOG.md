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

Every identification request rebuilds `matching.Index` by loading and normalizing every video
name and filename; scoring itself takes a few milliseconds. On a synthetic 5,000-video catalog
that is about 0.2 s per build (0.05 s at 1,000 videos). `/identification-batches` builds it
once per batch of up to 100 files, but a collection that alternates cached and freshly read
files sends small groups, and the browser's identification pages still build it per request.

Keep the built index in the server process and rebuild it only when data that affects matching
changed: video names, filenames, durations and technical metadata of assigned files, video
assignments, and provisional records. Saving a new unassigned complete file does not affect it,
so ordinary collection would not force a rebuild per file. Options: a cheap catalog fingerprint
query (counts and revision sums of the relevant rows, if every relevant change bumps a
revision) or invalidation from the write services. Multiple server workers would each keep
their own copy.

## Overlap hashing with server requests in the collector

`collect_batch` (`packages/collector/src/videx_collector/batch.py`) prepares files and sends
them to the server on the same thread, so a group's identify and save requests wait while
nothing is read, and the next read waits for them. Send each group from a second thread while
the next file is hashed. Keep reading on one thread: parallel reads of large files make a hard
disk seek back and forth and gain little on SSDs, and BLAKE3 already hashes each file on all
cores. Needs a shared progress counter, `Collected` events from the sender thread, and
cancellation that stops both.

## Parallel requests for files known to the cache

With batch routes, a run of cached files costs two requests per 100 files, so this matters only
for a high-latency server or one without batch routes (the client then falls back to one
request per file). Send several groups at once from a small pool (each worker with its own
`VidexClient`), keeping files that must be read on a single reader. Parallel saves contend for
SQLite's write lock on the server (`server_busy` after 5 s), so keep the pool small.

## Look up each cached file once per collection

`CollectJob.bytes_to_read()` looks up every file in the hash cache to size the progress bar,
and `collecting.prepare` looks it up again: two `stat` calls and two SQLite queries per file
where one would do. Pass the first lookup through, rechecking the snapshot before trusting it.
