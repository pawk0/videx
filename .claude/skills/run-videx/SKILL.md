---
name: run-videx
description: Run, start, drive and screenshot Videx - the videx-server catalog (JSON API and browser pages) and the videx-collector desktop app (PySide6). Use when asked to run the server or collector, collect files end to end, click through collector UI (Collect, row menu, Read again), check detected issues in the catalog, take screenshots, or make test videos with gaps.
---

Videx is a uv workspace with two apps: `videx-server` (FastAPI catalog, driven with `curl` and
`catalog.mjs` through Playwright's Chromium) and `videx-collector` (a Qt desktop app, driven
offscreen with `collector.py`, which runs the real main window and reads one command per line).
All paths are relative to the repository root. The drivers live in `.claude/skills/run-videx/`.

## Prerequisites

Already present in the cloud container: Python 3.15 through `uv`, `ffmpeg`/`ffprobe` (media
inspection and the test videos), Node with Playwright and Chromium (`require('playwright')`
works from any directory), and `tmux`. Nothing needed `apt-get`. The environment's setup
script installs the two FFmpeg releases CI tests on (`.github/ffmpeg/versions`): the newest on
`PATH` (`/usr/local/bin`) and the oldest in `/opt/ffmpeg/oldest/bin`. Check with
`ffprobe -version`; where they are missing, `bash .github/ffmpeg/install.sh newest|oldest DIR`
installs either one into `DIR`. Qt runs with
`QT_QPA_PLATFORM=offscreen`, which `collector.py` sets itself; no X server or xvfb is needed.

## Setup

```bash
uv sync
```

Pick a work folder for keys, databases, the hash cache and screenshots (your scratchpad is a
good place) and keep it in `W`. Every command below uses it.

```bash
export W=/path/to/scratch/videx-run
```

## Run (agent path)

### 1. Test videos (optional)

```bash
.claude/skills/run-videx/make-media.sh $W/media
```

Six 12 s files: `Clean.mkv` (nothing detected), `Silent.mp4` (no audio), `HLS.gap.ts` (raw
HLS with a segment missing: timestamp gap and MPEG-TS continuity break), `HLS.repeat.mp4` (HLS
with a segment joined twice, remuxed, so 14 s: repeated video), `DASH.gap.mp4` (raw fragmented
MP4 with a fragment missing: timestamp gap and missing fragment) and `DASH.untimed-gap.mp4` (the
same without `tfdt`: missing fragment only). Their modification times
are an hour back so the hash cache will trust them.

### 2. Server

Run in the background (the script `exec`s the server; its log is `$W/server.log`):

```bash
.claude/skills/run-videx/serve.sh $W 8765
```

It writes a throwaway API key to `$W/key` and keys/database next to it, then serves on
`http://127.0.0.1:8765`. Wait until the API answers:

```bash
timeout 60 bash -c 'until [ -s $W/key ] && curl -sf -o /dev/null http://127.0.0.1:8765/api/v1/files -H "Authorization: Bearer $(cat $W/key)"; do sleep 0.5; done' && echo ready
```

API smoke (every route is under `/api/v1`, Bearer key):

```bash
curl -s "http://127.0.0.1:8765/api/v1/files?detection=missing_fragments" -H "Authorization: Bearer $(cat $W/key)"
```

### 3. Collector: `collector.py`

Pipe commands in with a heredoc. It prints `ready>` after each one and waits for any work a
command starts (collection, Read again) before taking the next:

```bash
uv run --offline python -u .claude/skills/run-videx/collector.py $W <<EOF 2>&1 | grep -v "propagateSizeHints\|UV_NATIVE_TLS"
add $W/media
collect
rows
shot first
select 1,2
menu
quit
EOF
```

