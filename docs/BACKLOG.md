# Backlog

Ideas and feedback set aside for later. Not commitments; check the code before starting one, as
details may have changed.

## Tuning possible-match scoring

Scoring lives in `packages/server/src/videx_server/services/matching.py`; its weights and
thresholds were set on synthetic names (`fixtures/filenames/matching.json`). When a real
filename is misranked, add the pair or ranking there first, then adjust. Language-specific
episode/part words and month names (only English ones are recognized) are a likely first addition.

## Update the possible-match index instead of reloading it

`matching.IndexCache` keeps the index until the catalog changes, so Skip in the Unidentified queue
is fast, but assigning a file changes the catalog and the next page loads all of it again: about
95 ms against 20 ms on a generated catalog of 5,000 videos, and more on a slower server. Replacing
only the changed videos and provisional records would save most of that.

- The latest receipt says that something changed, not what. Either find the changed records, for
  example by their revisions, or have the services that change them say so.
- The word index, the stream sizes and the word weights must change along with a record, also when
  it is deleted or merged. A test should compare the updated index with a newly loaded one.
- Pages may be scoring files against the index while it is updated.

## Possible duplicate videos page

A page listing pairs of already-identified videos that look alike (names, their files' names,
durations, video stream sizes), each linking to the existing merge flow
(`services/video_merge.py`). Comparing all pairs grows quadratically, so group candidates first
or compute on demand and cache. `matching.Index` already finds the videos that share a word with
a given name or have a video stream of a given size. Two videos with files of the same video
stream are the strongest candidates and the cheapest to find, so they could come first.

## More detected-issue checks

Candidates not among the [detected issues](DESIGN.md#detected-issues) yet. Each new check raises
the version of its group: the probe version for a check found with media inspection, the read
version for one that needs a full read (`videx_contracts.detections`). A new code also needs a
[migration](SCHEMA.md#file_detections). Downloads that are too short but consistent are tracked in
[issue #62](https://github.com/pawk0/videx/issues/62).

- Sampled FFmpeg filters, a few seconds per file: `cropdetect` for black bars baked into the
  picture, `idet` for telecine or a poor deinterlace (it could also replace the frame-flag scan
  type fallback), and `freezedetect` for frozen frames. `blackdetect` and `silencedetect` find
  black or silent stretches that are often intentional, so they are weak signals.
- Decode only the keyframes of the whole file (`ffprobe -skip_frame nokey -show_entries
  frame=interlaced_frame`) alongside hashing and the packet scan, which already read every byte,
  so a short interlaced stretch between the five scan-type sample points (an advert in a long
  recording) is found too. It adds decoding to the full read, likely a minute or more of CPU
  for a long 4K file, and runs only when the file is read, after the inspection has set the
  scan type, so it can only add a detected issue unless the timeline is allowed to change
  technical metadata.
- Decoding the whole file (`ffmpeg -v error -f null`) is the only reliable way to find corrupt
  data, but it takes many times longer than hashing. Offer it only on request. At `-v error` it
  does not report MPEG-TS continuity breaks (ffmpeg 6.1), so it does not replace
  `continuity_breaks`.

Upscaling, watermarks, burned-in subtitles, and compression quality are not reliably detectable;
FFmpeg's `blockdetect` and `blurdetect` give too many false alarms to flag files.

## Fold one-row-per-file tables into `files` before v1.0

Three tables hold at most one row per file only because adding their columns to `files` would have
needed a migration that rebuilds it (see [SCHEMA.md](SCHEMA.md)): `file_detection_sets`
(`probe_version`, `probe_complete`, `read_version`, `read_complete`), `file_video_streams`
(`byte_size`) and `file_additions` (`added_at`, `estimated`). Before v1.0, consider one migration
that rebuilds `files` with all seven columns, nullable and with the same checks (each group's two
and the date's two null together, a positive stream size), and keeps only `file_detections` as a
separate table. It saves a join whenever files are loaded, an extra query per batch of files, and
the subquery in the `checks` filter.

## Look up each file in the hash cache once per collection

Collecting looks up every file in the hash cache twice, each time checking the file on disk:
`CollectJob.bytes_to_read` for the whole batch up front, to know how much will be read, and
`prepare` at the file's turn. With the check at the end of `prepare`, an unchanged file takes
three, each of which can be a round trip on a network drive. One snapshot could serve the size
and the lookup, and `prepare` could take both from the planning, which leaves two checks and one
cache query per file.

- A file's turn can come hours after the planning. When it changed meanwhile, `prepare` must look
  it up again and carry on, as it does now, not fail it with "The file changed during
  collection". This needs a test.
- A file to read still needs a new snapshot just before its inspection.
- Keep the check at the end of `prepare`.
- A folder listing cannot replace the planning check: on Windows it lacks the file ID that the
  cache's key uses, and its size and modification time can be out of date.
