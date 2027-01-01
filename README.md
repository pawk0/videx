# Videx

A personal video catalog: a desktop collector identifies local video files by fingerprint, and a server keeps the catalog, served to the collector over a JSON API and to the browser as HTML pages.

## Documentation

- [Design](docs/DESIGN.md): agreed product behavior; takes precedence over the other documents.
- [Database schema](docs/SCHEMA.md): how it is stored, and what the database enforces.
- [API contracts](docs/API.md): payloads, protocol, and errors.
- [Deployment notes](docs/DEPLOYMENT.md): installing, configuring, and operating the server.
- [Backlog](docs/BACKLOG.md): ideas set aside for later.

State each rule in one of these and link to it from the others, so they cannot drift apart.

## Repository layout

One [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/) with three packages and a single lockfile:

| Path | Package | Contents |
|---|---|---|
| `packages/contracts` | `videx-contracts` | Pydantic request/response models, enums, error codes, identity-tag parsing. Depends only on Pydantic. |
| `packages/server` | `videx-server` | FastAPI JSON API, browser catalog (Jinja + HTMX), services, SQLAlchemy models, Alembic migrations, receipts, preview tokens, naming. |
| `packages/collector` | `videx-collector` | PySide6 desktop app: hashing, media inspection, API client, rename flow, credential storage. |
| `scripts/` | — | Development scripts: `make_icon.py` draws the application icon. |
| `fixtures/` | — | Language-neutral JSON test cases (canonicalization digests, filename matching), used by the server tests. |

Import boundaries are enforced by `lint-imports`: contracts imports neither application, and the server and collector never import each other. Database models stay inside the server.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.15.

```sh
uv sync                # create .venv with all three packages and dev tools
uv run ruff check
uv run ruff format --check
uv run pyrefly check
uv run lint-imports
uv run zizmor .github  # security audit of the CI workflows (CI also runs actionlint)
uv run pytest          # add -n auto to run in parallel, as CI does
uv run pytest --cov    # with a branch coverage report
```

Run the applications with `uv run videx-server` and `uv run videx-collector`.

The icon of the collector and the browser catalog is drawn by `scripts/make_icon.py`. To change it, edit the drawing there, run `uv run python scripts/make_icon.py`, and commit the `.ico` files it writes.

The tests marked `ffmpeg` run real `ffmpeg` and `ffprobe` and are skipped where they are not on `PATH`. CI runs them on the oldest FFmpeg the collector supports and on the newest, both pinned in `.github/ffmpeg/versions`. To run them on either release locally (Linux, or Git Bash on Windows):

```sh
bash .github/ffmpeg/install.sh oldest ~/ffmpeg-oldest   # or newest; prints the bin folder
PATH=~/ffmpeg-oldest/bin:$PATH uv run pytest -m ffmpeg  # on Windows: ~/ffmpeg-oldest/Library/bin
```

## Running the server

The server needs an API key (at least 32 characters) and a preview-token signing key file. Generate both once and keep them in backed-up, access-restricted storage:

```sh
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"            # API key
uv run python -c "import base64, json, secrets; print(json.dumps({'k1': base64.b64encode(secrets.token_bytes(32)).decode()}))" > preview-keys.json
```

```sh
export VIDEX_API_KEY=...                    # the generated key
export VIDEX_PREVIEW_ACTIVE_KID=k1
export VIDEX_PREVIEW_KEYS_FILE=/path/to/preview-keys.json
export VIDEX_DATABASE=/path/to/videx.sqlite3
uv run videx-server                         # listens on 127.0.0.1:8000 by default
```

