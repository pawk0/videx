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

Every page that shows possible matches (an unassigned file's page in the browser) rebuilds
`matching.Index` by loading and normalizing every video name and filename; scoring one file
then takes a few milliseconds. On a synthetic 5,000-video catalog that is about 0.2 s per build
(0.05 s at 1,000 videos). API identification no longer scores possible matches, so the
collector never builds it.

Keep the built index in the server process and rebuild it only when data that affects matching
changed: video names, filenames, durations and technical metadata of assigned files, video
assignments, and provisional records. Saving a new unassigned complete file does not affect it,
so ordinary collection would not force a rebuild. Options: a cheap catalog fingerprint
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

## Index files by hash prefix

Three queries look files up by hash prefix: `renames.min_unique_prefix` (every rename preview
and rename check), `reads.files_with_prefix` (identity hints), and the file picker
(`services/pick.py`). No index starts with `full_hash`, so each one reads the whole `files`
table. `uq_files_fingerprint` is on `(hash_algorithm, full_hash, byte_size)` and cannot serve a
range on `full_hash` alone. Server work for one rename preview is about 1.3 ms with 5,000 files
and 4.4 ms with 50,000, almost all of it that scan. This only matters for large catalogs.

Add `Index("ix_files_full_hash", "full_hash")` to `File` and a migration that creates it.
The first two queries already use a `>= prefix AND < prefix + "g"` range. The picker uses
`startswith`, which becomes a `LIKE` that SQLite will not run on the index (`LIKE` ignores case),
so change it to the same range too. Check each query with `EXPLAIN QUERY PLAN`: it should say
`SEARCH files USING INDEX ix_files_full_hash` and no longer `SCAN files`.

## More detected-issue checks

Candidates left out of the initial [detected issues](DESIGN.md#detected-issues). Each new check
raises the detector version.

- Sampled FFmpeg filters, a few seconds per file: `cropdetect` for black bars baked into the
  picture, `idet` for telecine or a poor deinterlace (it could also replace the frame-flag scan
  type fallback), and `freezedetect` for frozen frames. `blackdetect` and `silencedetect` find
  black or silent stretches that are often intentional, so they are weak signals.
- Decode only the keyframes of the whole file (`ffprobe -skip_frame nokey -show_entries
  frame=interlaced_frame`) alongside the timestamp-gap scan, which already reads every byte, so
  a short interlaced stretch between the five scan-type sample points (an advert in a long
  recording) is found too. It adds decoding to the full read, likely a minute or more of CPU
  for a long 4K file, and runs only when the file is read, after the inspection has set the
  scan type, so it can only add a detected issue unless the timeline is allowed to change
  technical metadata.
- Compare every audio and video stream in `audio_video_length_mismatch`, not only the primary
  video stream with the longest audio stream, so a second audio track cut short is found.
- Decoding the whole file (`ffmpeg -v error -f null`) is the only reliable way to find corrupt
  data, but it takes many times longer than hashing. Offer it only on request. At `-v error` it
  does not report MPEG-TS continuity breaks (ffmpeg 6.1), so it does not replace
  `continuity_breaks`.
- Low bits per pixel (bitrate divided by width × height × frame rate). The threshold depends on
  codec and resolution, and audio dominates the overall bitrate of small files, so this needs
  real files to tune. It also judges quality rather than a defect.
- Variable frame rate (nominal and average rates disagree) and several eligible video streams
  (the primary stream was a guess) are worth knowing but are not defects.
- An extension that does not match the container depends on the filename, not the bytes, so it
  cannot be a detected issue. Show it as a collector warning instead.

Upscaling, watermarks, burned-in subtitles, and compression quality are not reliably detectable;
FFmpeg's `blockdetect` and `blurdetect` give too many false alarms to flag files.

## Fold the detection set into `files` before v1.0

`file_detection_sets` holds one row per file (`detector_version`, `complete`) only because the
`0002` migration added detected issues without rebuilding `files` (see
[SCHEMA.md](SCHEMA.md)). Before v1.0, consider moving those two columns onto `files`, with a
check that both are null or both are set, and keeping only `file_detections` as a separate
table. That needs a migration that rebuilds `files`, and it saves the extra query per batch of
files and the join in the `detection` filter.

## Older-collector filter when versions differ

The file list's "Checked by an older collector" filter (`_checks_condition` in
`services/browse.py`) compares each file's detector version with the server's
`DETECTOR_VERSION` (`videx_contracts.detections`). Server and collector ship together, but
between upgrading one and the other the filter is wrong. With a newer collector it misses files
checked by the previous one. With a newer server it lists files that re-reading with the
installed collector cannot update, until the collector is upgraded too.

Compare against the newer of the server's version and the highest `detector_version` stored in
`file_detection_sets`. A newer collector's first complete set, from a new or re-read file, then
raises the target; a newer server keeps listing the files, which is accurate. The collector
already warns when its checks differ from the server's (`detector_version` in `/server-info`,
shown as "Connected, checks differ").

## Separate detector versions for ffprobe checks and full-read checks

One `DETECTOR_VERSION` (`videx_contracts.detections`) covers both groups of detected-issue
checks: those found with the ffprobe inspection, which any collection can redo cheaply, and
the zero-block and timeline checks, which need a full read of the file. The collector's hash
cache already records each group's version separately (`detector_version` and
`full_read_detector_version`), but both compare against the one constant. Raising it for a
change to the ffprobe checks alone therefore marks every cached file as needing a full read,
and with "Read files with outdated checks" on (the default) the next collection reads every
known file in full.

Split the constant into one version for each group, so that only a change to the full-read
checks makes files read again. `DETECTOR_VERSION` is shared with the server, which stores it
with each file's detection set (`file_detection_sets.detector_version`), filters on it ("Checked
by an older collector") and reports it in `/server-info`. The split has to decide what the
server stores and compares: both versions, or a combined one that still rises with either. Worth
doing only if changes that touch just the ffprobe checks turn out to be common.
