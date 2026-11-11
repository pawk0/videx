# Videx — high-level design

Status: agreed high-level design; implementation details remain to be worked out.

Last updated: 2026-11-11

## Purpose

Videx is a personal video catalog inspired by AniDB's file-identification workflow. It records which video a file represents, its technical properties, where it was found, and whether it is worth keeping. Records remain useful after the corresponding files have been deleted.

The catalog primarily contains independent videos. Related parts can be named as separate videos and referenced as components of a combined video, without a group or series/season/episode hierarchy.

This document records the agreed intended behavior, not an implementation or a finalized database schema. Implementation and deployment details are identified separately below.

## Glossary

| Term                | Meaning in Videx                                                                                                                                                                                                                               |
|---------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Video               | A logical piece of content, independent of its encoding, filename, or storage location. It may have multiple files or none yet.                                                                                                                |
| File                | A particular byte-level version of content, represented by a catalog record. Byte-identical copies share one file record; a re-encode or remux is a different file. A record is provisional while its full hash or byte size is missing; video assignment is independent.   |
| Local copy          | A physical instance of a file on disk. Multiple local copies can correspond to one catalog file. Videx does not track their locations or continued existence.                                                                                  |
| Filename            | The name of a local copy, including its extension but excluding folders. One catalog file can have many encountered filenames.                                                                                                                 |
| Fingerprint         | The full hash and its algorithm, accompanied by byte size for exact file identification. It identifies bytes, not the logical video.                                                                                                           |
| Identity tag        | The compact filename marker, such as `[vx-v42-3fa9c1d2]`, referring to a video assignment and a hash prefix. It is a lookup hint, not a full fingerprint.                                                                                      |
| Origin              | A link or website name recording where a file was obtained or content was found. It is distinct from a parent file.                                                                                                                            |
| Parent file         | An exact input file used to derive another file, linked manually. A derived file can have multiple parents.                                                                                                                                    |
| Derivation          | Producing a new file from existing input files, for example by re-encoding, extracting a clip, or combining content. Videx records this work and any known exact inputs; the work happens outside Videx.                                       |
| Derivation type     | One classification on the output file describing how it was produced: re-encode, remux, clip extraction, assembly, or other / unknown. It determines the allowed number of known parents.                                                      |
| Assembly            | A derivation operation that combines parts or excerpts into one output file. Known exact input files are recorded as parents.                                                                                                                  |
| Compilation         | A video combining multiple pieces of content. It has its own video record and may list component videos in playback order. It can be downloaded or assembled by the user; identifying its components does not establish its exact input files. |
| Clip / source video | A clip is a video representing an excerpt, possibly cropped. Its optional source video identifies the content it came from without claiming an exact parent file.                                                                              |

Use **file record** when emphasizing the database entry and **local copy** when discussing operations on disk. Use **origin**, **parent file**, or **source video** rather than the ambiguous word “source” when the distinction matters.

## Application structure

- **Local desktop collector and renamer:** runs on the same computer as the selected files. Reads metadata, computes hashes, communicates with the server, presents results and rename previews, and performs approved renames locally.
- **Browser-based catalog:** provides browsing, manual entry, editing, review, and lists of videos or files needing attention.
- **Server:** uses FastAPI and SQLite. The server and database may run on another computer; the database is managed by the server rather than shared directly with collectors.

A server connection is required for collector operations. An offline queue is not part of the initial design.

The collector sends metadata and filenames, not video contents or folder paths. Local paths are used temporarily to operate on selected files and are not retained in the catalog.

Communication between the collector and server is part of the initial scope. An API for external services and third-party integrations remains out of scope.

### Server deployment and access

The expected deployment is a homelab, with Caddy routing an HTTPS subdomain to the Videx server's internal address and port. The application must also support direct connections; deployment does not require a particular domain. Whether access is limited to the local network or exposed more broadly is not yet decided.

- The server's listening port is configurable through an environment variable.
- The collector accepts a configurable server base URL using either a domain or an IP address with a port, including the connection scheme (HTTP or HTTPS).
- Use simple API-key authentication for collector-to-server requests. No multi-user account system is required.
- Configure the server's API key through an environment variable.
- Enter the server URL and API key in collector settings. Save the key using the operating system's credential store.
- The browser catalog has a sign-in page accepting the same API key, then uses a browser session. No separate username or password is required.
- Caddy provides HTTPS for the proxied deployment.

