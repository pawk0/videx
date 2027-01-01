# Videx — high-level design

Status: agreed high-level design. Details it leaves open are specified alongside the code, as listed in [API contracts section 12](API.md#12-follow-on-specifications).

Last updated: 2026-12-22

## Purpose

Videx is a personal video catalog inspired by AniDB's file-identification workflow. It records which video a file represents, its technical properties, where it was found, and whether it is worth keeping. Records remain useful after the corresponding files have been deleted.

The catalog primarily contains independent videos. Related parts can be named as separate videos and referenced as components of a combined video, without a group or series/season/episode hierarchy.

This document records the agreed intended behavior, not an implementation or a finalized database schema. Hosting, configuration, and operational validation are covered in [deployment notes](DEPLOYMENT.md).

The agreed tables, constraints, and transaction rules are in the [database schema](SCHEMA.md).

The agreed endpoints, payloads, errors, retry behavior, and preview/confirmation flows are in the [API contracts](API.md).

## Glossary

| Term                | Meaning in Videx                                                                                                                                                                                                                                                          |
|---------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Video               | A logical piece of content, independent of its encoding, filename, or storage location. It may have multiple files or none yet.                                                                                                                                           |
| File                | A particular byte-level version of content, represented by a catalog record. Byte-identical copies share one file record; a re-encode or remux is a different file. A record is provisional while its full hash or byte size is missing; video assignment is independent. |
| Local copy          | A physical instance of a file on disk. Multiple local copies can correspond to one catalog file. Videx does not track their locations or continued existence.                                                                                                             |
| Filename            | The name of a local copy, including its extension but excluding folders. One catalog file can have many encountered filenames.                                                                                                                                            |
| Fingerprint         | The full hash and its algorithm, accompanied by byte size for exact file identification. It identifies bytes, not the logical video.                                                                                                                                      |
| Identity tag        | The compact filename marker, such as `[vx-v42-3fa9c1d2]`, referring to a video assignment and a hash prefix. It is a lookup hint, not a full fingerprint.                                                                                                                 |
| Origin              | A link or website name recording where a file was obtained or content was found. It is distinct from a parent file.                                                                                                                                                       |
| Parent file         | An exact input file used to derive another file, linked manually. A derived file can have multiple parents.                                                                                                                                                               |
| Derivation          | Producing a new file from existing input files, for example by re-encoding, extracting a clip, or combining content. Videx records this work and any known exact inputs; the work happens outside Videx.                                                                  |
| Derivation type     | One classification on the output file describing how it was produced: re-encode, remux, clip extraction, assembly, or other / unknown. It determines the allowed number of known parents.                                                                                 |
| Assembly            | A derivation operation that combines parts or excerpts into one output file. Known exact input files are recorded as parents.                                                                                                                                             |
| Compilation         | A video combining multiple pieces of content. It has its own video record and may list component videos in playback order. It can be downloaded or assembled by the user; identifying its components does not establish its exact input files.                            |
| Clip / source video | A clip is a video representing an excerpt, possibly cropped. Its optional source video identifies the content it came from without claiming an exact parent file.                                                                                                         |
| Detected issue      | A defect the collector finds in a file's bytes during collection, such as zero-filled data left by an unfinished download, stored as a code on the file record. Separate from the user's free-text flaws; the user can dismiss one but not edit it.                       |

Use **file record** when emphasizing the database entry and **local copy** when discussing operations on disk. Use **origin**, **parent file**, or **source video** rather than the ambiguous word “source” when the distinction matters.

## Application structure

- **Local desktop collector and renamer:** implemented in Python using PySide6 with Qt Widgets. Runs on the same computer as the selected files. Reads metadata, computes hashes, communicates with the server, presents results and rename previews, and performs approved renames locally.
- **Browser-based catalog:** uses server-rendered Jinja templates with HTMX for interactive updates. Provides browsing, manual entry, editing, review, and lists of videos or files needing attention.
- **Server:** uses FastAPI and SQLite. The server and database may run on another computer; the database is managed by the server rather than shared directly with collectors.

Use SQLAlchemy directly for database models, relationships, and queries, with Alembic for versioned schema migrations. Define API requests and responses separately using Pydantic; shared API contracts must not require the collector to import database models. Application services coordinate business rules and transactions for browser and collector operations.

A server connection is required for collector operations. An offline queue is not part of the initial design.

The collector sends metadata and filenames, not video contents or folder paths. Local paths are used temporarily to operate on selected files and are not retained in the catalog.

Communication between the collector and server is part of the initial scope. An API for external services and third-party integrations remains out of scope.

### Access and credentials

The application supports direct and reverse-proxied connections without requiring a particular domain. See [deployment notes](DEPLOYMENT.md) for the intended hosting setup and configuration.

- The server's listening port and API key are configurable. The API key must be at least 32 characters.
- The collector accepts a configurable server base URL using either a domain or an IP address with a port, including the connection scheme (HTTP or HTTPS).
- Use simple API-key authentication for collector-to-server requests. No multi-user account system is required.
- Enter the server URL and API key in collector settings. Save the key using the operating system's credential store.
- The browser catalog has a sign-in page accepting the same API key, then uses a browser session. No separate username or password is required.
- After sign-in, the browser retains a random session token rather than the API key. Sessions are stored server-side and expire seven days after sign-in, without sliding renewal. Logout revokes the session immediately, and changing the configured API key invalidates existing sessions. Protect browser state-changing requests against cross-site request forgery, including sign-in and logout. These sessions do not replace collector API-key authentication.

Do not assume a usable credential store is available on every installation. If none is available, allow the user to enter the API key for the current collector session only. Keep it in memory without saving it to disk or falling back to a plain-text file; it must be entered again after the collector closes. Clearly indicate when the key is not being saved.

### Atomicity and connection failures

Collection uses per-file atomicity: a file's metadata, hash, encountered filename, and submitted origin are saved together. Either all submitted changes for that file are saved or none are. Files sent to the server together share one database transaction, but each is still saved or refused on its own: neither a refused file, for example one that needs review, nor a fault affecting one file prevents saving the others ([API contracts section 6](API.md#6-collection-metadata-review-and-provisional-completion)). Previously completed files remain saved when a later file fails.

A failed or uncertain save can be retried without creating duplicate records or associations. A connection timeout can mean that the server committed the save but its response was lost; do not assume that a timeout proves no changes occurred.

For retryable mutations, retain compact server-side operation receipts indefinitely in the initial version, committed atomically with the changes. Receipts record operation identity, a request digest, and a minimal result, not paths, full requests, or encounter timestamps. Keep them after catalog-record deletion so an old retry acknowledges the original operation without recreating deleted data. Gradual receipt-storage growth is accepted; any future expiry policy must define how expired retries are rejected.

An explicit action that deliberately affects several files, such as Replace with, remains one atomic database transaction covering all its status changes, including any eligible parent. Per-file collection does not split those actions into separate updates.

Local renames and remote catalog updates are separate operations and cannot share that database transaction. Use a simple per-file sequence for normal renames and filename restoration:

1. Rename one local copy after the approved preview.
2. Report the result and record the successful rename using the retention rules under [Origins and filenames](#origins-and-filenames).
3. Proceed to the next file only after the server confirms recording the result.

If the local rename succeeds but reporting fails, stop the batch and display that the rename succeeded locally but its catalog update is pending. Retain the pending result in memory and allow reporting to be retried while the collector stays open, without renaming the file again or duplicating the history event. Do not automatically undo successful renames because reporting failed. A failure of the local rename itself must not be recorded as a successful rename.

No server-side prepared-rename records or persistent local recovery queue are required. A crash can therefore leave a successful rename missing from catalog history. Selecting the file again recovers its identity and current filename, but may not reconstruct the lost rename event. This limitation is accepted for the initial version; persistent offline collection stays out of scope.

### Preview validity

Replacement, keep-encode, file-merge, video-merge, provisional-completion, reviewed-collection, fingerprint-correction, normal-rename, and filename-restoration previews use server-signed tokens identifying exactly the reviewed operation. Previews expire 30 minutes after issuance. Before starting an operation, recheck the relevant catalog state; a change or expiry requires a refreshed preview and explicit confirmation. A long rename batch pauses before the next local rename if its preview has expired, leaving completed renames intact.

Preview expiry never prevents an authenticated retry from acknowledging an already-completed operation, or prevents reporting a local rename that already succeeded. A successful rename report records completed work rather than authorizing another rename; do not repeat or undo the local rename because its preview expired.

### Backups and restoration

Videx relies on external infrastructure backups, with scheduling and retention managed outside the application. The intended backup setup and required deployment validation are described in [deployment notes](DEPLOYMENT.md#backup-and-restore-validation).

Restoring the server does not undo local file renames performed by collectors. A restored catalog may lack records or rename history created after the backup. Selecting local copies again can recover their fingerprints and encountered filenames, but cannot reconstruct all lost descriptions or relationships.

All application-level backup features are deferred, including a dedicated backup command, browser download button, built-in scheduler, and automatic pre-upgrade database backups.

## Scope and boundaries

- Personal use, without public contributions or moderation.
- Video information is entered manually, either ahead of time or while identifying a file.
- Only explicitly selected files or folders are examined. Subfolders are included only when the user enables that option. No background folder watching or automatic library discovery. The one exception is a request from the catalog to compare or play files, which lists the collector's configured library folders on demand without reading any file (see [Comparing local copies](#comparing-local-copies) and [Playing a local copy](#playing-a-local-copy)).
- No persistent file paths, disk inventory, or flag recording whether a local copy still exists, in the catalog or on the collector's computer. The collector's library-folder setting names where to search; it is not a record of files.
- Deleting a file from disk does not remove its catalog record.
- Encoding and downloading happen outside Videx. Videx records their results and relationships.
- Automatic metadata imports and external integrations are deferred.

## Catalog concepts

### Video

A **Video** represents one piece of content. Its descriptive information consists of a required name and optional notes. There are no separate subtitle, group, or part-number fields. Descriptive subtitles or part numbers can be included in the name when useful. Clip/source and ordered component relationships remain supported and are optional.

Videos may exist without any files. In particular, a known source of a clip can have a minimal placeholder video record, with more information added later.

Each file can be saved before identification and assigned to one video later. Combined parts and compilations have their own video records, as described below.

#### Videos not wanted

A video can be marked as **not wanted** when the user has decided against it and wants no copy of it, for example after watching it. This is a decision about the content, while rejecting a file is one about a version: a video whose files are all rejected may still be waiting for a better copy, and only the mark tells the two apart. The video's page sets and removes the mark with one button.

- The mark changes nothing else. The files keep their assessments, and rejecting them, so that the collector can [remove them from disk](#removing-rejected-files), stays a separate decision; the video's page says how many are not rejected.
- The overview leaves videos not wanted out of its counts of videos without an accepted file and of clips without a known source. Videos with files to compare still include them, since each unreviewed file needs a decision either way.
- The mark is shown beside the video's name on its own page, in the video list, in search results and record pickers, on the pages of its files, and among an unidentified file's possible matches, so a release downloaded again is recognized as one not wanted. The video list can be filtered by it.
- There is no separate field for the reason; it can be written in the video's notes.

#### Merging duplicate videos

When two video records turn out to describe the same content, for example "Video Title" and "Video Title (2024)" created by mistake, the user can explicitly merge the duplicate into a surviving video instead of unlinking and relinking everything by hand. Videx never suggests or performs a video merge automatically.

- The merge moves every file assigned to the duplicate, every clip whose source video is the duplicate, and every component entry referencing the duplicate to the survivor, then deletes the duplicate. Its video number is never reused.
- The survivor keeps its name. Its empty notes, unknown clip classification, missing source video, and empty component list are filled from the duplicate, and it is [not wanted](#videos-not-wanted) after the merge if either video was. When both videos have different values, the merge is blocked until the user edits one so they agree; nothing is discarded silently. Identical values merge without conflict.
- A link between the two videos (one is the other's source or component) would become a self-link, so it blocks the merge until removed explicitly. The final video graph must remain acyclic.
- Preview every moved reference and the survivor's resulting values before confirmation. The merge is one database transaction; cancellation or failed validation leaves both videos unchanged.
- Moved files may carry identity tags naming the removed video. They become stale lookup hints and are updated by the next normal rename.

### File and fingerprint

A **File** represents a particular byte-level version of a video. Different encodes or remuxes are separate files under the same video. A byte-identical download from another source reuses the existing file record.

Use **BLAKE3 with a full 256-bit digest**, computed over the entire file, including container metadata. BLAKE3 is chosen for efficient hashing of large files without compatibility constraints. Start with this one algorithm while retaining its name with every hash. Reference: [BLAKE3 documentation](https://github.com/BLAKE3-team/BLAKE3).

A complete fingerprint consists of the hash algorithm, full hash, and byte size; exact file matching uses all three. A record missing either hash or size remains provisional and cannot establish an exact match or receive a hash-based identity tag. Video assignment and assessment are independent of fingerprint completeness. [Identity tags](#identity-tags) contain only lookup hints, not authoritative fingerprints.

File information includes size, duration, container, video codec, width, height, scan type, overall file bitrate, video stream size, notes, flaws, the user's assessment, and [detected issues](#detected-issues). Automatically collected files require a complete fingerprint and encountered filename. Other technical metadata is optional and stored when available; unknown values remain empty. Manual entries may be incomplete as described in the [identification workflow](#identification-workflow). Do not store structured audio or subtitle tracks or their metadata. Relevant observations can be recorded in notes or flaws; some, such as a missing audio track, the collector records itself as [detected issues](#detected-issues).

Select one primary video stream automatically for video metadata and filename tags. Exclude cover-art and attached-picture streams. Among the remaining video streams, choose the stream marked as default; if several are marked default, choose the first in container stream order. If none is marked default, choose the first remaining video stream in that order. Codec, width, height, and scan type must all describe that same stream, rather than mixing properties from different streams. If no eligible stream is available, leave those fields empty and warn; fingerprint collection can still succeed. A stream-selection interface and a full track inventory are outside the initial scope.

Store only width and height for dimensions, as positive whole-pixel integers; do not retain separate encoded dimensions, pixel aspect ratio, or rotation fields. Width and height describe the final displayed orientation and proportions. During inspection, apply pixel aspect ratio and rotation from the selected stream before producing width and height; those inputs remain temporary. Round final dimensions once to the nearest whole pixel, with exact halves rounded up, without rounding intermediate calculations. Manual dimension input must be positive integers. If the resulting dimensions cannot be determined reliably or round to a nonpositive value, leave both empty and use the existing uncertain-tag rules. Record scan type as progressive or interlaced when established; leave it empty when unknown or indeterminate. The collector takes it from the stream's declared field order, checked against the interlaced flags of frames decoded at five points spread over the file (only the start when the duration is unknown or the file cannot be seeked in), since a container's field-order flag can be wrong. When the stream declares none, the frames decide and must all agree. A declared progressive stream with any interlaced frame, or a declared interlaced one whose frames are all progressive, is indeterminate and gets a warning; an interlaced stream may code some frames whole, so a mix leaves it interlaced. When no frames can be judged, the declared field order stands. Unknown values must not be silently treated as progressive. Bitrate describes the overall file, including all streams and container overhead, rather than only the selected video stream.

Duration is stored as nonnegative integer microseconds and displayed in a readable time format. Unknown duration remains empty; storage precision does not imply equivalent measurement accuracy.

### Detected issues

While collecting, the collector checks each file's bytes for defects that need no judgment, such as an unfinished download, and records what it finds on the file record as **detected issues**. They are kept apart from [flaws](#assessment-and-replacement): flaws are the user's free text and the collector never writes them, while detected issues belong to the collector and the user's only change to one is dismissing it.

- **Facts about the bytes.** A detected issue depends only on the file's bytes and the checks that ran, never on its filename, location, or catalog record. Byte-identical copies give the same result, and a derived file never inherits its parent's detected issues.
- **Codes, not sentences.** Each detected issue has a stable code from a fixed list, with the few numbers behind it, such as where zero-filled data starts. The catalog turns codes into sentences, and file lists can be filtered by code. The collector and the server share the list, so a new check needs both updated together.
- **One set per file, versioned by group of checks.** The checks fall in two groups, as the table below shows: the *probe* checks, which run with media inspection and so with every collection, and the *read* checks, which need the whole file read and so run only when it is (not when the fingerprint comes from the hash cache). Each group has its own version, raised whenever a change to its checks could give a different result for the same bytes (or, for the read checks, to have known files read again for the video stream size), so a change to the probe checks alone never makes the collector read known files again. Each collection sends every issue it found, with the version of each group that ran and whether every check of it ran. A group does not run when media inspection is unavailable or fails for a reason other than invalid data in the file (probe), or when the file is not read (read); a check within a group can be skipped because the file's format hides what it looks for, and the group's run is then incomplete. The catalog keeps one set per file, with the last run of each group, and replaces each group on its own, with that group's codes, deciding from its version and completeness alone, without review:
  - a group that never ran takes any run;
  - a complete run is replaced only by a complete run from a newer version;
  - an incomplete run is replaced by any complete run, or by an incomplete run from a newer version;
  - any other incoming run is ignored, and a group the collection did not run keeps its run and codes.

  A complete result is therefore never lost to a partial one, a newer collector's results replace an older one's, and a collection that skipped one group leaves that group's issues as they were. The set is complete when both groups ran every check.
- **Never in the way.** Detected issues never require conflict review, block a save, or change assessments, notes, flaws, or relationships. A save refused for another reason stores none of its detected issues.
- **Dismissal.** The user can dismiss a detected issue that is expected, such as missing audio in a silent recording, so it is no longer flagged. The dismissal lasts while later runs of its group keep reporting that code for the file; a run without the code removes it, dismissal included.
- **Display.** Detected issues that are not dismissed are shown on the file page, beside flaws in file lists including the needs-upgrade list, and in the [Compare panel](#comparing-local-copies), always in the order of the table below, likeliest to mean a broken download first. The file page and the Compare panel also note when a file was never checked, when some checks did not run, and when an older collector ran either group of checks. **Copy to flaws** adds an issue's sentence to the file's flaws for the user to edit; the detected issue stays.
- **Only from collection.** Manual entry and metadata edits cannot add, change, or remove detected issues, so a provisional record has none until a collection completes it. Correcting a fingerprint describes the same bytes and keeps them.

The checks:

| Code | Detected when | Runs during | Group |
|---|---|---|---|
| `unreadable` | FFmpeg cannot open the file because its data is invalid, such as an MP4 cut off before the index at its end. The other probe checks cannot run then, so the run is incomplete, and any complete run replaces it. | Media inspection | Probe |
| `zero_filled_blocks` | At least one 1 MiB block of the file, at a 1 MiB-aligned offset, is entirely zero bytes, as left by a download client that reserves the full size before the data arrives. Padding the container itself declares, such as room a muxer reserved for an index (`free` and `skip` boxes, Matroska `Void` elements), does not count. | Hashing (a full read) | Read |
| `truncated` | The file is shorter than its container declares (the boxes of an MP4 or MOV that hold the media or its index, or the Matroska or WebM segment, run past its end), or the last packet of the primary video stream ends more than 2 seconds before the length declared for that stream, or for the whole file when the stream has none of its own. A cut ends every stream, so audio or subtitles that still start within 2 seconds of the end of the file's declared duration rule the second out: the video is then only shorter. The end is looked for in the last minute of the file's duration; when that holds no packet of any stream, the video ends before it. A live recording may declare neither. | Media inspection | Probe |
| `timestamp_gaps` | The timestamps of an audio or video stream jump forward by more than 1 second and more than 10 times the stream's usual step between packets, as where a downloader skipped HLS or DASH segments that failed. The file still declares its full duration, so `truncated` cannot see such a gap. The sentence notes when only some streams jump (possibly a dropout at the source) or when timestamps also jump backwards (possibly spliced-in ads). Fragmented MP4 without per-fragment start times closes up over a lost fragment, so the check cannot run there. Nor can it see a jump that a remux closed up, as FFmpeg does with one of more than 10 seconds when it remuxes MPEG-TS. | A scan of every packet (a full read) | Read |
| `missing_fragments` | A fragmented MP4, as joined from DASH fragments, skips fragment sequence numbers: each fragment carries its number, so a fragment a downloader skipped leaves a hole even where the timestamps close up over it. Numbering that skips while the timestamps run on may be the packager's, so a hole is reported only with a timestamp gap, when the fragments have no start times, or when the timestamp scan failed. Where the fragments have no start times, a clean numbering stands in for the timestamp check. Numbering can start anywhere, so a missing first fragment is not seen. | A walk of the file's boxes, with the packet scan | Read |
| `continuity_breaks` | An MPEG-TS file, as joined from HLS segments, has a break in the continuity counter that every transport-stream packet carries, as where a downloader skipped segments. Some packagers restart the counters in every segment, so breaks are reported under the same rule as fragment numbers: with a timestamp gap, or when the timestamp scan failed (it reads the same ffprobe run, so breaks logged before a failure still count). | The packet scan, at debug level for MPEG-TS | Read |
| `repeated_video` | A piece of the primary video stream is stored twice in a row, byte for byte, as where a downloader wrote an HLS segment twice, or part of one and then all of it. The video's bytes survive a remux, so this shows in a remuxed file too, whose timestamps run on over the copy. A picture standing still can encode to the same few packets again and again, so a piece counts only when its packets vary in size as moving pictures do, or when the timestamps repeat with it, as in joined MPEG-TS segments. Fewer than 10 repeated frames, and video shown again later, such as an advert, do not count. | The packet scan, over a hash of each packet | Read |
| `audio_missing` | The file has no audio stream. | Media inspection | Probe |
| `audio_video_length_mismatch` | The last packet of an audio stream and the last packet of the primary video stream end more than 2 seconds apart, or only one of them reaches the last minute. Every audio stream is compared, so a second audio track cut short is found; the sentence names the track that ends furthest from the video. A commentary or dub that ends early on purpose can be dismissed. | Media inspection | Probe |
| `mixed_interlacing` | The primary video stream declares no field order, and the frames sampled for its scan type are a mix of interlaced and progressive. | Media inspection | Probe |

The 2-second limits match the Compare panel's [duration check](#comparing-local-copies): encodes and remuxes of the same cut agree to well within a second. The packet scan for `timestamp_gaps` reads the whole file, so it runs only when the file is read (and the box walk for `missing_fragments` with it), like the zero-block check. It runs while the file is hashed, so that the disk is read once for both, and collection progress counts it as half of each file read. A scan that stops well before the declared duration with much of the file unread has failed, even when FFmpeg reports success; MPEG-TS is read on past damaged stretches. A check that failed is tried again rather than remembered: the probe checks on the next collection, the read checks when the user chooses **Read again**. Exact field mappings are specified with the checks' implementation. A check that depends on the filename, such as an extension that does not match the container, cannot be a detected issue; the collector shows that one as a warning on the collected file instead, and saves nothing about it.

### Origins and filenames

An origin has one of three kinds: website name, web URL, or magnet link, with a required name or full link as its value. Origins are recorded on files only; videos have no origins. Each file association may have an optional readable label (such as a website or release name), optional notes, and the date it was added. Share the exact origin kind/value while keeping labels, notes, and added dates specific to each association; editing one association must not silently change others. Allow multiple origins for the same file, including a release-page URL and a magnet link as separate origins. This supports recognizing releases already checked, including rejected ones obtained elsewhere. Do not track origin availability or availability dates, and do not check links automatically.

Reuse an existing origin association when the same file is submitted with the same kind and exact value after trimming surrounding whitespace. Comparison is case-sensitive, including website names. Preserve full web URLs and magnet links, including parameter order, casing, query parameters, and trailing slashes. Do not infer that different links represent the same download or torrent; torrent-aware deduplication is outside the initial scope. An origin never establishes the byte-level identity of an individual file. Correcting a value changes only the selected association, with explicit resolution if that file already has the destination origin.

Keep the filenames encountered at each origin when known. The same file can have multiple distinct filenames at one origin and different names at different origins. Associate a filename with an origin only when supplied or confirmed by the user; collecting a local copy alone does not establish where it came from.

Retain filenames without folder paths in two distinct forms:

- **Encountered filenames:** a set of distinct known names for each file, including the initial name, names observed during later collection runs or repeat downloads, manually entered names, and names before and after successful renames or restorations. Exact matches add names to the existing file record. Retention does not depend on rename eligibility, and renaming never discards earlier names. Do not record repeated encounters, encounter counts, or first/last-seen dates.
- **Rename history:** events for changes Videx actually performed, each recording the file, previous filename, new filename, and completion time. Proposed or failed renames do not create successful rename events; failures appear in collector results. Encountering an existing name again does not create an event, but a new successful rename or restoration does.

Recording and retry behavior follows [Atomicity and connection failures](#atomicity-and-connection-failures).

A shared video assignment never establishes an origin for a file.

### Origin warnings

Some origins have a recurring problem: a site known for poor encodes, a release group that burns a watermark into the picture, a source whose audio is often out of sync. An origin can carry one warning, a short text that belongs to the origin itself rather than to any file's association with it, so it is shown with every file from that origin, past and future. It is set, changed, or cleared on the origin's page; a blank warning is no warning.

- **Where it shows.** On a file's page, above the identification panel and again with its origins, so it is seen while reviewing the file; in the files table of a video's page; and in the Compare panel, in an "Origin warnings" row that appears only when a compared file has a warned origin. Each warning names its origin, a website by its name and a link or magnet by the file's label for it when there is one, and links to the origin's page. The Origins list shows each warning, finds origins by their warning's text, and can list only origins with a warning.
- **It decides nothing.** Like the [Compare panel's checks](#comparing-local-copies), a warning changes no assessment and is not copied into a file's flaws; what a file actually has is still recorded in its flaws.
- **Exact origins only.** A warning applies to the one locator it is set on. A warning on the website name `Example` does not apply to files whose origin is a link on that site, since origins of different kinds are never inferred to be the same.
- **Edits.** Saving checks that the warning is still the one the page showed; when it was changed meanwhile, the save is refused, and reloading the page shows the current warning. Origins have no revision, so this check stands in for one.

### File ancestry

A file's parent links record the exact input files used to produce it. Record one derivation type on the output file, not on each parent link. This describes work done outside Videx, not an encoding or editing feature of the application.

| Derivation type | Known parents allowed | Meaning                                                         |
|-----------------|-----------------------|-----------------------------------------------------------------|
| Re-encode       | 0–1                   | Encode an existing file into a new version of the same content. |
| Remux           | 0–1                   | Change the container or packaging without re-encoding.          |
| Clip extraction | 0–1                   | Extract an excerpt, optionally cropping or re-encoding it.      |
| Assembly        | 0–many                | Combine parts or excerpts into one output file.                 |
| Other / unknown | 0–many                | The operation does not fit the other types or is not known.     |

Zero known parents means the exact inputs are unknown or have not been linked. A file with no recorded derivation may leave the type empty; recording parent links requires a type, using other / unknown when necessary. Never infer a type or parent from technical similarity.

When operations overlap, classify by the content operation: extracting and encoding an excerpt is clip extraction; joining and encoding parts is assembly. Encoding details can be recorded in file notes. Reusing multiple excerpts from one input still creates only one parent link.

Enforce the parent limits when adding links, changing derivation type, or merging records. If a change would exceed a limit, require the user to resolve it explicitly rather than silently dropping links. Changing the type or parent links does not itself change assessments. Only re-encode enables the assessment actions that automatically supersede or reject a parent; those actions require a known direct parent.

- Parent links are always assigned explicitly by the user.
- Record each actual input file once in the parent list, even if its content is used more than once. Never infer exact parent files from component videos.
- Suggestions may assist selection but must never create links automatically.
- The parent's metadata, hashes, and origins remain available after its physical file is deleted.
- A clip's parent file can belong to a different video from the clip itself.
- The parent should describe the actual source used, including the unusual case of encoding from an existing encode.

This relationship records derivation, not merely replacement by a better download.

A derived file keeps its own origins separate. Show the parent's origins through the parent link, clearly labeled as belonging to the parent rather than copied or attributed to the child.

Do not automatically inherit flaws. Show the parent's flaws as context and assess the child independently; for example, cropping might remove a watermark.

## Assessment and replacement

The working status set is:

| Status        | Meaning                                                                            |
|---------------|------------------------------------------------------------------------------------|
| Unreviewed    | Recorded, but no keep/reject assessment has been made yet.                         |
| Kept          | An accepted version.                                                               |
| Needs upgrade | Accepted for now, but a better version is wanted.                                  |
| Superseded    | A source replaced by an encode made from it.                                       |
| Rejected      | A version no longer wanted, including one replaced by a better downloaded release. |

These statuses express assessment, not physical presence on disk. New files default to unreviewed. Exact duplicates retain their existing status. Identification and assessment are independent: an identified file can remain unreviewed, and an unidentified file can be rejected while retaining its fingerprint and notes.

Each file has a separate optional free-text flaws field, shown in the needs-upgrade list, without managed flaw labels. Keep flaws after rejection. Defects the collector finds itself are recorded separately as [detected issues](#detected-issues), never written into flaws. Videos and files also have optional general notes: video notes describe the content, while file notes describe the particular version, such as encoding settings. There is no separate assessment-reason field; explanations can be written in general notes when useful.

Status changes use explicit actions:

| Action                           | Behavior                                                                                                                                                                      |
|----------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Add a parent link                | Record ancestry only, without changing statuses.                                                                                                                              |
| Keep encode and supersede source | Mark an accepted re-encode kept and its direct source superseded. Keeping both is also allowed instead.                                                                       |
| Reject normally                  | Reject only the selected file, leaving parent statuses unchanged.                                                                                                             |
| Replace with…                    | Select a different file assigned to the same video, mark that replacement kept, reject the old file, and apply the direct-source rule below when the old file is a re-encode. |
| Change an assessment later       | Edit statuses explicitly. Restoring an encode to kept does not automatically restore its source.                                                                              |

The replacement action expresses that a better version was acquired, without requiring an assessment-reason field or interpreting notes. Show all proposed status changes before applying the replacement. Retain rejected files' full records so they can be recognized again.

The files table on a video's page leaves out rejected files, says how many it hides, and has a button that shows all files.

Evaluate replacement using the proposed final statuses: first plan to reject the old file and keep the selected replacement, then determine whether the old file's direct parent is eligible for rejection. These are planning steps, not separate database updates; preview and save all resulting status changes together.

When replacing a re-encode, reject its direct parent only if all of these conditions hold in that proposed state:

- The old file's derivation type is re-encode and the parent is its known direct input.
- The parent is not the selected replacement. The selected replacement must remain kept.
- The parent is superseded after accounting for the planned old-file and replacement changes.
- The parent has no direct children with derivation type re-encode and status kept or needs upgrade after accounting for those changes.

For example, if two encodes share a superseded parent, replacing the kept encode with an unreviewed sibling keeps that sibling and leaves the parent superseded. Selecting the parent itself as the replacement keeps the parent and rejects only the old encode. If relevant statuses or relationships change after the preview, recalculate the proposal and require confirmation of the updated preview before saving.

Do not propagate this change further up the ancestry chain or apply it to parents of files classified as remux, clip extraction, assembly, or other / unknown. For example, in Original → Encode A → Encode B, replacing B may reject A if eligible, but never automatically changes Original. Ordinary rejection, such as rejecting a failed encode, never changes a parent's status.

Parent links remain regardless of status. Assembly alone never changes input statuses, since those files may remain valuable independently. Replacing content across different video records, such as separate parts with a compilation or a clip with a different edit, requires manual assessment changes rather than the Replace with action.

## Clips

A clip is its own video, with its own files and fingerprints.

- Clip identity is explicit and independent of knowing its source.
- Clip classification has three states: unknown, clip, and not a clip; new videos default to unknown. The interface can present these as Unknown / Yes / No. A filename tag may suggest classification but never sets it automatically. Unknown classification preserves an existing `[clip]` tag with a warning and does not generate a new one; explicit not-a-clip classification removes it in the rename preview.
- An optional video-level source link records which video the clip comes from without claiming knowledge of the exact source file.
- A source-video link requires clip classification. Changing to unknown or not a clip requires explicitly removing that link in the same action.
- A known source not yet cataloged is represented by a placeholder video, rather than only a text note.
- If the exact source file is known, the file-parent relationship can also be recorded.
- Cropped clips are supported; dimensions describe the actual file, while any description of the crop or source time range can be added manually.
- Clip files receive a `[clip]` filename tag even when their source is unknown.

Different encodes or crops of the same excerpt can be files under the same clip video, provided they still represent the same excerpt. A different excerpt or substantial edit is a separate video. Tiny timing differences need not force separation. The user decides these boundaries manually; dimensions or automatic timing thresholds do not determine content identity.

Source time ranges can be recorded as optional free-text notes, without parsing or frame-accurate tracking. Crop descriptions belong in file notes rather than a dedicated field, since files of the same clip may have different crops.

Clips of clips are allowed. Link to the video actually excerpted without automatically inferring an original source.

## Combined parts and compilations

Support both downloaded compilations and combinations assembled by the user. A combined work has its own video record and files. For example, Part 1, Part 2, and Parts 1+2 combined are three videos. The combined file belongs only to the combined video and receives its identity tag; the separate parts retain their own records and tags.

A combined video can have an optional ordered list of component videos, assigned manually:

- List the known parts, clips, or videos in their playback order.
- The same component video may appear more than once, representing repeated excerpts or uses.
- The list may be incomplete; unknown components do not require invented records.
- Optional notes describe excerpts or edits without requiring timestamps or an editing timeline.
- Component video pages show which combined videos include them.
- Composition alone does not reject or supersede component files, establish exact file ancestry, or change assessments.

Component relationships describe content, not which exact files were used. This works even when only the source videos of a downloaded compilation are recognizable; unknown parent files remain unlinked. For self-assembled combinations, set the output file's derivation type to assembly and manually record all known exact input files as its parents.

Re-encoding an assembled file creates another file under the same combined video, retaining that video's component list. The re-encode has one direct parent: the assembled file. Its earlier inputs remain accessible through ancestry rather than being added as direct parents of the re-encode.

## Relationship safeguards

- Prevent cycles in file parent relationships, including direct self-links.
- Prevent cycles across video component and clip-source relationships together, including chains that mix the two relationship types and direct self-links. Repeated components in an ordered list are permitted provided they do not create a cycle.
- Block deletion of a video or file while other records depend on it. The user must explicitly remove or change those relationships first.
- Specifically, block video deletion while files are assigned to it or other videos reference it as a clip source or component; block file deletion while other files reference it as a parent. After these dependencies are resolved, deleting a video removes its own component entries, but not the component videos. Deleting a file record removes its encountered filenames, origin associations, rename history, detected issues, and outgoing parent links, but not its parent files. Preserve origins used by other records. Catalog deletion never deletes files from disk, and deleted video numbers are never reused.
- Rejecting a file does not delete it or break its relationships.

Extracting a clip from a compilation is allowed: the clip may link to the compilation as its source video. With that source link present, the compilation cannot also list the clip as a component, because those two links would form a cycle. This restriction is accepted for the initial version.

## Identification workflow

The desktop collector supports a file picker and drag-and-drop, including multiple files and explicitly selected folders. An include-subfolders checkbox defaults to off.

A batch shows progress and a result for each file. A failure on one file does not stop processing the others. Renaming is a separate preview-and-confirm step.

1. Select local files in the collector, or enter available information manually in the catalog.
2. Extract or enter metadata and obtain a fingerprint where possible.
3. Use any identity tag to look up a candidate record.
4. Verify exact file identity against the complete fingerprint defined under [File and fingerprint](#file-and-fingerprint).
5. If there is no exact match, show possible matches for manual review in the browser catalog, on the file's page.
6. Assign the file to an existing video or create a video, or save it unidentified for later review. Record its assessment and origin as available.

Filename tags and technical similarity are hints, not proof. A changed file may retain its old tag and even its size. A conflicting tag must be flagged rather than trusted.

Probable matches never establish content identity or parentage automatically. Exact duplicate recognition reuses the existing file record and preserves its assessment while allowing additional origins and filenames to be recorded.

Manual file entry allows incomplete metadata but requires at least a filename, an origin, or a full hash. Entries without a complete fingerprint follow the provisional-record rules under [File and fingerprint](#file-and-fingerprint).

Complete fingerprints are read-only during ordinary metadata editing. Provide an explicit Correct fingerprint action to fix a manually entered hash or size mistake, with a before/after preview and confirmation. The corrected fingerprint must remain complete. If it already belongs to another record, block the correction without merging or changing either record. Correction describes the same file accurately; it must never substitute a different file's bytes into an existing record. A collected local file with different bytes remains a separate file record. General merging of complete file records remains outside the initial scope.

Collection failure and metadata update rules:

- If hashing fails, report that file as failed without automatically creating a partial file record. Manual provisional entry remains available.
- If hashing succeeds but media inspection fails, save the fingerprint, size, encountered filename, and any available technical metadata, with a warning. The file can still be assigned to a video and assessed. Checks that need media inspection do not run, so its detected issues are an incomplete set.
- A file with the extension `.vid`, which some downloaders give an MP4 or Matroska file by mistake, is not collected: it is not hashed, and nothing about it is sent to the server. The collector lists it as failed, also when it comes from a selected folder, and says which container it really has and which extension to rename it to.
- If the file changes during collection, discard the collected result and require a retry rather than combining a hash and metadata from different versions. Do not alter an existing catalog record using that discarded result.
- Fill empty technical metadata fields automatically when extraction supplies values. When extracted values conflict with existing metadata, show the differences for review before replacement.
- Extraction never overwrites notes, flaws, statuses, or relationships. Detected issues are replaced by their own rules under [Detected issues](#detected-issues) and never require review.

The collector reports for each file only what the catalog knows exactly: the file record with the same complete fingerprint (its video and assessment) and what an identity tag in its filename points to. It does not show possible matches; a file without a video is opened in the catalog to review them and assign it. Identification then stays fast for large batches, since possible matches are scored for one file at a time.

Watching an unidentified file beside a suggested video's files (see [Comparing local copies](#comparing-local-copies)) is often the moment its assessment is decided, so each suggested video offers that decision together with the assignment, besides a plain Assign:

- **Assign & keep, reject #N…** for each of the video's accepted files: assign the file, then preview the [Replace with](#assessment-and-replacement) action that keeps it and rejects #N, with every status change it implies. The assignment is saved first, as a plain one; the replacement waits for confirmation, and cancelling it leaves the file assigned and unreviewed.
- **Assign & keep, reject the others** when the video has no accepted file but unreviewed ones: assign the file as kept and reject those unreviewed files, in one transaction. A file changed since the page was shown blocks the whole change, the assignment included.
- **Assign & keep** and **Assign & reject**: assign the file with that assessment in one transaction, leaving the video's other files as they are.

An unidentified file's page offers a new video named after the filename, ready to edit. The extension and bracketed tags are left out, and the usual manual corrections are already made: dots and underscores that separate words become spaces, em dashes and similar become `-`, curly quotes become straight, a downloader's duplicate number at the end (`Filename (1)`) is removed, and a name without any capitalized word gets them (`file.name.something.mkv` gives `File Name Something`). Dots stay in dates, decimals, and names that already use spaces. Release labels such as `1080p` stay, since telling them from the title is a guess. [Ignored phrases](#ignored-phrases) are left out as well. One click switches to the filename as written. The filenames recorded for the file are not affected.

Possible matches use filename/title similarity, duration, and the size of the video stream to suggest videos. The video stream size is the total size of the primary video stream's packets, without audio, subtitles, or container overhead. The collector measures it in the packet scan of a full read. Changing the container between MP4, MOV, and MKV, or replacing the audio, keeps it exactly, so a file whose stream has the same size as that of one of a video's files, with the same codec and a similar duration, is suggested even when the names have nothing in common. It stays a hint, not proof. It cannot find re-encodes or cuts, nor H.264 or HEVC remuxed to or from MPEG-TS, which packs the stream differently.

Names with different full dates count as different recordings, like different episode or part numbers. A date is recognized however it is written: `2024-05-12`, `20240512`, `12.05.2024`, `24-05-12`, `24 05 12`, or `12 May 2024` with an English month name. One that can be read in several ways, such as `05.12.2024`, matches each of them, but two such dates match best when both are read in the same order. Bracketed tags are ignored in comparisons, except one holding just a date.

Text that a website adds to every filename would make its files look alike, so the user can list [ignored phrases](#ignored-phrases).

Otherwise codec and resolution are not considered: another encode of the same video often differs in them, and unrelated videos often share them. File size is compared only with provisional records. Exact ranking and thresholds remain implementation details to refine using real filenames and metadata.

#### Ignored phrases

The browser catalog has one list of phrases, such as `Video Featured Blah`, that are left out of filenames and video titles when they are compared for possible matches, and out of the name suggested for a new video. Nothing else is affected: not recorded filenames, renaming, or search. An unidentified file's page links to the list, and the list links back.

- **What is left out.** A phrase is ignored anywhere in a name, whatever its letter case, accents, and separators, also within CamelCase, but only as whole words: `Channel 7` covers `channel_7` and not `Channel 70`. A name with nothing else in it matches nothing by name.
- **New video names.** The separators around a phrase go with it: `Video Featured Blah - Garden Tour.mp4` suggests `Garden Tour`. A filename with nothing else in it is suggested whole.
- **Edits.** Phrases are added and removed one at a time, and the next page shown follows the changed list. A phrase without letters or digits, one with brackets (bracketed tags are ignored already), and one that only repeats a listed phrase in another spelling are refused.
- **Chosen by the user.** Videx does not guess phrases from text that many names share, since that may as well be the name of a series.

#### Provisional records

When a collected file appears related to a provisional record, offer to complete that record with user confirmation, supplying the full hash and byte size. A matching manually entered hash without size may suggest a candidate but does not bypass this confirmation. If a hash or size already known on the provisional record contradicts the collected fingerprint, block completion or merge: they describe different bytes. When the manual value was a mistake, correct it on the provisional record first. Never merge records automatically based only on filename or metadata similarity.

If completing a provisional record would give it the same fingerprint as an existing identified file record, offer an explicit merge into that existing record rather than creating a second identified record. The user must confirm that the provisional record describes the collected file; the collected fingerprint alone does not prove that association.

Preview the merged result before confirmation:

- Keep the existing identified file record and its fingerprint as the surviving record.
- Combine distinct encountered filenames and origins, preserving confirmed filename-to-origin associations and any rename history without duplicating existing entries.
- Preserve information from both records. Fill empty fields from the provisional record where appropriate, and require explicit resolution of conflicting video assignments, assessments, technical metadata, notes, flaws, and origin details. Text may be combined or edited in the preview; do not silently overwrite or discard it.
- Transfer the provisional record's relationships, including incoming references from other files, to the surviving record. Deduplicate parent links and validate the resulting relationships against the relationship safeguards. Any self-link, cycle, or incompatible relationship must be resolved explicitly before the merge can proceed. Merging does not itself trigger replacement or parent-status changes.
- Save the confirmed result, redirect references, and remove the provisional record in one database transaction. Cancellation or failed validation leaves both records unchanged; retrying a completed merge must not duplicate information or relationships.

This workflow initially supports only merging a provisional record into an identified exact-match record. General merging of identified files or video records is outside the initial scope.

Each selected file is fully hashed, unless the collector already hashed that same file on this computer. A tag lookup may display a candidate while hashing; verification then confirms exact identity or flags a conflict. There is no mode that trusts a filename tag to skip hashing in the initial version.

The collector keeps a local hash cache so unchanged files are not read again on later runs. Each entry holds a file's filesystem identity (device and file ID; the full path only on filesystems without file IDs), byte size, modification time, complete fingerprint, the result of a successful media inspection, and the detected issues found with them, with the version of each group of checks and whether each check ran. It is reused only when identity, size, and modification time all still match, and only when the file was last modified at least three seconds before its collection began, so a write within the same timestamp tick cannot go unnoticed. The device number is not lasting: a network share, a removable disk, or a Btrfs or ZFS volume can get another one each time it is mounted, and some shares renumber their files too. A file without a matching entry of its own is therefore also recognized by an entry with the same size and modification time but another device number, when either the file ID or the path is the same, and the entry then takes the file's present identity. When such entries have different fingerprints, none is used and the file is read. The same path with another file ID on the same device means the file was replaced, so it is read as well. A cached file is still identified and saved like any other, so its current filename is recorded. Changing the inspection rules invalidates cached inspections but not fingerprints. A new version of a group of checks likewise invalidates that group's cached detected issues: a new probe version makes the probe checks run again with media inspection, without reading the file, and a new read version makes the read checks run when the file is read again. A cached file's row says whether it was inspected again or came from the cache entirely. The cache records the version of each group separately: the probe version, which a collection from the cache updates, and the read version of the last full read. A "read files with outdated checks" option, on by default, reads a file in full on the next collection when its last read was under an older read version. With the option off, the collector sends the set without the read checks until the file is read again, and the catalog keeps the read checks' issues it has. It says so on the file and, after the collection, counts such files. **Read again** on such a file, even one already saved, collects it once more with a full read, which completes its set; a save waiting for review or confirmation is resolved first. A "re-read known files" option hashes and inspects every file again and replaces the cached values; if the content changed while size and modification time did not, the collector warns. The cache stays on the collector's computer and is never sent to the server; if it cannot be read or written, collection continues without it.

### Identity tags

The agreed format is `[vx-v42-3fa9c1d2]`:

- `vx` identifies the application's tag.
- `v42` is a permanent video number within the catalog. It does not change when a title is edited and is never reused after deletion.
- BLAKE3 is implied by this tag format; the algorithm remains explicitly recorded in the database.
- The final component starts with 8 hexadecimal characters from the full BLAKE3 file hash. Extend the prefix when necessary to distinguish files across the whole catalog, among every record with a full hash, not only files of the same video. Existing shorter tags remain lookup hints, with full hashes resolving ambiguity.

Unidentified files can be saved, but identity-tag renaming waits until a video is assigned.

Video numbers refer to this catalog. Backups preserve the mapping; hashes cannot reconstruct titles or relationships after database loss. Verification follows the [identification workflow](#identification-workflow).

## Renaming

Renaming is optional and requires a preview. The original descriptive name is retained, with tags added or corrected.

Established behavior:

- Any file assigned to a video is eligible for normal tag-generating renames after full-hash verification, whatever its assessment. Tagging unreviewed, superseded, and rejected files too makes them easy to find again, for example to move or delete them after review. Explicit filename restoration is a separate action described below.
- Identify both the video and the particular file through an identity tag.
- Support resolution and codec labels, including the accepted display conventions AV1/x265/x264.
- Add `[vertical]` for vertical video and `[clip]` for clips.
- Recognize correct existing quality tags rather than duplicating them. Preserve their position in the original filename; do not move them simply to enforce a preferred order.
- Preserve correct equivalent codec labels, including `[HEVC]`, `[H.265]`, and `[H265]`, rather than replacing them with `[x265]`.
- Repeated runs must not stack tags or repeatedly change an already-correct name.
- When a destination filename already exists, warn and skip that file, continuing with the remaining batch. Do not overwrite or automatically add a numeric suffix.
- Record successful renames according to [Origins and filenames](#origins-and-filenames) and the [reporting sequence](#atomicity-and-connection-failures).
- Correct recognized descriptive tags when metadata or explicit catalog classification establishes that they are wrong: replace them with the correct supported tag, or remove them when no tag applies. For example, remove `[vertical]` for confirmed landscape footage and `[clip]` when the video is explicitly classified as not a clip. Show all changes in the preview and preserve unrelated filename text.
- Preserve existing descriptive tags whose correctness cannot be determined, in their original positions, and show a warning. Missing metadata is not evidence that an existing tag is wrong. If conflicting descriptive tags cannot be resolved from the available information, warn and skip renaming that file until the conflict is resolved. Identity tags remain subject to the full-fingerprint verification and ambiguity rules below.
- Replace a stale identity tag after full-hash verification and video assignment. This never creates ancestry links automatically.
- If multiple or malformed `vx` tags are present, warn and skip renaming until the user resolves the ambiguity.
- Preserve an already-valid longer hash prefix rather than shortening it on a subsequent run.
- If a proposed filename is invalid or excessively long, warn and skip; do not truncate the descriptive name automatically.
- If technical metadata is missing, do not generate new tags that cannot be determined; preserve uncertain existing tags as described above. An otherwise eligible file can still receive its identity tag.

Catalog edits never trigger immediate renaming. Their effects appear only when the user selects a local copy and requests a rename preview.

For both normal renaming and filename restoration, retain a temporary snapshot of the local file's filesystem identity, byte size, and modification time from full-hash verification. Immediately before each local rename, compare the current attributes with that snapshot. If an attribute changed, the file disappeared, or the check cannot be completed, skip that file and require fresh collection or verification and a newly approved preview. Do not routinely hash unchanged files a second time. The snapshot stays in collector memory and is not stored in the catalog.

Before a normal rename, also recheck the catalog values used for eligibility and the proposed tags, including video assignment, clip classification, and relevant technical metadata. Assessment changes do not invalidate a normal rename preview. A change invalidates that file's preview; recalculate it and require confirmation before proceeding. For restoration, recheck that the file record and selected historical filename are still valid; assessment changes alone do not block restoration. If the server cannot confirm the relevant state, do not perform the local rename.

These are lightweight checks, not a guarantee against concurrent edits. Changes that preserve all checked filesystem attributes, or occur after the final check, may go undetected. This limitation is accepted for the initial version; mandatory repeat hashing and file locking are not required.

Newly appended tags are adjacent, without spaces between them, with one separating space after the descriptive name. The identity tag is last, immediately before the extension. Existing correct quality tags and their surrounding text are preserved in place, rather than reformatted to match the appended layout.

Example with all tags appended:

```text
original name [1080p][AV1][vertical][clip][vx-v42-3fa9c1d2].mkv
```

### Resolution and codec labels

Use a configurable resolution table with these initial values:

| Tag       | Interlaced tag | Standard landscape dimensions                |
|-----------|----------------|----------------------------------------------|
| `[360p]`  | `[360i]`       | 640×360                                      |
| `[480p]`  | `[480i]`       | 854×480 or 640×480 (also 873×480, 655×480)   |
| `[576p]`  | `[576i]`       | 1024×576 or 768×576 (also 1048×576, 786×576) |
| `[720p]`  | `[720i]`       | 1280×720 or 960×720                          |
| `[1080p]` | `[1080i]`      | 1920×1080 or 1440×1080                       |
| `[1440p]` | `[1440i]`      | 2560×1440                                    |
| `[2160p]` | `[2160i]`      | 3840×2160                                    |

Resolution matching is orientation-independent and uses the recorded width and height, which already account for display proportions and orientation as described under File and fingerprint. Swapped dimensions match the same bucket. Add `[vertical]` when height exceeds width, independently of whether a resolution bucket matches; square footage is not vertical. A standard-size match allows 2% tolerance per dimension relative to the table entry.

For cropped widescreen footage, also accept a long side matching a widescreen entry within the same tolerance when the remaining side is shorter than its standard short side. For example, 1920×800 receives `[1080p]`. Apply this shortcut only to the widescreen entries (the first size in each row), not the other alternatives.

The 480 and 576 entries are NTSC and PAL standard definition after pixel aspect ratio is applied. The 704-pixel-wide picture, or 720-pixel-wide footage with the generic MPEG or NTSC DV ratios, displays as 854×480 or 1024×576 for 16:9 and 640×480 or 768×576 for 4:3. 720-pixel-wide footage with the broadcast (ITU) ratios, or PAL DV's, keeps the padding columns around that picture and displays about 873×480 or 655×480, and about 1048×576 or 786×576. Footage that carries no pixel aspect ratio and so displays at 720×480 or 720×576 matches no entry.

Only generate a resolution tag when the matching rules identify one bucket. If no bucket fits or the result is ambiguous, do not generate one; never fall back to a raw-dimensions tag such as `[1080x1080]`. Existing tags follow the correction and uncertainty rules above. Exact dimensions remain in the catalog.

The resolution tag also states the scan type: progressive footage gets the bucket's tag, and interlaced footage gets its interlaced tag, for example `[1080i]` for interlaced 1920×1080. In a configured table, a bucket's interlaced tag defaults to its tag with a final `p` replaced by `i`; a bucket can name another one or none, and interlaced footage in a bucket without one gets no resolution tag. Both forms are recognized as existing resolution tags, so a `[1080p]` tag on confirmed interlaced footage is corrected to `[1080i]` and the reverse. Do not generate a resolution tag when scan type or dimensions are unknown; preserve an existing one with a warning. Retain other applicable tags.

Use these labels when adding a new codec tag:

| Detected codec   | New tag        |
|------------------|----------------|
| AV1              | `[AV1]`        |
| H.264 / AVC      | `[x264]`       |
| H.265 / HEVC     | `[x265]`       |
| VP9              | `[VP9]`        |
| Other or unknown | Omit initially |

The x264/x265 labels are naming conventions, not claims about which encoder produced the file. Preserve correct existing equivalent codec tags rather than normalizing them. Resolution and codec tags describe properties, not visual quality; they do not establish whether a file was upscaled or how well it was compressed.

### Restore previous filename

Provide an explicit restoration action:

1. Select the local copy and verify its full hash. After a session ends, selecting the file again is required because paths are not stored.
2. Choose a previous filename from that file's recorded rename history.
3. Preview and confirm the restoration.
4. If the destination name is occupied or invalid, warn and skip without overwriting.
5. Report and record the successful restoration using the same [reporting sequence](#atomicity-and-connection-failures) and [retention rules](#origins-and-filenames) as a normal rename.

Restoration is allowed regardless of current assessment status, including rejected or superseded. It restores the chosen historical name rather than regenerating tags, and unlike a normal rename does not require video assignment.

### Removing rejected files

The collector can move selected local copies of rejected files to the system trash (the Recycle Bin on Windows), so cleaning up after review does not require finding each file by hand:

1. Only files hashed and saved in the current collector session are considered.
2. Ask the catalog for each file's current assessment, looking up many files per request by their complete fingerprints; only files that are rejected now are offered. A file whose bytes no longer belong to the record it was saved as, for example after a fingerprint correction, could not be checked and stays, as do all files of a request that failed.
3. List them with their total size and require confirmation.
4. Immediately before moving each file, compare its filesystem identity, size, and modification time with the snapshot from hashing; skip a file that changed or disappeared.
5. Move it to the trash, never delete it permanently.

This is a local action only. Nothing is reported to the server: the catalog keeps the file record, its rejected assessment, and its history, as for any file deleted from disk.

### Removing duplicate copies

The same release is sometimes downloaded from several sites, under the same name or a different one. Once each copy has been collected, so that the catalog has recorded every filename and origin it came with, the collector can move the extra copies to the system trash and keep one:

1. Only files hashed and saved in the current collector session are considered. Copies are duplicates when their complete fingerprints are equal; they are then one catalog file.
2. Files in the list that are not saved are never moved and never count as the copy kept.
3. With files selected, only those are moved, and of each set of identical copies the first one in list order that is not selected stays; when every copy is selected, or nothing is, the first copy in list order stays. A copy that was a hard link to the kept copy when it was hashed takes no extra space and is left alone.
4. List each copy to move with the copy kept, show the total size of the copies to move, and require confirmation.
5. Immediately before moving each copy, compare both its own snapshot and the kept copy's with the filesystem; skip it when either changed or disappeared, so the last copy is never moved.
6. Move it to the trash, never delete it permanently.

This needs no catalog request and reports nothing: the catalog keeps the file record with all its names and origins.

## Comparing local copies

Choosing between versions of a video often means watching them side by side. Videx does not play video itself: the collector starts an external comparison viewer, such as [video-compare](https://github.com/pixop/video-compare), with two local copies. Nothing in a comparison changes the catalog or any file; the decision is made afterwards with the usual assessment actions.

- **Compare command.** Collector settings hold the viewer program and its arguments. The program defaults to `video-compare` found on the system path, and the arguments to `{left} {right}`. Arguments are split like a command line, with double quotes keeping spaces together; every `{left}` and `{right}` is replaced by one local path, and both must appear. The program is started directly, never through a shell, so any viewer taking two paths on its command line works.
- **Picture shape.** video-compare stretches the picture to its window by default, which distorts a video of another shape than a maximized or full-screen window. When the program's name starts with `video-compare` and its `--help` lists the option (release 20260502 or later), the collector therefore puts `--aspect-view-mode original` before the arguments, which adds bars instead; the same option in the arguments wins. Two files of different shapes are still scaled to one shared picture, so that they line up.
- **Tilted pictures.** A video's metadata can hold an angle to turn its picture by. Quarter turns, as phones write them, are followed. Any other angle, such as 18 degrees, is ignored by players such as MPC-HC, but video-compare tilts the picture by it. It also tilts, by some 18 degrees, a picture whose metadata holds only zeros in place of an angle. When either file is like that, the collector therefore starts video-compare with `--no-auto-filters` and gives it the other automatic filters itself: deinterlacing, pixel shape, the higher frame rate of the two, quarter turns, and the assumed colors of a file that does not state them. This needs `ffprobe`; arguments that configure filters or an options file are left as they are, and so is the tilt.
- **Extra intro.** When one copy has something in front that the other lacks, such as an intro, or both have a different one, the two would show different scenes throughout. Before opening them in video-compare, the collector therefore finds where they line up and passes the offset as `--time-shift`, so that the scenes they share play side by side. It also has the viewer drop the frames before that place, which it would otherwise play through first, unless the arguments configure filters.
  - *How.* The sound at the start of both files is compared, or the pictures when either has no sound, which can take much longer. The first 30 seconds of sound (or minute of pictures) are enough when the offset found there accounts for the whole difference in length, as for two files that line up already. Finding sound means reading that part of the whole file, which takes a hard disk or a network drive several seconds for a few minutes, so more is read only as needed. With sound, 20-second parts further on are compared first: an offset found at the start is taken when it also holds 2.5 and 5 minutes in, and otherwise the difference in length is, when it holds 1 or 2.5 minutes in, which also finds an extra part of any length. Only when neither does is more read from the start, up to 5 minutes of sound; without sound, up to 3 minutes of pictures. The two files are read at once only when they are known to be on different disks, or one on a network drive and the other on a disk of this computer. Otherwise they are read one after the other, as reading both at once takes far longer when they are on the same hard disk. Two partitions of one disk are the same disk, and so counts whatever the system does not tell: two network drives, which can be shares of one server, and on Linux Btrfs, ZFS and mounted images. A few seconds of pictures then settle the offset to the frame, so that even one frame more at the start is found. When the sound lines up to 0.1 seconds, a small offset seen in the pictures only counts when it is found at two places, as a wrong one would put files out of step that were in step. Pictures are not decoded when the sound lines up and the lengths are within 0.01 seconds of each other. Files without sound whose lengths are within 0.1 seconds probably line up to a few frames, so a few seconds of their pictures are compared first, and the whole start only when that does not settle it.
  - *When it cannot tell.* The files open unshifted, and the collector says so, when too little matches or several offsets fit equally well, as with looped music. That includes copies with another soundtrack, copies running at another speed, and an extra part longer than what is searched when the lengths do not tell how long it is. One offset is used for the whole video, so scenes cut out or added later on still put the files out of step from there.
  - *Control.* A button opens the files at once instead of waiting, and a setting, on by default, turns it off. A time shift or an options file in the arguments also does. It needs `ffmpeg`, looked for beside `ffprobe` and then on the system path. Other viewers open the files as they are.
- **Viewer window.** On Windows, the collector notes where the viewer's window is, and whether it is maximized or full screen, while a viewer it started runs. Each new viewer's window is moved to the last such position as soon as it appears, keeping the size the viewer chose and shifting it only as far as needed to stay inside that display's work area, then maximized again, or made full screen again by sending it Alt+Enter, the key video-compare and many players use; a viewer that does not go full screen stays a normal window on that display. Full screen means a window that is not maximized and covers its whole display. For a second after a window is placed, its position is not noted, and a normal window moved meanwhile, as by a change of display scaling, is put back, up to three moves in all. A window the viewer opened maximized or full screen itself is left as it is, and a minimized window keeps its last position. When the display is no longer connected, the window stays where the viewer put it. Only the started process's own visible top-level window is followed, for up to 15 seconds until it appears; a viewer started through a launcher is left alone. The position is kept in the collector's settings on this computer and overrides any display the viewer's own arguments choose. Elsewhere the viewer places its window itself.
- **From the collector list.** Select exactly two files and choose Compare. The first in list order is shown on the left. The files need not have been collected.
- **From the catalog.** The Compare panel on a video page offers, for each unreviewed file, a link to watch it beside each accepted file and each other unreviewed file, accepted ones first. On an unidentified file's page, each suggested video offers a link to watch the file beside each of that video's accepted files, or beside its unreviewed files when none is accepted, with the video's file on the left. Rejected and superseded files are never offered, since their copies are often deleted; suggested provisional records offer none, since they rarely have a local copy. The link has the form `videx-collector://compare?left=12&right=34`: it carries only catalog file numbers, never paths. On Windows, the collector registers itself as the handler for these links from its settings, for the current user only and without administrator rights. A click reaches the running collector, or starts one.
- **Order.** The Compare panel lists the accepted files first, then the unreviewed ones best first, in the order the "Easy call" score picks a video's best and worst file: most pixels, then highest bitrate, regardless of codec. A file of unknown resolution comes after every file of known resolution, one of unknown bitrate after the others of its resolution, and ties go to the lower file number. The order suggests nothing on its own: a higher bitrate in another codec may not look better.
- **Duration check.** The Compare panel flags an unreviewed file whose duration differs by more than 2 seconds from every file it is judged against (the accepted files, or the other unreviewed ones when none is accepted), saying how much shorter or longer it is than the closest one. Encodes and remuxes of the same cut agree to well within a second, so a larger difference usually means a truncated download, a different cut, or a frame-rate conversion. This is stricter than the possible-match tolerance, which only asks whether two files show the same video. Files without a known duration are not judged, and the flag decides nothing.
- **Duration groups.** A file with a counterpart of the same duration is not flagged, so when, say, three files last 10 seconds and two last 12, the letters and colours in the Duration row show the split instead. Every listed file with a known duration, accepted or not, carries the letter and colour of its group, a file unlike all others included; files in one group are all within 1 second of each other, and a run of durations longer than that is split at its widest gap. When all known durations fall in one group, nothing is marked. The groups do not say which duration is right, and are separate from those of the video stream row.
- **Codec check.** Likewise, the Compare panel flags an unreviewed file whose video codec matches none of the files it is judged against, naming the codec each of them uses. A different codec means a separate encode rather than a remux, so bitrate and size (the ▲ marks) say little about relative quality; judge by eye. Codecs are compared case-insensitively, files without a known codec are not judged, and the flag decides nothing.
- **Scan check.** The same goes for scan type: an unreviewed file that is interlaced where every file it is judged against is progressive, or the other way round, is flagged with what each of them is. One copy may have been deinterlaced or come from a different source, so motion is worth watching side by side. Files with an unknown scan type are not judged, and the flag decides nothing.
- **Video stream check.** The Compare panel shows each file's video stream size, and names beside an unreviewed file every other listed file, accepted or not, whose stream has exactly the same size, with the same codec and a similar duration, the same test [possible matches](#identification-workflow) use. Files that share a stream, the accepted ones included, also carry the same letter and colour, one per group, so that groups stand out at a glance. The picture is then probably identical, so only the audio, container, and flaws are left to compare. Files whose stream has not been measured are not judged, and the mark decides nothing. The list of videos with files to compare has a sortable "Same stream" column counting each video's unreviewed files marked this way. It is separate from "Easy call", which ranks how far one file is ahead and so puts identical pictures last.
- **Newest file.** The list of videos with files to compare has a sortable "Newest file" column, to take the videos with the latest additions first. It shows the date the last of the video's accepted and unreviewed files was added to the catalog, and the file's page, the file list and a video's files table show it too. Collecting a file again, completing a provisional record, or assigning the file to a video later does not change the date; a merge keeps the surviving record's. Files added before dates were recorded have an estimate, marked "≈", from their earliest origin, or show their number (nothing in the other places) when they have no origin. Every list with the date sorts it by file number, which goes up with every file added and so orders all of them exactly, whatever the estimates say.
- **One by one.** Going through the videos with files to compare one by one uses a [saved queue](#catalog-views), and moves on by itself once a video has nothing left to compare. Only making a decision moves on: going back to a finished video shows that video. A decision can change the value the list is sorted by, such as the "Same stream" count, but never the order of the queue.
- **Detected issues.** Each listed file shows its [detected issues](#detected-issues) that are not dismissed, so a truncated or silent copy stands out before anyone watches it. A file that was never checked, that some checks did not run on, or that an older collector checked says so, so that a dash always means every current check ran and left nothing to show. They decide nothing either.
- **Origin warnings.** Each listed file shows the [warnings](#origin-warnings) set on its origins, accepted files included, since a warning says something about the file on its own rather than against the others. They decide nothing either.

Paths are not stored, so each request from the catalog looks for the two local copies again:

1. A file in the collector's current list that was saved as, or exactly matched, that catalog file, and whose filesystem snapshot still matches, is used directly.
2. Otherwise the collector reads the file record from the server and lists the library folders configured in its settings, including subfolders, without reading any file's contents. A candidate is a video file with exactly the record's byte size whose name either carries a valid identity tag with a hash prefix that starts the record's full hash, or equals one of the record's encountered filenames, ignoring letter case. The video number in the tag is ignored, since a video merge can leave it stale.
3. When the [hash cache](#identification-workflow) knows a candidate as it is now, its fingerprint decides: an equal hash confirms the candidate and a different hash excludes it. Other candidates are unconfirmed; comparing never hashes a file, because watching changes nothing.
4. The best candidate is used: confirmed before unconfirmed, then a tag match before a filename match. Confirmed candidates share the same bytes, so any of them will do; when several unconfirmed ones are equally good, the user chooses among them. When none is found, the user may select the file; a size that differs from the record is shown before it is used.

The collector says when it uses an unconfirmed match, so a decision is not mistaken for one made on verified bytes.

A link is handled at once, even while the collector is collecting or doing other work: the lookup runs beside that work without pausing, cancelling, or unlocking it, and reports on a line of its own, separate from the work's progress. Only one lookup runs at a time; a newer link replaces one still searching, and the user can stop a search without touching the work.

Any web page can open such a link. The collector accepts only two different positive file numbers from it, never a program, argument, or path, and the only thing it starts is the configured viewer. A lookup reads two file records and lists folders, and the files found are read only to line them up; it saves, renames, moves, and reports nothing. The folder list and every lookup stay on the collector's computer. Found paths are not remembered between requests, and folders are not watched or indexed.

## Playing a local copy

Recognizing a file often means watching some of it, with seeking, sound, and full screen, rather than comparing frames. The collector does not play video itself either: it opens one local copy in the system's default program for the file's type, such as VLC or MPC-HC, so nothing needs to be configured. The comparison viewer is not used, since it needs two files.

- **From the collector list.** Select one file and choose Play.
- **From the catalog.** Every file page has a Play link of the form `videx-collector://play?file=12`, handled like a compare link: the collector accepts only one positive file number from it, then finds the local copy the same way, in its list, then in the library folders, then by asking, with the same note when the copy is not confirmed by hash.
- **Only video files.** Whatever the system opens other file types with may run them, so the collector plays only a file whose name has one of the video extensions it collects, whether it was found or selected; anything else is refused with a message.

Playing changes nothing in the catalog or on disk.

## Catalog views

The catalog should support:

- Browsing videos and their file variants, origins, assessments, and ancestry.
- An Unidentified view for saved files not yet assigned to a video, apart from rejected ones: a file rejected without being identified needs no video, so it does not wait there unless rejected files are asked for. Going through the view one by one uses a saved queue.
- Saved queues, for going through the Unidentified view or the videos with files to compare one by one. Starting one saves the numbers of the items the list shows, on all its pages and in its order, so nothing decided on the way moves an item: previous and next always mean its neighbours in the list as it was. An item is done once the list, with its search and filters, would no longer show it, and is stepped over from then on; undoing that brings it back in its old place. Each page shows progress as the item's place among all the items the queue was started with, done ones included, and how many are left, such as "5 of 20 · 16 left"; the two differ once items are skipped. Items the list has come to show since are not in the queue: start again from the list to include them. The queue has an address, `/queues/17`, which opens its first item still to be done, and the items' own pages carry its number (`?queue=17`). The latest 200 queues are kept. A page opened in one that is gone shows its item without the queue.
- File lists filtered by video, assessment, fingerprint completeness, detected issue, and whether the collector's checks ran (none, some, or all, or only an older collector's) in any combination, such as unidentified provisional files or the unreviewed files of one video. Two values serve the overview: files not superseded or rejected, and files with missing or outdated checks, where a group of checks never ran or only an older collector's did. A current run that could not finish every check is not outdated, because some files, such as unreadable ones, never let it.
- An overview counting what needs attention, each count linking to the list of exactly those items. Its counts of files with detected issues and of files with missing or outdated checks leave out superseded and rejected files, which are already decided on and may no longer be on disk to collect again. Its counts of videos without an accepted file and of clips without a known source leave out [videos not wanted](#videos-not-wanted).
- A search box on every page that finds videos, files, and origins together: by the text the three lists search (video names, encountered filenames, and origin values, labels, and warnings), by number (`v42` for a video, `#42` for a file, `42` for either), and files by the start of their hash, at least six digits, or by a filename's identity tag. The first few of each kind appear while typing, each kind linking to its list with the same search when there are more. Submitting it opens the record when only one is found, and otherwise a page of everything found. Notes and flaws are not searched.
- Recognizing previously rejected files and seeing their notes and flaws.
- Finding needs-upgrade files together with their flaws, detected issues, and known sources.
- Finding files with a given detected issue, or with any, that is not dismissed.
- Finding clips with unknown sources and inspecting known source videos.

The first version's screens and filters are summarized in [API contracts section 12](API.md#12-follow-on-specifications); additional views remain to be designed.
