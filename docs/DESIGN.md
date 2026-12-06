# Videx — design

Last updated: 2026-12-06

Videx is a personal video catalog. It records which video each file is, the file's technical
properties, where it came from, and whether it is worth keeping. A record stays useful after the
file it describes has been deleted. Hosting and configuration are in
[deployment notes](DEPLOYMENT.md).

## Glossary

| Term | Meaning |
|---|---|
| Video | A piece of content, whatever its encoding, name or location. It can have many files or none yet. |
| File | One exact version of content: its bytes. Byte-identical copies share one file record; a re-encode or remux is another file. |
| Local copy | A file on some disk. Videx never stores where local copies are. |
| Fingerprint | BLAKE3 of the whole file (256 bits) and its byte size. It identifies bytes, not content. |
| Identity tag | A filename marker such as `[vx-v42-3fa9c1d2]`: a video number and the start of the file's hash. A hint, never proof. |
| Origin | Where a file came from: a site name, a page URL or a magnet link, as plain text. |
| Parent file | An exact input another file was made from, linked by hand. |
| Clip / source video | A clip is a video that is an excerpt; its optional source is the video it was taken from. |
| Combined video | A video made of other videos (parts, a compilation), listed in playing order. |

## Structure

- **Server** (`videx.server`): FastAPI on SQLite. It serves the collector a small JSON API and
  the browser plain HTML pages (Jinja, no JavaScript). One process owns the database.
- **Collector** (`videx.collector`): a PySide6 desktop app on the computer with the files. It
  hashes and inspects selected files, saves them in the catalog, renames them, and opens local
  copies in a player or a side-by-side viewer.
- **Shared** (`videx.wire`, `videx.tags`): the JSON both sides exchange, and identity-tag
  parsing. `lint-imports` keeps the server and collector from importing each other.

The collector sends fingerprints, technical metadata and filenames, never file contents or
folder paths. There is no offline queue: collecting needs the server.

### Access

One API key (at least 32 characters) protects everything. The collector sends it as
`Authorization: Bearer`; the collector keeps it in the system credential store, or for the
current session only when there is none (and says so). The browser signs in with the same key
and gets a cookie `{expiry}.{HMAC-SHA256(key, expiry)}` lasting seven days: HttpOnly,
SameSite=Lax, and Secure over HTTPS. Changing the key signs every browser out; nothing about
sessions is stored. A form posted from another site is refused (`Sec-Fetch-Site`, else
`Origin`), and redirects after a form only go to paths on the site itself.

## Data

SQLite, one file. Every transaction starts with `BEGIN IMMEDIATE`, so a check and the write
that depends on it never interleave with another request's. A browser request is one
transaction, committed before the response is sent.

| Table | Holds |
|---|---|
| `videos` | Number (never reused), name, notes, clip classification (`unknown`, `clip`, `not_clip`), source video. |
| `video_components` | A combined video's ordered list of component videos, each with optional notes. Repeats allowed. |
| `files` | Fingerprint, video, assessment, derivation type, notes, flaws, and technical metadata: duration (µs), container, video codec, width, height, scan type, overall bitrate. |
| `file_parents` | Parent links between files. |
| `file_filenames` | Every name a file has been seen with. |
| `file_origins` | Origins of each file, as text. |
| `rename_events` | Renames the collector performed: previous and new name, when, and an event ID. |

The schema version is SQLite's `user_version`. A catalog written by Videx 0.13 (Alembic
revision 0001) is rebuilt in place on first start, in one transaction. Origin labels, notes and
per-origin filenames, which have no column any more, are appended to the file's notes. Anything
that is not a Videx catalog, or comes from a newer Videx, is refused.

Unknown technical values stay empty, never zero or a guess. Width and height are the displayed
size: the primary video stream's pixel aspect ratio and rotation are applied, then rounded once.
The primary stream is the default video stream, else the first, never cover art. Scan type
comes from the stream's field order, else from the first decoded frames when they all agree.

## Collector API

All under `/api`, all needing the key. Unknown fields are refused and values are strictly typed
(`videx.wire`). Every call is safe to retry.

