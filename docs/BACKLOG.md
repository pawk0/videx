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

## Show the server's version in the collector

The collector's main window says whether the server is reachable (`check_connection` in
`ui/main_window.py`, which asks for `/server-info`) but not which version the server runs. Add a
`server_version` field to `ServerInfo` and show it in the connection tooltip and the Settings
dialog's Test connection result. `Contract` rejects unknown fields, so a collector built before
the field would treat a newer server's answer as invalid ("answering with errors"). Parse
`ServerInfo` leniently in the collector first (or make the new field optional and ship the
collector change one release ahead of the server), as docs/API.md already promises that clients
may ignore unknown response fields within v1.

## Rare ffprobe hang on Windows

While probing the cut-short ffprobe output that `FFPROBE_OUTPUT` (`-o pipe:1`, in
`inspection/__init__.py`) fixed, one ffprobe run of about 20,000 did not finish within 120 s:
a tail packet read on `windows-latest`, with conda-forge's FFmpeg 9.1 and three runs at once in
one process. The probe stopped there, so neither the run's output nor where ffprobe was stuck
was kept. Another job stopped making progress for 26 minutes, but it ran ffmpeg without a time
limit, so what hung there is unknown. Later rounds counted hangs and found none in 277,200
runs, but those ran ffmpeg, FFmpeg 6.1's ffprobe and small C programs loading 9.1's libraries,
not 9.1's ffprobe.

It may be the same race as the lost output: GIO, which that build loads through librsvg, starts
a thread at load that reads the registry, and an exit that stops while that thread held a lock
could wait forever instead of ending. That is not shown.

In the collector, `_run_ffprobe`'s 120 s limit bounds it: after two minutes the run fails as
unreadable output would (no technical metadata, a scan type sampled at the start only, or no
ffprobe checks) and the collection goes on. `-o pipe:1` does not help here, since
`subprocess.run` waits until ffprobe exits. After the limit, `subprocess.run` kills ffprobe and
then, on Windows, waits for its pipes without a limit, so a process that does not go away would
stall the collection. The timestamp-gap scan kills a run that outlives its limit with its own
`_Watchdog`.

- Find out where it hangs. With `-o pipe:1` the report is complete before ffprobe exits, so a
  complete report in the killed run's output (`TimeoutExpired.stdout`) means it hung at exit.
  Before the kill, write a minidump (`MiniDumpWriteDump` from dbghelp, or Sysinternals
  procdump) and read the threads' stacks. The probe is in commit
  `c237e81647813f1c0f3b4336cc313e3a50996e02` (`.github/flake-probe/` and
  `.github/workflows/flush-probe.yml`), no longer on any branch but readable by SHA.
- If it hangs only after a complete report, read ffprobe's output as it comes and stop waiting
  shortly after the report parses, instead of after 120 s.
- Give the wait after the kill a limit too, so an unkillable ffprobe fails one inspection
  instead of stalling the collection.
