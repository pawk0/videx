# Videx

A personal video catalog: a desktop collector identifies local video files by fingerprint, and a server keeps the catalog, served to the collector over a small JSON API and to the browser as plain HTML pages.

## Documentation

- [Design](docs/DESIGN.md): what Videx does and why, including the data, the collector API and the renaming rules.
- [Deployment notes](docs/DEPLOYMENT.md): configuration, Docker, Caddy, backups.
- [Backlog](docs/BACKLOG.md): ideas set aside.

## Layout

One package, `videx`, with an extra per application:

| Path | Contents |
|---|---|
| `src/videx/wire.py`, `tags.py` | The JSON both sides exchange (strict Pydantic models) and identity-tag parsing. |
| `src/videx/server/` | FastAPI, SQLAlchemy on SQLite, Jinja pages: `catalog` (rules), `actions` (previewed changes), `naming`, `matching`, `views`, routes in `api` and `web*`. Installed with `videx[server]`. |
| `src/videx/collector/` | PySide6 app: `media` (hashing, ffprobe), `cache`, `client`, `rows` (list states and jobs), `disk`, `links`, `system`, `dialogs`, `window`. Installed with `videx[collector]`. |
| `tests/` | One test suite; the collector's tests run against a real server on a local port. |

`lint-imports` keeps the server and collector from importing each other, and the shared modules from importing either.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.15.

```sh
uv sync                # .venv with both applications and the dev tools
uv run ruff check
uv run ruff format --check
uv run pyrefly check   # strict: no implicit Any
uv run lint-imports
uv run zizmor .github  # security audit of the CI workflows (CI also runs actionlint)
uv run pytest --cov
```

The lint configuration is deliberately strict, since much of this code is written with AI agents: small functions (complexity 8, 30 statements, 5 arguments, 8 branches), no `Any` or `cast`, no boolean flag arguments, no unused arguments, commented-out code or prints, and no module over 400 lines (`tests/test_size.py`).

## Running the server

The server needs an API key of at least 32 characters:

```sh
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

```sh
export VIDEX_API_KEY=...                    # the generated key
export VIDEX_DATABASE=/path/to/videx.sqlite3
uv run --extra server videx-server          # listens on 127.0.0.1:8000 by default
```

Open the server's address in a browser and sign in with the key. On Windows, double-click `run-server.bat` for a local server instead: it generates a new key on every run, prints it, and keeps the database in `data\` (git-ignored). For Docker and every setting, see the [deployment notes](docs/DEPLOYMENT.md).

## Running the collector

`uv run --extra collector videx-collector` opens the desktop app. Enter the server address and API key in **Settings**; the key is kept in the system credential store when there is one, otherwise for the current session only. Media inspection uses `ffprobe` from [FFmpeg](https://ffmpeg.org/) (on `PATH`, or set its location in Settings); without it, files are still fingerprinted and saved, without technical metadata.

Add files or folders (drag and drop works), **Collect** to hash, inspect and save them, then identify and assess them in the browser. Back in the collector, **Refresh** catches up with those decisions, **Rename…** previews and applies identity-tag renames, **Restore name…** goes back to an earlier name, and **Trash rejected…** moves files the catalog rejects to the system trash after confirmation. Files are read in full only the first time: a local hash cache remembers unchanged files.

Right-click files for **Play**, **Compare side by side** (in [video-compare](https://github.com/pixop/video-compare) by default; any viewer taking two paths works), **Open in catalog**, **Show in folder** and more. The catalog's **▶ Play** and **▶ beside #N** links open in the collector too: on Windows, click **Open catalog links with this collector** in Settings once. It finds the files in its list, or in the **Library folders** set in Settings.