| Route | Does |
|---|---|
| `GET /api/info` | Server version. |
| `POST /api/collect` | Up to 100 files: fingerprint, filename, technical metadata, and one optional origin for the batch. Creates each unknown file, adds the name and origin, fills unknown metadata, and answers each file's number, video, assessment and warnings. Known values are never overwritten; a different value is a warning. |
| `GET /api/files?id=…` | Up to 100 files: video, assessment, fingerprint, names, and earlier names it can be restored to. |
| `POST /api/rename-plan` | The name the catalog proposes for one local copy: `rename`, `unchanged` or `blocked`, with warnings or reasons. |
| `POST /api/renames` | Records a rename done on disk. The event ID makes a resend harmless. |

`GET /healthz` answers `{"status": "ok"}` without a key. Errors are `{"detail": …}` with 401
(key), 404 (unknown record), 409 (refused by a catalog rule) or 422 (invalid request).

## Assessment

| Status | Meaning |
|---|---|
| Unreviewed | Recorded, not judged yet. New files start here. |
| Kept | An accepted version. |
| Needs upgrade | Accepted for now; a better version is wanted. Its flaws say why. |
| Superseded | A source replaced by an encode made from it. |
| Rejected | Not wanted, kept on record so it is recognized again. |

Assessment is independent of identification, and of whether a local copy exists. Any status can
be set directly. Actions that change several files are previewed first:

- **Replace with**: keep another file of the same video and reject this one. When this one is a
  re-encode whose single parent is superseded and has no other accepted re-encode left, the
  parent is rejected too. Nothing further up the ancestry changes.
- **Keep encode**: keep a re-encode and mark its single parent superseded.
- **Decide** (from the unidentified queue or a video page): assign a file with an assessment and
  reject the video's still-unreviewed files the page showed.
- **Merge videos**: move a duplicate's files, clips and component uses to the survivor, fill the
  survivor's empty values, and delete the duplicate. Different values (notes, clip
  classification, source, component lists) block the merge until they agree, as does a link
  between the two.

A preview is the list of changes and a 16-character digest of that list. Confirming recomputes
the plan in the confirming transaction and applies it only when the digest is unchanged;
otherwise the new plan is shown to confirm again. Nothing expires and nothing is signed.

### Relationships

- Parent links name the exact inputs of a file and need a derivation type: re-encode, remux and
  clip extraction take at most one parent; assembly and other/unknown take any number. Types and
  parents are never inferred.
- A source video needs the clip classification. Clips of clips are allowed.
- Neither file ancestry nor the video graph (component and source links together) may have a
  cycle. Deleting a record that something still uses is refused; deleting never touches disks.

## Identification

1. Add files or folders to the collector (subfolders by default), and **Collect**: each file
   is hashed, inspected with `ffprobe`, and saved, 100 to a request. A file that changes while
   it is read is refused. Without ffprobe a file is saved with a warning and no metadata.
2. In the browser, the **Unidentified** queue shows each unassigned file with suggested videos:
   name similarity (word order, typos and joined words forgiven; quality words ignored) plus a
   bonus for a close duration. Assign it, create a video, or decide its assessment there.
3. **Refresh** in the collector catches up with what was decided; **Rename…** then tags files.

The collector keeps a hash cache on its own computer: device and file ID (else the path), size,
modification time, fingerprint and inspection. An entry is used only while those still match,
and only when the file was last modified at least three seconds before hashing began. Changing
the inspection rules re-inspects without re-hashing; deleting the cache is safe.

### Identity tags

`[vx-v42-3fa9c1d2]`: `v42` is the video number; the rest is the start of the file's BLAKE3
hash, eight characters or as many as needed to tell it from every other file in the catalog. A
longer valid prefix already in a name is kept. Any bracketed group starting with `vx` counts as
an attempt; a malformed tag, or two tags, blocks renaming.

## Renaming

Renaming is optional, needs a video assignment, and is reviewed in a dialog before anything is
touched. The descriptive name stays; tags are corrected in place or appended.