Credential storage is available on Windows through its credential facilities and on Linux through desktop secret services such as GNOME Keyring or KWallet. Linux availability depends on the installed services and user session; it must not be assumed on every installation. If no usable credential store is available, allow the user to enter the API key for the current collector session only. Keep it in memory without saving it to disk or falling back to a plain-text file; it must be entered again after the collector closes. Clearly indicate when the key is not being saved.

Platform reference: [keyring supported backends](https://keyring.readthedocs.io/en/stable/).

### Atomicity and connection failures

Collection uses per-file atomicity: save a file's metadata, hash, encountered filename, and submitted origin in one database transaction. Either all submitted changes for that file are saved or none are. Previously completed files in a batch remain saved when a later file fails; the whole batch is not rolled back.

A failed or uncertain save can be retried without creating duplicate records or associations. A connection timeout can mean that the server committed the save but its response was lost; do not assume that a timeout proves no changes occurred.

An explicit action that deliberately affects several files, such as Replace with, remains one atomic database transaction covering all its status changes, including any eligible parent. Per-file collection does not split those actions into separate updates.

Local renames and remote catalog updates are separate operations and cannot share that database transaction. Use a simple per-file sequence for normal renames and filename restoration:

1. Rename one local copy after the approved preview.
2. Report the result and record the successful rename in the catalog.
3. Proceed to the next file only after the server confirms recording the result.

If the local rename succeeds but reporting fails, stop the batch and display that the rename succeeded locally but its catalog update is pending. Retain the pending result in memory and allow reporting to be retried while the collector stays open, without renaming the file again or duplicating the history event. Do not automatically undo successful renames because reporting failed. A failure of the local rename itself must not be recorded as a successful rename.

No server-side prepared-rename records or persistent local recovery queue are required. A crash can therefore leave a successful rename missing from catalog history. Selecting the file again recovers its identity and current filename, but may not reconstruct the lost rename event. This limitation is accepted for the initial version. Paths remain temporary and persistent offline collection stays out of scope.

### Backups and restoration

The server is expected to run in a VM or LXC container backed up through Proxmox Backup Server alongside the user's other workloads. This infrastructure backup is the primary backup mechanism; scheduling and retention are managed outside Videx.

Deployment must place the catalog database and required deployment configuration within the storage covered by those backups. Backup coverage, database consistency, and a successful restore should be verified as part of deployment rather than assumed from the existence of a VM/container backup job.

Restoring the server does not undo local file renames performed by collectors. A restored catalog may lack records or rename history created after the backup. Selecting local copies again can recover their fingerprints and encountered filenames, but cannot reconstruct all lost descriptions or relationships.

All application-level backup features are deferred, including a dedicated backup command, browser download button, built-in scheduler, and automatic pre-upgrade database backups. The initial deployment relies on the external Proxmox backup workflow.

## Scope and boundaries

- Personal use, without public contributions or moderation.
- Video information is entered manually, either ahead of time or while identifying a file.
- Only explicitly selected files or folders are examined. Subfolders are included only when the user enables that option. No background folder watching or automatic library discovery.
- No persistent file paths, disk inventory, or flag recording whether a local copy still exists.
- Deleting a file from disk does not remove its catalog record.
- Encoding and downloading happen outside Videx. Videx records their results and relationships.
- Automatic metadata imports and external integrations are deferred.

## Catalog concepts

### Video

A **Video** represents one piece of content. Its descriptive information consists of a required name and optional notes. There are no separate subtitle, group, or part-number fields. Descriptive subtitles or part numbers can be included in the name when useful. Clip/source and ordered component relationships remain supported and are optional.

Videos may exist without any files. In particular, a known source of a clip can have a minimal placeholder video record, with more information added later.

Each file can be saved before identification and assigned to one video later. Combined parts and compilations have their own video records, as described below.

### File and fingerprint

A **File** represents a particular byte-level version of a video. Different encodes are separate files under the same video. A byte-identical download from another source reuses the existing file record.

File information includes size, duration, container, video codec, stored pixel dimensions, display dimensions, rotation, pixel aspect ratio, scan type, bitrate, notes, and the user's assessment. Automatically collected files require a full BLAKE3 hash, byte size, and encountered filename. Other technical metadata is optional and stored when available; unknown values remain empty. Manual entries may be incomplete as described in the identification workflow. Do not store structured audio or subtitle tracks or their metadata. Relevant observations can be recorded in notes or flaws.

Select one primary video stream automatically for video metadata and filename tags. Exclude cover-art and attached-picture streams. Among the remaining video streams, choose the stream marked as default; if several are marked default, choose the first in container stream order. If none is marked default, choose the first remaining video stream in that order. Codec, dimensions, rotation, pixel aspect ratio, and scan type must all describe that same stream, rather than mixing properties from different streams. If no eligible stream is available, leave those fields empty and warn; fingerprint collection can still succeed. A stream-selection interface and a full track inventory are outside the initial scope.

Keep stored pixel dimensions separate from display dimensions. Derive display dimensions by applying the pixel aspect ratio and then rotation to the selected stream's stored dimensions. Record scan type as progressive or interlaced when established; leave it empty when unknown or indeterminate. Unknown values must not be silently treated as progressive. If display dimensions cannot be determined reliably, leave them empty and use the existing uncertain-tag rules.

Complete fingerprints require the hash algorithm, full hash, and byte size. A file record missing either the full hash or byte size remains provisional, regardless of whether it is assigned to a video. Filename tags contain only a compact lookup identifier, not the authoritative full fingerprint.

### Origins and filenames

An origin requires a URL or website name and may contain both, optional notes, and the date it was added. Allow multiple origins for the same file. This supports recognizing releases already checked, including rejected ones obtained elsewhere. Do not track origin availability or availability dates, and do not check links automatically.

Reuse an existing origin association when the same file is submitted with the same URL, or with the same website name when no URL is available. Trim surrounding URL whitespace but preserve the URL itself, including query parameters. Do not infer that different URLs represent the same download.

Keep the filenames encountered at each origin when known. The same file can have multiple distinct filenames at one origin and different names at different origins. Associate a filename with an origin only when supplied or confirmed by the user; collecting a local copy alone does not establish where it came from.

Record encountered filenames for each file, not just names produced by the renamer. This includes the initial name, names observed on subsequent collection runs or repeat downloads, and names entered manually. When an exact match is found under another name, associate that encountered name with the existing file record.

Retain distinct filenames without their folders, whether or not the file is renamed or is eligible for renaming. Preserve names before and after successful renames; a proposed name is not recorded as an actual rename unless the operation succeeds. Renaming must not discard previously encountered names. Do not track repeated encounters, encounter counts, or first/last-seen dates. Seeing the same filename again does not create another history entry; actual rename history is separate from encounters.

Encountered names are a set of known filenames. Rename history separately records changes Videx actually performed: the file, previous filename, new filename, and completion time for each successful rename or restoration, without folder paths. Failed renames appear in collector results but not successful rename history. Retrying a result submission after connection trouble must record the successful operation only once.

A link that has not been downloaded can be stored as an origin attached to a video, without creating a file record. Once a collected file is confirmed to come from that link, associate the origin with the file as well. A shared video assignment alone does not establish this connection.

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

Each file has a separate optional free-text flaws field, shown in the needs-upgrade list, without managed flaw labels. Keep flaws after rejection. Videos and files also have optional general notes: video notes describe the content, while file notes describe the particular version, such as encoding settings. There is no separate assessment-reason field; explanations can be written in general notes when useful.

Status changes use explicit actions:

| Action                           | Behavior                                                                                                                                                                      |
|----------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Add a parent link                | Record ancestry only, without changing statuses.                                                                                                                              |
| Keep encode and supersede source | Mark an accepted re-encode kept and its direct source superseded. Keeping both is also allowed instead.                                                                       |
| Reject normally                  | Reject only the selected file, leaving parent statuses unchanged.                                                                                                             |
| Replace with…                    | Select a different file assigned to the same video, mark that replacement kept, reject the old file, and apply the direct-source rule below when the old file is a re-encode. |
| Change an assessment later       | Edit statuses explicitly. Restoring an encode to kept does not automatically restore its source.                                                                              |

The replacement action expresses that a better version was acquired, without requiring an assessment-reason field or interpreting notes. Show all proposed status changes before applying the replacement. Retain rejected files' full records so they can be recognized again.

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
- An optional video-level source link records which video the clip comes from without claiming knowledge of the exact source file.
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
- Rejecting a file does not delete it or break its relationships.

Extracting a clip from a compilation is allowed: the clip may link to the compilation as its source video. With that source link present, the compilation cannot also list the clip as a component, because those two links would form a cycle. This restriction is accepted for the initial version.

## Identification workflow

The desktop collector supports a file picker and drag-and-drop, including multiple files and explicitly selected folders. An include-subfolders checkbox defaults to off.

A batch shows progress and a result for each file. A failure on one file does not stop processing the others. Renaming is a separate preview-and-confirm step.

1. Select local files in the collector, or enter available information manually in the catalog.
2. Extract or enter metadata and obtain a fingerprint where possible.
3. Use any identity tag to look up a candidate record.
4. Verify exact file identity using the full hash and size.
5. If there is no exact match, show possible matches for manual review.
6. Assign the file to an existing video or create a video, or save it unidentified for later review. Record its assessment and origin as available.

Filename tags and technical similarity are hints, not proof. A changed file may retain its old tag and even its size. A conflicting tag must be flagged rather than trusted.

Probable matches never establish content identity or parentage automatically. Exact duplicate recognition reuses the existing file record and preserves its assessment while allowing additional origins and filenames to be recorded.

Manual file entry allows incomplete metadata but requires at least a filename, an origin, or a full hash. A complete fingerprint requires both the full hash and byte size, with the hash algorithm recorded. If either hash or size is missing, the entry is provisional: it cannot establish an exact match or receive a hash-based identity tag. Video assignment and assessment are independent of fingerprint completeness. A link for something not yet downloaded belongs on the video as an origin instead of creating a file record.

Collection failure and metadata update rules:

- If hashing fails, report that file as failed without automatically creating a partial file record. Manual provisional entry remains available.
- If hashing succeeds but media inspection fails, save the fingerprint, size, encountered filename, and any available technical metadata, with a warning. The file can still be assigned to a video and assessed.
- If the file changes during collection, discard the collected result and require a retry rather than combining a hash and metadata from different versions. Do not alter an existing catalog record using that discarded result.
- Fill empty technical metadata fields automatically when extraction supplies values. When extracted values conflict with existing metadata, show the differences for review before replacement.
- Extraction never overwrites notes, flaws, statuses, or relationships.

Possible matches use filename/title similarity and duration to suggest videos. Codec, resolution, and size provide supporting context; differences do not exclude another encode of the same video. Exact ranking and thresholds remain implementation details to refine.

When a collected file appears related to a provisional record, offer to complete that record with user confirmation, supplying the full hash and byte size. A matching manually entered hash without size may suggest a candidate but does not bypass this confirmation. Never merge records automatically based only on filename or metadata similarity.

If completing a provisional record would give it the same fingerprint as an existing identified file record, offer an explicit merge into that existing record rather than creating a second identified record. The user must confirm that the provisional record describes the collected file; the collected fingerprint alone does not prove that association.

Preview the merged result before confirmation:

- Keep the existing identified file record and its fingerprint as the surviving record.
- Combine distinct encountered filenames and origins, preserving confirmed filename-to-origin associations and any rename history without duplicating existing entries.
- Preserve information from both records. Fill empty fields from the provisional record where appropriate, and require explicit resolution of conflicting video assignments, assessments, technical metadata, notes, flaws, and origin details. Text may be combined or edited in the preview; do not silently overwrite or discard it.
- Transfer the provisional record's relationships, including incoming references from other files, to the surviving record. Deduplicate parent links and validate the resulting relationships against the relationship safeguards. Any self-link, cycle, or incompatible relationship must be resolved explicitly before the merge can proceed. Merging does not itself trigger replacement or parent-status changes.
- Save the confirmed result, redirect references, and remove the provisional record in one database transaction. Cancellation or failed validation leaves both records unchanged; retrying a completed merge must not duplicate information or relationships.

This workflow initially supports only merging a provisional record into an identified exact-match record. General merging of identified files or video records is outside the initial scope.

Each selected file is fully hashed. A tag lookup may display a candidate while hashing; verification then confirms exact identity or flags a conflict. There is no mode that trusts a filename tag to skip hashing in the initial version.

### Identity tags

The agreed format is `[vx-v42-3fa9c1d2]`:

- `vx` identifies the application's tag.
- `v42` is a permanent video number within the catalog. It does not change when a title is edited and is never reused after deletion.
- BLAKE3 is implied by this tag format; the algorithm remains explicitly recorded in the database.
- The final component starts with 8 hexadecimal characters from the full BLAKE3 file hash. Extend the prefix when necessary to distinguish files in the catalog. Existing shorter tags remain lookup hints, with full hashes resolving ambiguity.

Unidentified files can be saved, but identity-tag renaming waits until a video is assigned.

Video numbers refer to this catalog. Backups preserve the mapping; hashes cannot reconstruct titles or relationships after database loss. Renamed or edited files are checked again rather than trusting their tags.

## Renaming

Renaming is optional and requires a preview. The original descriptive name is retained, with tags added or corrected.

Established behavior:

- Only kept and needs-upgrade files are eligible for normal tag-generating renames, after video assignment and full-hash verification. Skip unreviewed, superseded, and rejected files for that operation. Explicit filename restoration is a separate action described below.
- Identify both the video and the particular file through an identity tag.
- Support resolution and codec labels, including the accepted display conventions AV1/x265/x264.
- Add `[vertical]` for vertical video and `[clip]` for clips.
- Recognize correct existing quality tags rather than duplicating them. Preserve their position in the original filename; do not move them simply to enforce a preferred order.
- Preserve correct equivalent codec labels, including `[HEVC]`, `[H.265]`, and `[H265]`, rather than replacing them with `[x265]`.
- Repeated runs must not stack tags or repeatedly change an already-correct name.
- When a destination filename already exists, warn and skip that file, continuing with the remaining batch. Do not overwrite or automatically add a numeric suffix.
- Retain filename history without retaining folder paths.
- Correct recognized descriptive tags when metadata or explicit catalog classification establishes that they are wrong: replace them with the correct supported tag, or remove them when no tag applies. For example, remove `[vertical]` for confirmed landscape footage and `[clip]` when the video is explicitly classified as not a clip. Show all changes in the preview and preserve unrelated filename text.
- Preserve existing descriptive tags whose correctness cannot be determined, in their original positions, and show a warning. Missing metadata is not evidence that an existing tag is wrong. If conflicting descriptive tags cannot be resolved from the available information, warn and skip renaming that file until the conflict is resolved. Identity tags remain subject to the full-fingerprint verification and ambiguity rules below.
- Replace a stale identity tag after full-hash verification and video assignment. This never creates ancestry links automatically.
- If multiple or malformed `vx` tags are present, warn and skip renaming until the user resolves the ambiguity.
- Preserve an already-valid longer hash prefix rather than shortening it on a subsequent run.
- If a proposed filename is invalid or excessively long, warn and skip; do not truncate the descriptive name automatically.
- If technical metadata is missing, do not generate new tags that cannot be determined; preserve uncertain existing tags as described above. An otherwise eligible file can still receive its identity tag.

Catalog edits never trigger immediate renaming. Their effects appear only when the user selects a local copy and requests a rename preview.

For both normal renaming and filename restoration, retain a temporary snapshot of the local file's filesystem identity, byte size, and modification time from full-hash verification. Immediately before each local rename, compare the current attributes with that snapshot. If an attribute changed, the file disappeared, or the check cannot be completed, skip that file and require fresh collection or verification and a newly approved preview. Do not routinely hash unchanged files a second time. The snapshot stays in collector memory and is not stored in the catalog.

Before a normal rename, also recheck the catalog values used for eligibility and the proposed tags, including video assignment, assessment, clip classification, and relevant technical metadata. A change invalidates that file's preview; recalculate it and require confirmation before proceeding. For restoration, recheck that the file record and selected historical filename are still valid; assessment changes alone do not block restoration. If the server cannot confirm the relevant state, do not perform the local rename.

These are lightweight checks, not a guarantee against concurrent edits. Changes that preserve all checked filesystem attributes, or occur after the final check, may go undetected. This limitation is accepted for the initial version; mandatory repeat hashing and file locking are not required.

Newly appended tags are adjacent, without spaces between them, with one separating space after the descriptive name. The identity tag is last, immediately before the extension. Existing correct quality tags and their surrounding text are preserved in place, rather than reformatted to match the appended layout.

Example with all tags appended:

```text
original name [1080p][AV1][vertical][clip][vx-v42-3fa9c1d2].mkv
```

### Resolution and codec labels

Use a configurable resolution table with these initial values:

| Tag       | Standard landscape dimensions |
|-----------|-------------------------------|
| `[360p]`  | 640×360                       |
| `[480p]`  | 854×480 or 640×480            |
| `[720p]`  | 1280×720 or 960×720           |
| `[1080p]` | 1920×1080 or 1440×1080        |
| `[1440p]` | 2560×1440                     |
| `[2160p]` | 3840×2160                     |

Resolution matching is orientation-independent and uses the primary video stream's display dimensions, accounting for pixel aspect ratio and rotation as described under File and fingerprint. Swapped dimensions match the same bucket. Add `[vertical]` when display height exceeds display width, independently of whether a resolution bucket matches; square footage is not vertical. A standard-size match allows 2% tolerance per dimension relative to the table entry.

For cropped widescreen footage, also accept a long side matching a widescreen entry within the same tolerance when the remaining side is shorter than its standard short side. For example, 1920×800 receives `[1080p]`. Apply this shortcut only to the widescreen entries, not the 4:3 alternatives (640×480, 960×720, and 1440×1080).

Only generate a resolution tag when the matching rules identify one bucket. If no bucket fits or the result is ambiguous, do not generate one; never fall back to a raw-dimensions tag such as `[1080x1080]`. Existing tags follow the correction and uncertainty rules above. Exact dimensions remain in the catalog.

Dedicated interlaced filename labels are out of scope for the initial version. Do not generate a resolution tag for interlaced footage or unknown scan type. Remove a recognized progressive resolution tag when footage is confirmed interlaced; preserve it with a warning when scan type is unknown. Retain other applicable tags.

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
5. Record a successful restoration as another rename event, preserving the names before and after it.

Restoration is allowed regardless of current assessment status, including rejected or superseded. It restores the chosen historical name rather than regenerating tags; the kept/needs-upgrade restriction applies only to normal tag-generating renames.

## Catalog views

The catalog should support:

- Browsing videos and their file variants, origins, assessments, and ancestry.
- An Unidentified view for saved files not yet assigned to a video.
- Recognizing previously rejected files and seeing their notes and flaws.
- Finding needs-upgrade files together with their flaws and known sources.
- Finding clips with unknown sources and inspecting known source videos.

Exact screens, filters, and additional views remain to be designed.

## Hashing

Use **BLAKE3 with a full 256-bit digest**, computed over the entire file, including container metadata. Start with one algorithm while retaining the algorithm name with every hash.

BLAKE3 is the confirmed hashing algorithm, chosen for efficient hashing of large files without compatibility constraints.

Only a shortened identifier appears in filenames. Prefix ambiguity must be handled explicitly; a short prefix is not sufficient for exact identification. Remuxing or re-encoding produces a different file identity.

Reference: [BLAKE3 documentation](https://github.com/BLAKE3-team/BLAKE3).

## Implementation and deployment details

The high-level product decisions in this document are settled. Refine probable-match ranking and thresholds during implementation using real filenames and metadata; these matches remain suggestions requiring user confirmation.

Desktop UI framework selection, detailed screen layouts, database schemas, and endpoint definitions follow this design. Deployment determines network exposure and verifies backup coverage and restoration as described above.