On Windows, double-click `run-server.bat` for a local server instead: it generates a new API key and preview signing key on every run, prints the key, and keeps the database in `data\` (git-ignored). Because the key changes each run, re-enter it in the collector and sign in to the browser again after a restart.

To run the server in Docker, see [Docker](docs/DEPLOYMENT.md#docker) in the deployment notes (`Dockerfile` and `compose.yaml` at the repository root).

Database migrations run automatically at startup. Open the server URL in a browser and sign in with the API key to use the catalog. All variables are listed in [deployment notes](docs/DEPLOYMENT.md#configuration).

## Running the collector

`uv run videx-collector` opens the desktop app. Enter the server URL and API key under **Settings**; the key is saved in the system credential store when one is available, otherwise only for the current session. Media inspection uses `ffprobe` from [FFmpeg](https://ffmpeg.org/) 6.1 or newer (on `PATH`, or set its location in Settings); without it, files are still fingerprinted and saved without technical metadata.

Files are read in full only the first time they are collected on a computer. The collector remembers each file's fingerprint and inspection in a local cache (`hash-cache.sqlite3` in the app's data folder, such as `%LOCALAPPDATA%\Videx\Videx Collector` on Windows), and later runs reuse them while the file's size and modification time are unchanged. Files last read by an older version of the collector's detected-issue checks that need a full read are read again on the next **Collect**, so their checks complete; untick **Read files with outdated checks** to skip that. A newer version of the checks found with media inspection only inspects known files again; the **Details** column says which ones. Tick **Re-read known files** next to **Collect** to hash and inspect everything again; deleting the cache file is also safe.

While collecting, the collector also checks each file for defects such as zero-filled data from an unfinished download, a file cut off before its declared length, or missing audio. The catalog shows them as **detected issues** on the file, apart from the flaws you write; dismiss one that is expected, or copy its sentence into the flaws.

Workflow: add files or folders (drag and drop works), **Collect** to hash, inspect, and save them, assign and assess them in the browser catalog, then select them in the collector and choose **Rename…** to preview and apply identity-tag renames. To rename only the kept files, click **Refresh status**, sort by the **Assessment** column, and select the kept rows first; Esc unselects all rows. **Trash rejected…** moves the selected files (or all listed ones) that the catalog marks as rejected to the Recycle Bin, after confirmation; their catalog records stay. For a video you want no copy of at all, also choose **Mark as not wanted** on its page in the catalog, so the overview stops listing it as missing an accepted file. **Trash duplicates…** does the same for files collected more than once under different paths, such as the same release downloaded from two sites: of each set of identical files it keeps one (one you did not select, otherwise the first in the list) and moves the rest, while the catalog keeps every name and origin they were collected with.

### Comparing two files side by side

The collector opens two files in an external viewer, [video-compare](https://github.com/pixop/video-compare) by default (download its Windows zip and set **Viewer program** under **Settings → Comparing**; any viewer that takes two paths works, with **Arguments** such as `-m hstack {left} {right}`).

On Windows, each new viewer window opens where the last one was, even on another display, and is maximized or made full screen again if the last one was. Videos of another shape than the window get bars rather than being stretched, which needs video-compare 20260502 or later; add `-x stretch` to **Arguments** to fill the window instead. A video whose metadata holds an odd or invalid angle, which makes video-compare tilt the picture, is shown upright, as in other players; this needs `ffprobe`, and does not apply when **Arguments** sets filters.

When one of the files has an extra intro, or both have different ones, the collector finds where they line up from their sound (or their pictures, when there is no sound) and has video-compare play the scenes they share side by side. This needs `ffmpeg`, which normally comes with `ffprobe`. The line at the bottom of the collector says how much was skipped, or that nothing in common was found; adjust with `+` and `-` in video-compare. Untick **Skip an intro that only one of the files has** under **Settings → Comparing** to turn it off.

- In the collector, select two files, right-click, and choose **Compare side by side**.
- In the browser catalog, the **Compare** panel of a video has **▶ beside #N** links, and so does each suggested video under **Identify this file** on an unidentified file's page. On Windows, click **Open links here** under **Settings → Comparing** once so these links open in the collector. It finds the files among those already in its list, otherwise in the **Library folders** set there (by identity tag or a known filename, and exact size), and asks when it cannot. Nothing about where files are is saved. Links work while a batch is being collected, too: the result shows on its own line under the progress, and **Stop looking** ends a slow folder search without stopping the batch.

### Playing a file

Select one file in the collector, right-click, and choose **Play**, or click **▶ Play** on a file's page in the browser catalog: the collector finds the file the same way as for comparing and opens it in the system's default video player (VLC, MPC-HC, or whatever plays that file type). Only files with a video extension are opened.