- Missing tags are appended together after one space, the identity tag last:
  `name [1080p][AV1][vertical][clip][vx-v42-3fa9c1d2].mkv`.
- A recognized tag that the catalog shows is wrong is corrected where it stands, or removed
  when no tag applies (`[vertical]` on landscape footage, `[clip]` on a video classified as not
  a clip). Equivalent codec labels (`[HEVC]`, `[H.265]`) are kept.
- A tag that cannot be checked (unknown dimensions, scan type, codec or clip classification) is
  kept with a warning, and nothing new is added for that category. Conflicting tags that cannot
  be checked block the rename.
- A stale identity tag is replaced, with a warning. Running it twice changes nothing.
- The new name must be a valid file name here (on Windows, Windows's rules too) and must not
  exist. Renaming never overwrites: the collector links then unlinks where it can, and checks
  that the file is the one it hashed (device, inode, size, modification time) just before.
- The rename is then reported. If that fails, the row says so and the next **Collect** sends
  the report again; the file is not renamed twice.

| Tag | Interlaced | Displayed size (either orientation, 2% tolerance) |
|---|---|---|
| `[360p]` | `[360i]` | 640×360 |
| `[480p]` | `[480i]` | 854×480, 640×480, 873×480, 655×480 |
| `[576p]` | `[576i]` | 1024×576, 768×576, 1048×576, 786×576 |
| `[720p]` | `[720i]` | 1280×720, 960×720 |
| `[1080p]` | `[1080i]` | 1920×1080, 1440×1080 |
| `[1440p]` | `[1440i]` | 2560×1440 |
| `[2160p]` | `[2160i]` | 3840×2160 |

The first size of a row also takes cropped widescreen footage: a matching long side with a
shorter short side (1920×800 is `[1080p]`). No match, or several, means no resolution tag. Codec
tags are `[AV1]`, `[x264]` (H.264), `[x265]` (HEVC) and `[VP9]`; others get none. `[vertical]`
marks height greater than width.

**Restore name…** renames a file back to a name from its rename history, the same way.
**Trash rejected…** refreshes the list, then moves the files the catalog now rejects to the
system trash, after confirmation, skipping any that changed since they were hashed. The catalog
keeps their records.

## Comparing and playing

The collector opens two local copies in an outside viewer, [video-compare] by default. The
program and its arguments (with `{left}` and `{right}`) are set in Settings; the program is
started directly, never through a shell. **Play** opens one copy in the system's default
player, and only files with a video extension.

The browser's video and file pages link to `videx-collector://compare?left=12&right=34` and
`videx-collector://play?file=12`. On Windows the collector registers itself for these links
(current user, no administrator rights), and a second collector hands a link to the running one.
A link carries only file numbers: anything else in it is refused. The collector looks for the
copies among the files in its list, then in its library folders by exact size and either a
valid identity tag or a known name; the hash cache confirms or excludes a candidate, nothing is
hashed, and the user picks when several remain unconfirmed.

[video-compare]: https://github.com/pixop/video-compare

## Catalog views

- **Home**: counts of what needs attention, and the newest unidentified files.
- **Videos**: search, filters (no files, nothing kept, needs upgrade, unreviewed, files to
  compare, clips without a source), sorting, and a compare queue that starts with the easiest
  calls (the largest gap in pixels or same-codec bitrate between a video's best and worst
  files).
- **A video**: its links both ways, and its files side by side, best first, with the largest
  values marked and an unreviewed file flagged when its duration (by more than 2 s), codec or
  scan type differs from all it is compared with.
- **Files**: search and one view per assessment, plus unidentified; bulk assignment and
  assessment.
- **A file**: everything recorded about it, suggested videos when unassigned, and the edits.

## Not in Videx

Folder watching, a disk inventory, playback, encoding or downloading, metadata imports, user
accounts, structured audio or subtitle tracks, an offline queue, and application-level backups.
Provisional (hand-entered) file records, fingerprint correction and file merging were removed
in 0.14; existing hand-entered records are kept and shown, but not created.
