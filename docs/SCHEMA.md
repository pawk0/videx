# Videx — database schema

Status: agreed schema for the initial version; implemented in `packages/server/src/videx_server/db/models.py` with the initial Alembic migration. Detected issues were added by the `0002` migration, the `timestamp_gaps` code by `0003`, the `missing_fragments` and `continuity_breaks` codes by `0004`, the video stream size by `0007`, the `unreadable` code by `0008`, the `repeated_video` code by `0009`, the `full_hash` index by `0010`, saved review queues by `0011`, the date each file was added by `0012`, the ignored phrases by `0013`, and videos not wanted by `0014`.

Last updated: 2027-01-01

This document translates [DESIGN.md](DESIGN.md) into tables, constraints, and transaction boundaries. It states how rules are stored and enforced; the rules themselves are in DESIGN.md, which takes precedence, and are linked rather than repeated. Agreed decisions are listed in section 9. SQLAlchemy defines persistence models, Pydantic defines separate API contracts, and Alembic manages schema changes.

The companion [API contracts](API.md) define the request/response shapes, canonical retry serialization, signed preview tokens, and confirmation flows built on these rules.

## Conventions

- `?` means nullable. Other columns are required unless a default is stated. `PK`, `FK`, and `UQ` mean primary key, foreign key, and unique constraint.
- Integer IDs are server-assigned. Use SQLite `INTEGER PRIMARY KEY AUTOINCREMENT` for independently addressed records so deleted IDs are not reused. This is essential for permanent video numbers and useful for stale API references. IDs are not gapless; clients cannot choose them.
- Store timestamps as UTC integer microseconds since the Unix epoch; expose timezone-aware ISO 8601 values through the API. Proposed precision, not a requirement for accurate collector clocks.
- Store enums as text with named `CHECK` constraints. Unknown optional metadata is `NULL`, not zero or an invented value.
- Store names with case-sensitive equality. Preserve filename spelling exactly; do not trim filenames. Reject folder paths at the API boundary. Platform-specific rename validation happens in the collector, not through Windows-only database restrictions.
- Enable SQLite foreign-key enforcement on every connection. Use `RESTRICT` by default. Owned detail rows may cascade only as specified under deletion.
- Give `videos` and `files` a positive integer `revision`, initially 1, incremented on changes to their fields or owned details. Revision checks protect ordinary edits; complex previews require broader validation.
- No local-copy table, paths, filesystem snapshots, existence flags, track inventory, or encounter timestamps/counts. Do not persist raw media-inspection output that could contain paths or excluded track data.

