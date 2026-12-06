# Backlog

Ideas set aside for later. Not commitments; check the code before starting one, as details may
have changed.

## Tuning suggested videos

Scoring lives in `src/videx/server/matching.py`; its weights and thresholds were set on
synthetic names (`tests/matching_cases.json`). When a real filename is misranked, add the pair
or ranking there first, then adjust. Language-specific episode and part words (only English
ones are recognized) are a likely first addition.

## Possible duplicate videos page

A page listing pairs of videos that look alike (names, their files' names, durations), each
linking to the merge preview (`actions.plan_merge_videos`). Comparing all pairs grows
quadratically, so group candidates first (duration bucket, shared words) or compute on demand.

## Keep suggestion candidates in memory

Every unassigned file's page builds one `matching.Candidate` per video, normalizing every video
name and filename, then scores the file against all of them: fine for a few thousand videos.
Past that, keep the candidates in the server process and rebuild them when video names,
filenames, durations or assignments change, or index them by word so a file is scored only
against videos sharing a word with it.

## Overlap hashing with server requests

`rows.collect` reads a batch of files, then sends it, on one thread, so reading waits for the
request. Send each batch from a second thread while the next file is hashed. Keep reading on one
thread: parallel reads of large files make a hard disk seek back and forth, and BLAKE3 already
uses every core.
