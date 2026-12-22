# Videx — database schema

Status: agreed schema for the initial version; implemented in `packages/server/src/videx_server/db/models.py` with the initial Alembic migration. Detected issues were added by the `0002` migration, the `timestamp_gaps` code by `0003`, the `missing_fragments` and `continuity_breaks` codes by `0004`, the video stream size by `0007`, and the `unreadable` code by `0008`.

Last updated: 2026-12-22

This document translates [DESIGN.md](DESIGN.md) into tables, constraints, and transaction boundaries. The behavior in that document takes precedence. Agreed decisions are recorded in section 9. SQLAlchemy defines persistence models, Pydantic defines separate API contracts, and Alembic manages schema changes.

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
    files ||--o{ file_parents : "output"
    files ||--o{ file_parents : "input"
    files ||--o{ file_filenames : "known names"
    files ||--o| file_detection_sets : "detected-issue set"
    file_detection_sets ||--o{ file_detections : "detected issues"
    origins ||--o{ file_origins : "locator"
    files ||--o{ file_origins : "confirmed origin"
    file_origins ||--o{ file_origin_filenames : "confirmed names"
    file_filenames ||--o{ file_origin_filenames : "name"
    files ||--o{ rename_events : "successful renames"
```

The diagram shows foreign-key relationships, not automatic inference. A video assignment never creates an origin or parent association.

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

Database checks: `source_video_id IS NULL OR clip_classification = 'clip'`; source cannot equal `id`. A clip can have no known source. Changing a clip to another classification requires explicitly clearing its source in the same action. Placeholder source videos are ordinary videos with minimal information; no placeholder flag is needed.

Index `source_video_id` for reverse clip lookup. No separate compilation flag: composition is optional, and a title/notes can describe a compilation before components are known.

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

Provisional status is computed from missing hash or size, not stored. A complete fingerprint can remain unassigned to a video. A complete fingerprint is immutable through ordinary metadata edits. An explicit Correct fingerprint action may fix a manually entered hash or size mistake after a before/after preview and confirmation. The corrected fingerprint must remain complete and must not duplicate another record's complete fingerprint; block such a collision without merging. The action corrects a description of the same bytes, never repurposes a record for different collected bytes. Revalidate the fingerprint, expected revision, and uniqueness inside the write transaction, increment the file revision, and save a retry receipt atomically. Changing a collected file's bytes requires a separate file record. General merging of complete records remains out of scope. Completing a provisional record, or merging it into a complete one, requires any already-known hash or size to equal the complete fingerprint; a contradiction blocks the action until the provisional value is fixed by an ordinary edit.

Primary stream metadata stays on the file; there is no stream table. The collector selects the stream using DESIGN.md. Persist only width and height for dimensions. Encoded dimensions, pixel aspect ratio, and rotation are temporary inspection inputs used to obtain final display dimensions, not database columns or retained API metadata. Treat codec, width, height, and scan type as a coherent metadata group when reviewing conflicts; do not fill fields from a conflicting stream selection. Unsupported transformations leave width and height unknown. Manual dimension edits describe final display dimensions directly.

Index `video_id`, `assessment`, and `duration_us`. The fingerprint unique index serves exact fingerprint lookup. It does not serve hash-prefix lookup, whose queries leave out `hash_algorithm`, the first column of the index, and so read the whole table ([backlog](BACKLOG.md#index-files-by-hash-prefix)). Prefix hints must still be verified against the full fingerprint. Identity-tag prefix uniqueness is catalog-wide, among every record with a full hash, including hash-only provisional records. No stored identity-tag string or prefix length is necessary: generate tags from current data and preserve an already-valid longer prefix from the selected filename.

### `file_video_streams`

| Column | Type | Meaning / constraint |
|---|---|---|
| `file_id` | integer PK, FK → files | Owner; CASCADE |
| `byte_size` | integer | Positive total size of the primary video stream's packets, without audio or container overhead |

A file has no row until a collection that read it in full measures the stream. The size is compared to find other files with the same encode ([possible matches](DESIGN.md#identification-workflow)). It is kept in a table of its own so that adding it (`0007`) needed no rebuild of `files`; the API returns it with the file's other technical metadata.

### `file_parents`

| Column | Type | Meaning / constraint |
|---|---|---|
| `child_file_id` | integer FK → files | Derived output |
| `parent_file_id` | integer FK → files | Exact input |

Composite PK `(child_file_id, parent_file_id)` prevents duplicate inputs. `CHECK(child_file_id <> parent_file_id)` rejects self-links. Index `parent_file_id` for descendants and replacement checks. Both foreign keys restrict deletion.

The service enforces a non-NULL derivation type when links exist; at most one parent for re-encode, remux, and clip extraction; any number for assembly or other/unknown. These checks apply to type edits, relationship edits, and merges. Parent assignment never changes assessments.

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
| `code` | text | One of `unreadable`, `zero_filled_blocks`, `truncated`, `timestamp_gaps`, `missing_fragments`, `continuity_breaks`, `audio_missing`, `audio_video_length_mismatch`, `mixed_interlacing`, enforced by CHECK; adding a code needs a migration that rebuilds the table (`0003` added `timestamp_gaps`, `0004` `missing_fragments` and `continuity_breaks`, `0008` `unreadable`) |
| `details` | text | Valid JSON (CHECK): an object of the few values behind the detection, in the shape the [API contracts](API.md#1-transport-and-common-types) define, stored compactly with sorted keys; `{}` when there are none |
| `dismissed` | integer | 0 or 1; default 0 |

Composite PK `(file_id, code)`: a file has each code at most once, and a check that finds several places reports them in one row's details. Index `(code, dismissed)` for filtering files by detected issue.

Keeping the version and completeness in their own table, rather than on `files`, lets the migration add them without rebuilding `files`, and its foreign key enforces that rows belong to a set. A set and its rows are replaced together in the collection write transaction under the rules in DESIGN.md ([Detected issues](DESIGN.md#detected-issues)). A replacement keeps `dismissed` for codes in both the old and new sets. Any change to the set or a dismissal increments the file revision. Deleting a file cascades to its set and rows. Details hold derived numbers and short strings only, never paths, filenames, or raw inspection output. Only collection writes these rows; manual entry, metadata edits, and fingerprint correction leave them unchanged, and a provisional record has none.

## 3. Origins and encountered filenames

Agreed representation: share the exact origin locator, but keep descriptive information on each file association. Videos have no origins. This avoids one file's origin notes or readable label being silently changed by editing another file. Sharing a locator says nothing about content identity. All three kinds can be attached to a file; a release-page URL and magnet link are separate origins.

### `origins`

| Column | Type | Meaning / constraint |
|---|---|---|
| `id` | integer PK | Locator identity |
| `kind` | text | `website`, `url`, or `magnet`; enforced by CHECK |
| `value` | text | Nonblank website name, full web URL, or full magnet link after surrounding whitespace trimming |

`UQ(kind, value)` with case-sensitive comparison for every kind. Preserve full links, including query parameters, parameter order, casing, and trailing slashes. Do not infer equivalence between kinds or normalize different links together. Different magnet links remain distinct even if they refer to the same torrent; torrent-aware deduplication is outside the initial scope. A magnet link is origin information, not the file's BLAKE3 fingerprint.

Locator rows are immutable while referenced. Correcting an origin switches the relevant association to a new or existing locator, with explicit conflict resolution if that file already has it. Other files are unaffected.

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

Restoration is another successful rename event. Its selectable destination must come from the file's recorded history. Proposed and failed renames never create events. There is no prepared-rename table or persistent collector queue.

## 5. Retry receipts

### `operation_receipts`

| Column | Type | Meaning / constraint |
|---|---|---|
| `operation_id` | text PK | Client-generated UUID for one logical mutation |
| `operation_kind` | text | Versioned operation name |
| `request_digest` | text | SHA-256 of canonical validated request, including kind/version |
| `result_json` | text | Minimal versioned result needed to acknowledge a retry |

Create the receipt in the same transaction as a successful mutation. No receipt remains after rollback. Same ID and digest returns the saved acknowledgment; same ID with different input is a conflict. Concurrent retries serialize through the write transaction and PK uniqueness.

Use receipts for every catalog mutation, including ordinary creates, edits, and deletes as well as collector saves, rename reports, merges, and assessment commands. Previews and pre-rename checks create none. A rename report can use its event UUID as its operation ID. Receipt lookup happens before stale-preview validation or resolving records removed by a completed merge. A repeated request acknowledges the original operation, not the current state; clients refresh current records separately.

Keep receipts indefinitely for the initial version; retention limits require an explicit retry-expiry contract. Store neither raw request bodies nor per-encounter timestamps. Receipts are operational deduplication records, not an encounter log or general audit trail. No foreign keys from historical result JSON: deleting a record must not permit an old retry to recreate it.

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

Ordinary edits submit the expected owner revision. Complex actions submit a server-generated signed proposal token covering operation parameters and relevant state. Recompute that state and proposal inside the write transaction before applying it. Tokens are temporary protocol data, not database records.

Preview tokens expire 30 minutes after server issuance and identify exactly the reviewed operation, including its parameters and relevant state. Check signature, expiry, and current relevant state before starting a new operation; a changed or expired preview requires a refreshed preview and explicit confirmation. This applies to replacement, keep encode and supersede source, file and video merges, fingerprint correction, provisional completion, reviewed collection, normal rename, and filename restoration. Each local rename must pass its pre-rename check; a long batch pauses before the next rename if its preview has expired. Previously completed renames remain completed.

Authenticate requests and check completed-operation receipts before rejecting a retry for preview expiry. Expiry must not prevent acknowledging an already-completed operation or recording a rename that already succeeded locally. Reporting a successful rename is distinct from authorizing a new local rename; never repeat or undo the local rename because its reporting token has expired. The [API contracts](API.md#7-preview-and-confirmation-protocol) define token encoding and signing-key configuration.

- Replacement includes the old and replacement files, direct parent, and all relevant direct-child links/statuses. A newly added sibling must invalidate the old preview even if the old file revision did not change.
- Fingerprint correction includes the current fingerprint, file revision, and exact proposed complete fingerprint; recheck uniqueness inside the write transaction.
- Merge includes both records, owned details, incoming/outgoing relationships, and conflict resolutions. Revalidate the resulting graphs and parent limits at commit.
- Video merge includes both videos with their component lists, and the revisions of every file assigned to the duplicate, every clip using it as a source, and every video listing it as a component. A newly assigned file or new reference invalidates the preview.
- Normal rename rechecks the fingerprint, assignment, clip classification, relevant metadata, naming configuration, and hash-prefix uniqueness. Restoration rechecks record and historical-name validity. Assessment changes alone invalidate neither.

Catalog checks cannot lock a remote local rename into the transaction. Preserve the accepted check/rename/report sequence and race limitation from DESIGN.md.

### Mutation recipes

1. **Collect one file:** validate complete fingerprint; check receipt; find or insert exact file; preserve existing assessment/assignment; add distinct filename and confirmed origin information; fill compatible empty metadata; require review for replacements of conflicting values; apply any supplied detected-issue set by its replacement rule, which never requires review; save receipt; commit. If review is needed before saving, keep the proposal in collector memory and resubmit after confirmation. Do not partially persist the submitted aggregate.
2. **Replace with:** check receipt; validate reviewed proposal and same non-NULL video assignment; plan old rejected/replacement kept; apply the direct-parent rule against final statuses; save all changes and receipt together. Never walk farther up ancestry.
3. **Keep encode and supersede source:** check receipt; require re-encode and a known direct parent; validate reviewed state; set child kept and parent superseded together. Keeping both is a separate explicit choice.
4. **Merge provisional into complete:** check receipt; verify user confirmation, completeness and surviving fingerprint; union filenames/origins/confirmed name associations; keep the survivor's detected issues (a provisional record has none) and apply an included collection's set by its replacement rule; resolve all field conflicts; redirect rename events and incoming/outgoing parent links; deduplicate links; validate the final graph and limits; delete provisional record only after references are moved; save receipt; commit. Any failure rolls back the entire merge.
5. **Merge duplicate video:** check receipt; require two distinct videos and user confirmation; block on links between the two videos and on conflicting notes, clip classification, source video, or component lists; reassign files, clip-source links, and incoming component entries to the survivor; move the duplicate's component entries when the survivor has none, otherwise delete them as identical; fill the survivor's empty values; bump every changed record's revision; delete the duplicate; validate the final video graph; save receipt; commit. Any failure rolls back the entire merge.
6. **Report successful rename:** check receipt; validate submitted file identity and event; insert both names and event; save receipt; commit. Retry reporting without repeating the local rename. Do not retroactively reject a completed rename solely because assessment changed after it ran.
7. **Dismiss or restore a detected issue:** check receipt; check the expected file revision; require that the file currently has the code; set `dismissed`; increment the revision only if it changed; save receipt; commit.

## 7. Deletion policy

- Block deleting a video referenced by a file, another clip's source link, or a component entry. Block deleting a file referenced as another file's parent. Do not silently clear these references.
- Agreed behavior: a record's own detail rows are owned data, not independent dependents. After incoming-dependency checks, deleting a video removes its own component entries; deleting a file removes its names, origin associations, rename events, detected issues, and outgoing parent links. Related videos/files and origins used by other records remain intact. Catalog deletion never deletes local files or reuses video numbers.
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

Index `expires_at` for cleanup. Authentication checks expiration and the current credential generation on every request; cleanup is not required for expiration to take effect. Logout deletes the session row and clears the browser token. Expired or revoked sessions may be removed; indefinite retry-receipt retention does not apply to sessions. No user/account table is needed.

Changing the configured API key must advance the active credential generation and invalidate all existing sessions, including after a server restart. The generation is derived from the configured key itself: lowercase hex HMAC-SHA-256 keyed by the API key over the fixed label defined in the [API contracts](API.md#2-authentication-and-browser-boundary). Authentication compares the session's value with the one derived from the current key, so a key change invalidates sessions across restarts without a counter or other persisted state. The key must be at least 32 characters, making the stored digest impractical to reverse. Do not store the API key in a session row or send it back to the browser after sign-in.

Issue the random token in a browser cookie with HttpOnly and SameSite protection, using Secure for HTTPS deployments. Protect state-changing browser requests against CSRF, including sign-in and logout. Direct HTTP support remains as specified in DESIGN.md; cookie and reverse-proxy configuration must distinguish that from HTTPS deployment. Session expiration is absolute, not renewed by activity. Collector requests continue to use API-key authentication.

Initial resolution-table storage: versioned server configuration rather than catalog tables. Include its effective digest in rename-preview validation. Deployment backups must cover that configuration as well as the database. No settings editor or general-purpose key/value table is introduced here.

## 9. Agreed decisions

1. **Clip classification — agreed 2026-11-13:** explicit `unknown` / `clip` / `not_clip`, defaulting to `unknown`. The interface can show Unknown / Yes / No. Filename tags do not automatically classify videos; a source link requires `clip` and must be explicitly removed when changing to another classification.
2. **Origin representation — agreed 2026-11-13:** website name, web URL, or magnet link; shared immutable kind/value with optional labels, notes, and added dates on each file association. All values compare exactly and case-sensitively after surrounding whitespace trimming. Preserve link parameters and their order; no torrent-aware deduplication. Only files have origins.
3. **Metadata units — agreed 2026-11-13:** duration uses nonnegative integer microseconds, displayed as a readable duration; unknown duration remains NULL. Bitrate describes the overall file in bits per second. Only `width` / `height` dimension fields are stored, as positive whole-pixel integers. Separate encoded/display dimensions, aspect-ratio fields, and rotation fields are removed. Width/height describe final display dimensions to preserve existing resolution/orientation tagging behavior, with aspect ratio and rotation applied only during inspection. Round the final results once to the nearest whole pixel, with exact halves rounded up; do not round intermediate calculations. Manual dimension input must be positive integers. Duration extraction precedence and unusual rotation handling are specified in the `videx_collector.inspection` module docstring.
4. **Deletion behavior — agreed 2026-11-13:** block incoming content dependencies until the user explicitly removes or changes them. Remove the deleted record's own detail rows and outgoing links in the deletion transaction, preserving related records and shared origins. Catalog deletion never deletes local files or reuses video numbers; rejection retains the catalog record and its history.
5. **Retry retention — agreed 2026-11-13:** keep compact receipts indefinitely for the initial version, including after catalog-record deletion, so old retries acknowledge the original operation rather than recreating deleted data. Store operation identity, request digest, and minimal result, not paths, full requests, or encounter timestamps. This accepts gradual database growth; future retention limits require an explicit retry-expiry contract. Canonical request serialization and result versions are defined in the [API contracts](API.md#3-mutation-acknowledgments-retries-and-revisions).
6. **API behavior — agreed 2026-11-13:** complete-fingerprint correction uses an explicit previewed action for manual-entry mistakes; block collisions with another complete record; never substitute different collected bytes or silently merge. Browser sessions use random tokens and server-side records, expire seven days after sign-in, revoke immediately on logout, and are invalidated by API-key changes. The browser does not retain the API key after sign-in; protect browser mutations against CSRF. Server-signed previews expire after 30 minutes and require current-state validation; expiry requires renewed confirmation before a new operation but never blocks completed-operation retries or reporting successful local renames. Exact request/response shapes, token encoding, and signing-key configuration are defined in the [API contracts](API.md).
7. **Provisional fingerprint contradictions — agreed 2026-11-21:** completion and provisional merge are blocked with `fingerprint_mismatch` when the record's known hash or size differs from the complete fingerprint. A mistaken manual value is first fixed by an ordinary edit that keeps the record provisional.
8. **Identity-tag prefix scope — agreed 2026-11-21:** prefixes are unique catalog-wide among records with a full hash, including hash-only provisional records. Lookup by prefix does not require a video number, so a stale video number still resolves.
9. **Session credential generation — agreed 2026-11-21:** derived from the configured API key by HMAC-SHA-256 over a fixed label rather than persisted state. API keys must be at least 32 characters and are compared in constant time. No application-level sign-in rate limiting in v1.
10. **Deferred specifications — agreed 2026-11-21:** metadata extraction mapping, filename parsing, suggestion ranking, browser screens, and operational configuration are specified alongside their implementation, as listed in [API contracts section 12](API.md#12-follow-on-specifications).
11. **Detected issues — agreed 2026-12-08:** defects the collector finds are stored as coded rows in `file_detections` under a `file_detection_sets` row per file, separate from the user's free-text `flaws`, which no automatic process writes. One set per file, tagged with the version of each group of the collector's checks that ran and whether every check of it ran, and replaced group by group without review by the rules in DESIGN.md: a complete run gives way only to a complete run from a newer version (two groups with their own versions since 2026-12-16, so that changing the checks found with media inspection does not make the collector read every file again). The user can only dismiss a detected issue. Codes are a fixed list shared by the collector and the server through the contracts package; the collector and server are released together.

## 10. Implementation acceptance cases

When implementing the schema and services, verify these behaviors with transaction-level tests:

- Two complete identical fingerprints cannot coexist; hash-only provisional entries can. An unassigned complete file is valid.
- Correcting a manually entered complete fingerprint requires a current confirmed preview; a collision with another complete record leaves both unchanged. A lost-response retry acknowledges the correction without applying it again.
- Repeated collection preserves assessment and adds no duplicate names/origins; a lost-response retry returns the committed result.
- A confirmed origin/name pair cannot reference different files; the same locator can have different notes on different files.
- All three origin kinds work on files. Whitespace-only differences reuse a locator; different casing or magnet parameter order does not. Editing labels leaves locator identity and other associations unchanged.
- Repeated components are accepted; direct, indirect, and mixed clip/component cycles are rejected.
- Parent limits are enforced on link edits, type changes, and merge results, including concurrent graph mutations.
- Replacing with a sibling keeps an eligible parent superseded; replacing with the parent keeps that parent; no ancestor propagation occurs.
- A merge that creates a cycle or conflicting parent count rolls back without losing either record or history.
- A repeated rename report creates one event, while a later identical rename action with a new event ID creates a separate event.
- Concurrent relevant changes invalidate previews, including a newly added sibling; restoration still works after an assessment-only change.
- Blocked deletion leaves all data unchanged; successful deletion never reuses the video number.
- Browser sessions expire seven days after sign-in without extension by activity, stop working immediately on logout, and are invalidated by API-key changes across restarts. CSRF checks cover sign-in, logout, and other browser mutations.
- A file's detected-issue set is replaced only as DESIGN.md allows, each group of checks on its own: a complete run never by an incomplete run or by one from the same or an older version, and a group a collection did not run not at all. A replacement keeps dismissals for codes in both runs and drops the rows of the group's codes no longer reported. Detected issues never cause a review or block a save, and a refused save stores none of them.
- A collection without detected issues leaves the stored set unchanged. A code outside the list is refused by the CHECK constraint. Deleting a file removes its set and detected issues.
- At 30 minutes, preview tokens cannot authorize new operations; changed relevant state invalidates even unexpired previews. Expiry pauses a rename batch before the next local rename, but does not block an authenticated completed-operation retry or successful local rename report.