SQLite implementation references: [non-reused IDs](https://www.sqlite.org/autoinc.html), [foreign-key enforcement](https://www.sqlite.org/foreignkeys.html), and [constraints and NULL semantics](https://www.sqlite.org/lang_createtable.html).

## Relationship overview

```mermaid
erDiagram
    videos ||--o{ files : "assigned variants"
    videos ||--o{ video_components : "owns ordered entries"
    videos ||--o{ video_components : "referenced component"
    videos o|--o{ videos : "clip source"
    videos ||--o| unwanted_videos : "not wanted"
    files ||--o{ file_parents : "output"
    files ||--o{ file_parents : "input"
    files ||--o{ file_filenames : "known names"
    files ||--o| file_additions : "date added"
    files ||--o| file_detection_sets : "detected-issue set"
    file_detection_sets ||--o{ file_detections : "detected issues"
    origins ||--o{ file_origins : "locator"
    files ||--o{ file_origins : "confirmed origin"
    file_origins ||--o{ file_origin_filenames : "confirmed names"
    file_filenames ||--o{ file_origin_filenames : "name"
    files ||--o{ rename_events : "successful renames"
```

The diagram shows foreign-key relationships, not automatic inference.

## 1. Videos and composition

### `videos`

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Permanent video number used in `v42` tags |
| `name` | text | Nonblank; titles need not be unique |
| `notes` | text? | Content description, including optional source-time observations |
| `clip_classification` | text | `unknown`, `clip`, `not_clip`; default `unknown` |
| `source_video_id` | integer FK → videos? | Optional source of a clip; no self-reference |
| `revision` | integer | Positive; default 1 |

Database checks: `source_video_id IS NULL OR clip_classification = 'clip'`; source cannot equal `id`. The rules for changing a clip's classification are in [DESIGN.md](DESIGN.md#clips). Placeholder source videos are ordinary videos with minimal information; no placeholder flag is needed.

Index `source_video_id` for reverse clip lookup. No separate compilation flag: composition is optional, and a title/notes can describe a compilation before components are known.

### `unwanted_videos`

| Column | Type | Meaning / constraint |
|---|---|---|
| `video_id` | integer PK, FK → videos | Video marked as not wanted; CASCADE |

A row marks the video as [not wanted](DESIGN.md#videos-not-wanted); removing the mark deletes it. Kept in a table of its own so adding it needed no rebuild of `videos`. It counts as a field of the video: setting or removing it is an ordinary video edit that increments the video's revision.

### `video_components`

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Identity of this occurrence |
| `video_id` | integer FK → videos | Combined video |
| `component_video_id` | integer FK → videos | Included video |
| `position` | integer | Nonnegative playback order |
| `notes` | text? | Excerpt or edit description for this occurrence |

`UQ(video_id, position)` and `CHECK(video_id <> component_video_id)`. There is deliberately no uniqueness constraint on `(video_id, component_video_id)`: repeated excerpts are allowed. Index `component_video_id` for reverse lookup.

Positions need not be contiguous. Reordering is one transaction; use temporary unused positive positions before assigning final positions to avoid transient uniqueness conflicts. Preserve occurrence IDs and notes.

## 2. Files and technical metadata

### `files`

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Catalog file identity |
| `video_id` | integer FK → videos? | Assignment; independent of fingerprint completeness |
| `hash_algorithm` | text? | Initially only `blake3` |
| `full_hash` | text? | Full lowercase hexadecimal digest, exactly 64 characters |
| `byte_size` | integer? | Nonnegative; zero is a known size |
| `assessment` | text | `unreviewed`, `kept`, `needs_upgrade`, `superseded`, `rejected`; default `unreviewed` |
| `derivation_type` | text? | `reencode`, `remux`, `clip_extraction`, `assembly`, `other_unknown` |
| `notes` | text? | File-specific observations |
| `flaws` | text? | Free text, retained regardless of assessment |
| `duration_us` | integer? | Nonnegative duration in integer microseconds; NULL when unknown |
| `container` | text? | Normalized container identifier |
| `video_codec` | text? | Codec identifier, not encoder claim or filename label |
| `width`, `height` | integer? each | Positive whole-pixel dimensions in final display orientation/proportions, present together |
| `scan_type` | text? | `progressive` or `interlaced`; NULL means unknown |
| `bitrate_bps` | integer? | Positive overall file bitrate in bits per second, including all streams and container overhead |
| `revision` | integer | Positive; default 1 |

Database constraints:

- Algorithm and hash are either both NULL or both present. Present values must have the supported algorithm and digest format. Size may be independently known or unknown.
- `UQ(hash_algorithm, full_hash, byte_size)` enforces complete fingerprint uniqueness. SQLite permits multiple entries with a NULL key component, so provisional records can coexist. Never treat them as exact duplicates.
- Numeric bounds, paired-field nullability, and enum membership have explicit checks. Pydantic additionally rejects nonfinite numbers and invalid input types.

Provisional status is computed from missing hash or size, not stored. A complete fingerprint can remain unassigned to a video, and is immutable through ordinary metadata edits. When it may be corrected, and when a provisional record may be completed or merged, is defined in [DESIGN.md](DESIGN.md#identification-workflow). Those actions revalidate the fingerprint, expected revision, and uniqueness inside the write transaction, increment the file revision, and save a retry receipt atomically.

Primary stream metadata stays on the file; there is no table of streams. How the stream is selected and its final width and height computed is in [DESIGN.md](DESIGN.md#file-and-fingerprint); encoded dimensions, pixel aspect ratio, and rotation are temporary inspection inputs, not database columns or retained API metadata. Treat codec, width, height, and scan type as a coherent metadata group when reviewing conflicts; do not fill fields from a conflicting stream selection.

Index `video_id`, `assessment`, `duration_us`, and `full_hash`. The fingerprint unique index serves exact fingerprint lookup. It does not serve hash-prefix lookup, whose queries leave out `hash_algorithm`, the first column of the index; the index on `full_hash` does. Those queries compare a range (`>= prefix AND < prefix + "g"`), because SQLite does not use the index for `LIKE`, which ignores case. Prefix hints must still be verified against the full fingerprint. No stored identity-tag string or prefix length is necessary: tags are generated from current data and the selected filename ([Identity tags](DESIGN.md#identity-tags)).

### `file_video_streams`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer PK, FK → files | Owner; CASCADE |
| `byte_size` | integer | Positive total size of the primary video stream's packets, without audio or container overhead |

A file has no row until a collection that read it in full measures the stream. The size is compared to find other files with the same encode ([possible matches](DESIGN.md#identification-workflow)). It is kept in a table of its own so that adding it (`0007`) needed no rebuild of `files`; the API returns it with the file's other technical metadata.

### `file_additions`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer PK, FK → files | Owner; CASCADE |
| `added_at` | timestamp | Server time when the file record was created |
| `estimated` | integer | 0 or 1; 1 when `0012` took the date from the file's earliest origin |

Written once, with the file, and never changed: it is not an encounter time. Files from before `0012` that had no origin have no row. It is kept in a table of its own so that adding it needed no rebuild of `files`. The dates are only shown; to order files by when they were added, use their IDs, which cover every file.

### `file_parents`

| Column | Type | Meaning / constraint |
|---|---|---|
| `child_file_id` | integer FK → files | Derived output |
| `parent_file_id` | integer FK → files | Exact input |

Composite PK `(child_file_id, parent_file_id)` prevents duplicate inputs. `CHECK(child_file_id <> parent_file_id)` rejects self-links. Index `parent_file_id` for descendants and replacement checks. Both foreign keys restrict deletion.

The service enforces the derivation types and parent limits of [DESIGN.md](DESIGN.md#file-ancestry) on type edits, relationship edits, and merges.

### `file_detection_sets`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer PK, FK → files | Owner; a file has at most one set, and none until a collection records one |
| `probe_version` | integer NULL | Positive version of the collector's probe checks last stored for the file; NULL while they never ran |
| `probe_complete` | integer NULL | 1 when every probe check of that version ran, 0 when some could not; NULL exactly when `probe_version` is |
| `read_version` | integer NULL | Positive version of the collector's read checks (those that need a full read) last stored for the file; NULL while they never ran |
| `read_complete` | integer NULL | 1 when every read check of that version ran, 0 when some could not; NULL exactly when `read_version` is |

At least one group's version is set. Each `file_detections` row belongs to the group of its code (`CODE_GROUPS` in `videx_contracts.detections`). Migration `0005` split the single `detector_version` and `complete` into the two groups, giving each existing set's values to both.

### `file_detections`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer FK → file_detection_sets | Owner set, and so its file: a detected issue cannot exist without a set |
| `code` | text | One of `unreadable`, `zero_filled_blocks`, `truncated`, `timestamp_gaps`, `missing_fragments`, `continuity_breaks`, `repeated_video`, `audio_missing`, `audio_video_length_mismatch`, `mixed_interlacing`, enforced by CHECK; adding a code needs a migration that rebuilds the table (`0003` added `timestamp_gaps`, `0004` `missing_fragments` and `continuity_breaks`, `0008` `unreadable`, `0009` `repeated_video`) |
| `details` | text | Valid JSON (CHECK): an object of the few values behind the detection, in the shape the [API contracts](API.md#1-transport-and-common-types) define, stored compactly with sorted keys; `{}` when there are none |
| `dismissed` | integer | 0 or 1; default 0 |

Composite PK `(file_id, code)`: a file has each code at most once, and a check that finds several places reports them in one row's details. Index `(code, dismissed)` for filtering files by detected issue.

Keeping the version and completeness in their own table, rather than on `files`, lets the migration add them without rebuilding `files`, and its foreign key enforces that rows belong to a set. Only collection writes these rows. It replaces a set and its rows together in its write transaction, under the rules in DESIGN.md ([Detected issues](DESIGN.md#detected-issues)), which also decide which dismissals are kept. Any change to the set or a dismissal increments the file revision. Deleting a file cascades to its set and rows. Details hold derived numbers and short strings only, never paths, filenames, or raw inspection output.

## 3. Origins and encountered filenames

Agreed representation: share the exact origin locator, but keep descriptive information on each file association, so that editing one file's origin notes or label never changes another's. What an origin is, and when two are the same, is defined in [DESIGN.md](DESIGN.md#origins-and-filenames).

### `origins`

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Locator identity |
| `kind` | text | `website`, `url`, or `magnet`; enforced by CHECK |
| `value` | text | Nonblank website name, full web URL, or full magnet link after surrounding whitespace trimming |

`UQ(kind, value)` with case-sensitive comparison for every kind. Links are stored in full, exactly as given. A magnet link is origin information, not the file's BLAKE3 fingerprint.

Locator rows are immutable while referenced. Correcting an origin switches the one association to a new or existing locator ([API contracts](API.md#origin-associations)).

### `origin_warnings`

| Column | Type | Meaning / constraint |
|---|---|---|
| `origin_id` | integer PK, FK → origins | Warned locator; CASCADE |
| `warning` | text | Nonblank after trimming (CHECK); stored without surrounding whitespace |
| `updated_at` | timestamp | Server time the warning was last set or changed |

At most one warning per origin, shown with every file associated with it ([Origin warnings](DESIGN.md#origin-warnings)). Unlike labels and notes it belongs to the locator, not an association, and it is kept in a table of its own so the locator row stays immutable and adding it (`0006`) needed no table rebuild. Clearing a warning deletes its row. It is edited only from the browser catalog, under the `web.origin.warning.v1` receipt kind; the command carries the warning the page showed, and a save is refused with `origin_warning_conflict` when the stored one differs.

### `file_origins`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer FK → files | Association owner |
| `origin_id` | integer FK → origins | Locator |
| `label` | text? | Optional readable website or release description, for any origin kind |
| `notes` | text? | Details specific to this association |
| `added_at` | timestamp | Server time when association was created |

Composite PK `(file_id, origin_id)`; reverse index on `origin_id`. A label never participates in locator identity.

Repeat collection reuses the association without updating `added_at`. Different supplied labels or notes must be reviewed, not overwritten. On merge, retain the earlier association date for duplicate associations and explicitly resolve conflicting details.

### `file_filenames`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer FK → files | Owner |
| `filename` | text | Nonempty basename including extension when present |

Composite PK `(file_id, filename)` with case-sensitive comparison. No dates, counters, or origin inference. Different case is a distinct encountered name even if the current filesystem treats the names as equivalent. An optional filename search index can be added after choosing a matching strategy; a plain index will not solve arbitrary fuzzy matching.

### `file_origin_filenames`

Columns: `file_id`, `origin_id`, `filename`, all required; composite PK on all three.

- Composite FK `(file_id, origin_id)` → `file_origins`.
- Composite FK `(file_id, filename)` → `file_filenames`.

These foreign keys ensure that a confirmed origin/name association always belongs to the same file. Multiple names per origin and multiple origins per name are allowed. Add a reverse index on `(file_id, filename)`. Only create these rows when the user supplies or confirms the association.

## 4. Successful rename history

### `rename_events`

| Column | Type | Meaning / constraint |
|---|---|---|
| `event_id` | text PK | Collector-generated UUID, retained for retries |
| `file_id` | integer FK → files | Current owner, redirected during a merge |
| `previous_filename` | text | Exact prior basename |
| `new_filename` | text | Exact successful destination basename |
| `completed_at` | timestamp | Collector-reported completion time |

Require different nonempty names. Index `(file_id, completed_at, event_id)` for history. Events with identical names or times may still represent separate successful actions; only event identity deduplicates them. Both names are inserted into `file_filenames` in the same transaction; neither is automatically associated with an origin.

Restoration is another successful rename event. There is no prepared-rename table or persistent collector queue.

## 5. Operational records

### `operation_receipts`

| Column | Type | Meaning / constraint |
|---|---|---|
| `operation_id` | text PK | Client-generated UUID for one logical mutation |
| `operation_kind` | text | Versioned operation name |
| `request_digest` | text | SHA-256 of canonical validated request, including kind/version |
| `result_json` | text | Minimal versioned result needed to acknowledge a retry |

Which commands get a receipt, when it is looked up, and what a replay returns are defined in the [API contracts](API.md#3-mutation-acknowledgments-retries-and-revisions). In the database, the receipt is created in the same transaction as the successful mutation, so none remains after rollback, and concurrent retries serialize through the write transaction and PK uniqueness.

Receipts are operational deduplication records, kept indefinitely, not an encounter log or general audit trail: store neither raw request bodies nor per-encounter timestamps. No foreign keys from historical result JSON: deleting a record must not permit an old retry to recreate it.

Because every catalog change adds a receipt, the latest one also tells whether the catalog changed: the server keeps its index of possible matches in memory until there is a newer receipt. A change to the catalog must therefore never be saved without one.

### `ignored_phrases`

[Phrases left out](DESIGN.md#ignored-phrases) of possible matches and of the name suggested for a new video.

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Phrase number, never reused, so an old page cannot remove another phrase |
| `phrase` | text UQ | As entered, without surrounding whitespace; nonblank |
| `added_at` | timestamp | When it was added |

The application refuses a phrase equivalent to a listed one; the unique constraint covers only the exact text. Changes get receipts like any catalog change, which also makes the server load its index of possible matches again.

### `review_queues`

[Saved queues](DESIGN.md#catalog-views) of the browser catalog, for going through a list one by one.

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Queue number, never reused, so an old address cannot open another queue |
| `kind` | text | `unidentified` (files) or `compare` (videos), enforced by CHECK |
| `list_query` | text | The list's search, filters and sort, as its page's query string |
| `item_ids_json` | text | JSON array of file or video numbers, in the list's order |
| `created_at` | timestamp | When the queue was started |

A queue is written once and always read whole, so its items are one JSON value rather than rows. They are not foreign keys: the numbers of deleted records are never reused, so a deleted item simply no longer matches the list. Starting a queue deletes all but the latest 200. Queues are working state, not catalog data: no receipts, no revisions, and nothing lost when they are deleted.

## 6. Enforcement and transaction boundaries

| Rule | Enforcement |
|---|---|
| Complete fingerprint uniqueness | Database unique constraint |
| Valid enums, paired fields, numeric bounds, direct self-links | Database checks plus input validation |
| Filename/origin association belongs to one file | Composite foreign keys |
| Manual entry has filename, origin, or full hash | Service checks final aggregate at creation and when removing its last qualifying detail |
| Collector save has complete fingerprint and filename | Dedicated request validation and service |
| Parent limits and derivation type | Service inside write transaction |
| File and mixed video graph cycles | Service inside write transaction |
| Metadata and merge conflicts | Explicit preview/resolution; service checks current state |
| Detected-issue set replacement | Service inside the collection write transaction; never a conflict |
| Multi-record assessment changes | Single service transaction |
| Retry safety | Receipt and changes committed together |

Start mutations that read state to make decisions with `BEGIN IMMEDIATE`, before those reads. This serializes graph validation, uniqueness decisions, and mutation against other writers. Use short transactions and a bounded busy timeout; never hold one during hashing, media inspection, a network request, or user confirmation. Integrate transaction start explicitly with SQLAlchemy rather than issuing it after an implicit transaction has already started. [SQLite transaction semantics](https://www.sqlite.org/lang_transaction.html).

Cycle checks use directed edges:

- File graph: child → parent.
- Video graph: combined video → component, and clip → source, in one combined graph.

For a proposed edge A → B, reject when B can already reach A. Validate the final graph for multi-edge edits and merges, not only edges against the original graph. Use a recursive query or in-memory traversal with a visited set; repeated components are distinct occurrences but a single edge for reachability.

### Preview confirmation

Ordinary edits submit the expected owner revision. Complex actions submit a server-generated signed preview token. What a token covers, when it expires, and why receipts are checked first are defined in the [API contracts](API.md#7-preview-and-confirmation-protocol), with the state each operation depends on in [section 9](API.md#9-state-dependencies-and-atomicity-summary).

Recompute that state and the proposal inside the write transaction before applying it. Tokens are temporary protocol data, not database records.

Catalog checks cannot lock a remote local rename into the transaction. Preserve the accepted check/rename/report sequence and race limitation from DESIGN.md.

### Mutation recipes

Each recipe is one write transaction. It checks the receipt first, then any submitted revision or reviewed proposal (a rename report has neither), and saves its receipt with the changes; any failure rolls all of it back. The rules each one applies are in DESIGN.md.

1. **Collect one file:** validate complete fingerprint; find or insert exact file; preserve existing assessment/assignment; add distinct filename and confirmed origin information; fill compatible empty metadata; apply any supplied detected-issue set. If conflicting values need review before saving, keep the proposal in collector memory and resubmit after confirmation. Do not partially persist the submitted aggregate.
2. **Replace with** ([rules](DESIGN.md#assessment-and-replacement)): require the same non-NULL video assignment; save every status change of the proposal together.
3. **Keep encode and supersede source:** require re-encode and a known direct parent; set child kept and parent superseded together.
4. **Merge provisional into complete** ([rules](DESIGN.md#identification-workflow)): union filenames/origins/confirmed name associations; keep the survivor's detected issues (a provisional record has none) and apply an included collection's set; write the resolved fields; redirect rename events and incoming/outgoing parent links; deduplicate links; validate the final graph and limits; delete provisional record only after references are moved.
5. **Merge duplicate video** ([rules](DESIGN.md#merging-duplicate-videos)): reassign files, clip-source links, and incoming component entries to the survivor; move the duplicate's component entries when the survivor has none, otherwise delete them as identical; fill the survivor's empty values and mark it not wanted if either was; bump every changed record's revision; delete the duplicate; validate the final video graph.
6. **Report successful rename:** validate submitted file identity and event; insert both names and event.
7. **Dismiss or restore a detected issue:** require that the file currently has the code; set `dismissed`; increment the revision only if it changed.

## 7. Deletion policy

- What blocks a deletion, and what a deletion removes, is defined in [DESIGN.md](DESIGN.md#relationship-safeguards). Do not silently clear incoming references.
- A record's own detail rows are owned data, not independent dependents: they go with it, after the incoming-dependency checks.
- File-parent links use RESTRICT on both ends: explicitly remove the deleted file's outgoing parent links within the deletion transaction. Incoming links must already be resolved by the user.
- Owner foreign keys on owned detail tables use CASCADE; component target and origin locator foreign keys use RESTRICT. Composite name/origin association foreign keys use CASCADE when that association is explicitly removed.
- An origin locator can be deleted only when unreferenced. Removing a file-origin association removes its confirmed name links, but retains encountered filenames.
- No ORM cascade may delete related videos or parent/child files. Preserve retry receipts through deletion.

## 8. Infrastructure and configuration

Alembic's version table is managed by Alembic. The API key remains deployment configuration, not a catalog field.

### `browser_sessions`

| Column | Type | Meaning / constraint |
|---|---|---|
| `token_digest` | text PK | Digest of a cryptographically random session token; never store the raw token |
| `credential_generation` | text | Server-managed credential generation under which sign-in occurred |
| `created_at` | timestamp | Server sign-in time |
| `expires_at` | timestamp | Exactly seven days after sign-in; later than `created_at` |

Index `expires_at` for cleanup; expiration takes effect without it. Logout deletes the session row. Expired or revoked sessions may be removed; indefinite retry-receipt retention does not apply to sessions. No user/account table is needed.

Session lifetime, cookies, CSRF protection, and how `credential_generation` is derived from the configured API key are defined in the [API contracts](API.md#2-authentication-and-browser-boundary). Because it is derived, an API-key change invalidates sessions across restarts without a counter or other persisted state, and the 32-character minimum makes the stored digest impractical to reverse. Do not store the API key in a session row.

Initial resolution-table storage: versioned server configuration rather than catalog tables. Include its effective digest in rename-preview validation. Deployment backups must cover that configuration as well as the database. No settings editor or general-purpose key/value table is introduced here.

## 9. Agreed decisions

A record of what was decided and when. The rules are in the linked sections.

| Decision | Agreed | Rules |
|---|---|---|
| Clip classification is an explicit `unknown` / `clip` / `not_clip`, never set from a filename tag | 2026-11-13 | [Clips](DESIGN.md#clips) |
| Origins share an immutable kind/value, with labels, notes, and dates on each file association; no torrent-aware deduplication; only files have origins | 2026-11-13 | [Origins and filenames](DESIGN.md#origins-and-filenames) |
| Duration in integer microseconds, overall bitrate in bits per second, and only final display `width` / `height` for dimensions | 2026-11-13 | [File and fingerprint](DESIGN.md#file-and-fingerprint) |
| Deletion is blocked by incoming dependencies and removes only the record's own details | 2026-11-13 | [Relationship safeguards](DESIGN.md#relationship-safeguards), section 7 |
| Compact retry receipts are kept indefinitely, also after record deletion | 2026-11-13 | [Atomicity and connection failures](DESIGN.md#atomicity-and-connection-failures), [API section 3](API.md#3-mutation-acknowledgments-retries-and-revisions) |
| Fingerprint correction is an explicit previewed action; previews are signed and expire after 30 minutes | 2026-11-13 | [Preview validity](DESIGN.md#preview-validity), [API section 7](API.md#7-preview-and-confirmation-protocol) |
| Browser sessions are random tokens with server-side records, for seven days | 2026-11-13 | [Access and credentials](DESIGN.md#access-and-credentials), [API section 2](API.md#2-authentication-and-browser-boundary) |
| A provisional record whose known hash or size contradicts the complete fingerprint blocks completion and merge | 2026-11-21 | [Identification workflow](DESIGN.md#identification-workflow) |
| Identity-tag prefixes are unique catalog-wide, hash-only provisional records included, and are looked up without the video number, so a tag with a stale video number still resolves | 2026-11-21 | [Identity tags](DESIGN.md#identity-tags) |
| The session credential generation is derived from the API key rather than persisted; no application-level sign-in rate limiting in v1 | 2026-11-21 | [API section 2](API.md#2-authentication-and-browser-boundary) |
| Metadata extraction, filename parsing, suggestion ranking, browser screens, and operational configuration are specified alongside their implementation | 2026-11-21 | [API section 12](API.md#12-follow-on-specifications) |
| Detected issues are coded rows separate from `flaws`, one set per file, replaced without review | 2026-12-08 | [Detected issues](DESIGN.md#detected-issues) |
| The detected-issue checks form two groups with their own versions, so that changing the checks found with media inspection does not make the collector read every file again | 2026-12-16 | [Detected issues](DESIGN.md#detected-issues) |

## 10. Implementation acceptance cases

Verify these with transaction-level tests, besides the behavior in [API contracts section 11](API.md#11-contract-acceptance-cases):

- Two complete identical fingerprints cannot coexist; hash-only provisional entries can. An unassigned complete file is valid.
- Repeated collection adds no duplicate names or origins.
- A confirmed origin/name pair cannot reference different files; the same locator can have different notes on different files.
- All three origin kinds work on files. Whitespace-only differences reuse a locator; different casing or magnet parameter order does not. Editing labels leaves locator identity and other associations unchanged.
- Repeated components are accepted; direct, indirect, and mixed clip/component cycles are rejected.
- Parent limits are enforced on link edits, type changes, and merge results, including concurrent graph mutations.
- Blocked deletion leaves all data unchanged; successful deletion never reuses the video number.
- A detected-issue code outside the list is refused by the CHECK constraint. Deleting a file removes its set and detected issues.