| command | what it does |
|---|---|
| `add PATH...` | add files or folders to the list |
| `clear` | clear the list |
| `reread on\|off` | tick or untick "Re-read known files" |
| `outdated on\|off` | tick or untick "Read files with outdated checks" (on by default; remembered in the work folder's settings) |
| `origin VALUE` | type a batch origin |
| `collect` | click Collect, wait for the batch, print the status line |
| `select all\|none\|ROWS` | select table rows, 0-based, comma-separated (`1,2`) |
| `menu` | list the selection's right-click menu, with `(disabled)` marks |
| `menu TEXT` | click that menu item (e.g. `menu Read again`) and wait for its work |
| `click TEXT` | click the window button labelled TEXT (e.g. `click Refresh status`) |
| `rows` | print each row: index, file, state, notes (the Details column) |
| `status` | print the status line |
| `shot NAME` | save `$W/shots/NAME.png` (fits the columns first) |
| `sql cache\|catalog SQL` | run SQL on the hash cache or the server's database |
| `quit` | close and exit |

Message boxes are printed (`[question, answered Yes] ...`) and answered Yes/OK automatically.

To explore step by step, run it in tmux instead:

```bash
tmux new-session -d -s collector -x 220 -y 50
tmux send-keys -t collector "uv run --offline python -u .claude/skills/run-videx/collector.py $W 2>&1 | grep -v propagateSizeHints" Enter
timeout 60 bash -c 'until tmux capture-pane -t collector -p | grep -q "ready>"; do sleep 0.2; done'
tmux send-keys -t collector "add $W/media/Silent.mp4" Enter
tmux send-keys -t collector "collect" Enter
timeout 120 bash -c 'until tmux capture-pane -t collector -p | grep -q "^Saved: 1"; do sleep 0.2; done'
tmux send-keys -t collector "rows" Enter
tmux capture-pane -t collector -p
tmux send-keys -t collector "quit" Enter
tmux kill-session -t collector
```

**Simulating files cached by an older collector**: mark the cache rows with an older version
of the checks (`probe_checks_version` for the checks found with the inspection,
`read_checks_version` for those of the last full read; the current ones are
`PROBE_CHECKS_VERSION` and `READ_CHECKS_VERSION` in `videx_contracts.detections`) and collect
the same files again. An older probe version alone only inspects the files again, without
reading them. With an older read
version and "Read files with outdated checks" on (the default), Collect reads those files in
full and their detected issues come out complete. To see
the warning that checks did not run, the "not read again" status note and Read again instead, turn the option off first,
then read some of the files again from the row menu. "Read again" is disabled for files that
were just read, so it does nothing on a cold run.

```bash
uv run --offline python -u .claude/skills/run-videx/collector.py $W <<EOF 2>&1 | grep -v "propagateSizeHints\|UV_NATIVE_TLS"
sql cache UPDATE files SET probe_checks_version = 2, read_checks_version = 2
add $W/media
outdated off
collect
select 1,2
menu Read again
rows
shot read-again
quit
EOF
```

### 4. Catalog: `catalog.mjs`

Signs in with `$W/key`, opens each path, saves `$W/shots/catalog-N.png`, and prints the page
text (only lines containing a `--grep` word, if given):

```bash
node .claude/skills/run-videx/catalog.mjs $W --grep "detected" --grep "missing" '/files?issue=missing_fragments' /files/4
```

Useful paths: `/` (overview), `/files`, `/files?issue=CODE` (the detected-issue filter;
codes are in `videx_contracts.detections.DETECTION_CODES`), `/files/ID`, `/videos/ID`.

### 5. Stop

```bash
pkill -f videx-server
```

## Run (human path)

`serve.sh` is `uv run videx-server` with the `VIDEX_*` variables it needs. The collector's own
entry point opens its window and runs until closed; headless it only proves startup:

```bash
QT_QPA_PLATFORM=offscreen timeout 15 uv run --offline videx-collector; echo "exit $?"   # 124: still running when stopped
```

## Test

```bash
uv run --offline pytest -q
uv run --offline ruff check
uv run --offline ruff format --check
uv run --offline pyrefly check
uv run --offline lint-imports
```

All pass (about 840 tests, ~1 min). The tests marked `ffmpeg` (real FFmpeg) are skipped where
`ffmpeg` or `ffprobe` is missing; `VIDEX_REQUIRE_FFMPEG=1` makes that a failure, as in CI. Run
them on the oldest supported FFmpeg too, as CI does, before pushing a change that touches
inspection or detection:

```bash
PATH=/opt/ffmpeg/oldest/bin:$PATH uv run --offline pytest -q -m ffmpeg
```

## Gotchas

- **Modal dialogs hang an offscreen run forever.** `QMessageBox.question` and friends block
  with nobody to click. `collector.py` swaps `QMessageBox` in `main_window`, `local_copies` and
  `dialogs` for a subclass that prints and answers; any new modal (`dialog.exec()`, such as
  Rename... or Settings...) still blocks, so don't open one through the driver.
- **Patching `QMenu.exec` on the class does nothing** (PySide calls the C++ method). The driver
  replaces `main_window.QMenu` with a Python subclass whose `exec` records the items and
  triggers one; the window still builds and wires the menu itself.
- **`selectRow()` replaces the selection** in the collector's table, so selecting rows one by one
  leaves only the last. The driver selects through the selection model instead.
- **The hash cache ignores files modified less than 3 s before hashing**, so freshly written
  files are read on every Collect. `make-media.sh` sets modification times an hour back; do the
  same (`touch -d "1 hour ago"`) for files you make yourself.
- **Output piped into `grep` arrives only at exit** unless Python runs with `-u`.
- **Sign-in is a form, not a header.** The browser catalog wants a session from `/sign-in`
  (field `api_key`); the API wants `Authorization: Bearer KEY`. On `/files`, choosing a filter
  needs the Filter button; going straight to `/files?issue=CODE` is simpler.
- **The collector keeps the key for the session only** (no credential store here), so each
  driver run reads it again from `$W/key`; the window says "key for this session only".

## Troubleshooting

- **The driver prints nothing for minutes, then is killed**: a modal dialog opened. Find it
  with `python -X faulthandler` and `faulthandler.dump_traceback_later(60)`; the stack ends in
  `exec`.
- **`This plugin does not support propagateSizeHints()` / `raise()`**: harmless noise from Qt's
  offscreen platform; filter it out.
- **`warning: The UV_NATIVE_TLS environment variable is deprecated`**: harmless noise from uv.
- **Rows say "Already in the catalog" on a first run**: the server database in `$W` survived an
  earlier run. Stop the server, delete `$W/videx.sqlite3*` (and `$W/hash-cache.sqlite3` for a
  cold cache) and start it again.
