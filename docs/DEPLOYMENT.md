# Videx — deployment notes

Status: intended deployment setup; the server ships as a Docker image (see [Docker](#docker)).

Last updated: 2026-11-23

These notes describe how Videx is expected to be installed and operated. Application behavior and requirements are defined in [DESIGN.md](DESIGN.md).

## Hosting and connectivity

The expected deployment is a homelab. The server runs as a Docker container (see [Docker](#docker)) in a VM or LXC container, with Caddy routing an HTTPS subdomain to the Videx server's internal address and port. Caddy provides HTTPS for this proxied deployment.

The application's direct-connection support is defined under [Access and credentials](DESIGN.md#access-and-credentials); the intended Caddy setup is not a required application dependency.

Whether access is limited to the local network or exposed more broadly remains a deployment decision.

## Configuration

Supply the server's listening port and API key (at least 32 characters) through environment variables; the key can instead be read from a file named by `VIDEX_API_KEY_FILE`, such as a Docker secret. Preview-token signing keys use `VIDEX_PREVIEW_ACTIVE_KID` and `VIDEX_PREVIEW_KEYS_FILE` as defined in the [API contracts](API.md#shared-envelope-and-tokens); keep that file access-restricted and inside backed-up storage. Startup fails if a required value is missing or invalid.

| Variable | Default | Meaning |
|---|---|---|
| `VIDEX_API_KEY` | required | Collector and browser key, at least 32 characters. Changing it signs out every browser session. |
| `VIDEX_API_KEY_FILE` | none | File holding the API key instead (a trailing newline is ignored). Set this or `VIDEX_API_KEY`, not both. |
| `VIDEX_PREVIEW_ACTIVE_KID` | required | Key ID used to sign new preview tokens. |
| `VIDEX_PREVIEW_KEYS_FILE` | required | JSON object mapping key IDs to base64 secrets of at least 32 bytes. Keep old IDs when rotating. |
| `VIDEX_DATABASE` | `videx.sqlite3` | SQLite catalog file; place it in backed-up storage. The Docker image sets `/data/videx.sqlite3`. |
| `VIDEX_HOST` | `127.0.0.1` | Listening address. Use the VM/container address (or `0.0.0.0`) when Caddy runs elsewhere. The Docker image sets `0.0.0.0`. |
| `VIDEX_PORT` | `8000` | Listening port. |
| `VIDEX_NAMING_CONFIG` | built-in table | Optional JSON resolution table (`version`, `tolerance`, `resolutions`); back it up with the database. |
| `VIDEX_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxy addresses or CIDR ranges (comma-separated) trusted for `X-Forwarded-Proto`/`-For`; set to Caddy's address. |
| `VIDEX_COOKIE_SECURE` | `auto` | `auto` marks the session cookie Secure when the (forwarded) scheme is HTTPS; `true`/`false` force it. |
| `VIDEX_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `VIDEX_LOG_FILE` | none | Also write logs to this file (its directory must exist); rotated at 10 MB, five old files kept. |

Schema migrations run automatically when the server starts. The browser catalog serves its own copy of HTMX (`/static/htmx.min.js`), so it needs no internet access; pages and forms still work without JavaScript.

## Logging

The server logs to stderr, and also to `VIDEX_LOG_FILE` when set. Each line has a timestamp, level, and logger name:

- `videx.server`: version, database path, schema migration, preview signing key ID, naming table version, and listening address at startup; startup failures.
- `videx.http`: one line per request with client address, method, path, status, duration, and request ID. Static files and `/healthz` are logged only at `DEBUG`. The same request ID is returned in the `X-Request-ID` header and in JSON error envelopes.
- `videx.auth`: rejected API keys and failed browser sign-ins, with the client address. Behind Caddy, the address is the original client only when `VIDEX_FORWARDED_ALLOW_IPS` trusts the proxy.
- `videx.api`: unhandled errors with tracebacks.
- `uvicorn` and `uvicorn.error`: server start and stop.

Logs never contain request bodies, query strings, API keys, cookies, or tokens. Under systemd, stderr goes to the journal, so `VIDEX_LOG_FILE` is optional there.

The configured server address and key are entered through the collector settings described under [Access and credentials](DESIGN.md#access-and-credentials).

## Docker

The repository root holds a `Dockerfile` (server image) and a `compose.yaml` example. The image runs `videx-server` as user `10001:10001`, listens on `0.0.0.0:8000`, keeps the catalog at `/data/videx.sqlite3`, and declares `/data` as a volume. Only the server and contracts packages are installed; the collector is not part of the image.

`GET /healthz` answers `{"status": "ok"}` without credentials once the database responds; the image's `HEALTHCHECK` uses it. It reveals nothing about the catalog.

Run Docker in a VM, or in an LXC container with nesting enabled (Proxmox recommends a VM for Docker). Keep `/data` on local storage: SQLite runs in WAL mode and must not live on NFS or SMB shares.

### First install

On the Docker host, in a checkout of the repository:

```sh
mkdir videx-data
openssl rand -base64 36 | tr -d '\n' > videx-data/api-key            # API key (48 characters)
printf '{"k1": "%s"}\n' "$(openssl rand -base64 32)" > videx-data/preview-keys.json
sudo chown -R 10001:10001 videx-data
sudo chmod 700 videx-data && sudo chmod 600 videx-data/api-key videx-data/preview-keys.json
docker compose up -d --build
docker compose logs -f videx                                          # startup lines, then requests
```

`videx-data/` holds everything the server needs to restore: the database (with its `-wal`/`-shm` files while running), the API key, and the preview signing keys. Place it within the storage that Proxmox Backup Server backs up. To keep it elsewhere, set `VIDEX_DATA_DIR`. To run as the directory's existing owner instead of `10001`, set `VIDEX_UID` and `VIDEX_GID`.

Read the API key with `sudo cat videx-data/api-key` and enter it in the collector settings and the browser sign-in page.

Compose settings, read from the shell or an `.env` file next to `compose.yaml`:

| Variable | Default | Meaning |
|---|---|---|
| `VIDEX_DATA_DIR` | `./videx-data` | Host directory mounted at `/data`. |
| `VIDEX_PUBLISH` | `8000` | Published port, optionally with a host address: `127.0.0.1:8000` when Caddy runs on the same host, the VM's LAN address when Caddy runs elsewhere. |
| `VIDEX_UID`, `VIDEX_GID` | `10001` | User and group the server runs as; must be able to read and write the data directory. |
| `VIDEX_PREVIEW_ACTIVE_KID` | `k1` | Active preview signing key ID. |
| `VIDEX_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Caddy's address as the container sees it. |
| `VIDEX_LOG_LEVEL` | `INFO` | Log level. |

Other variables from [Configuration](#configuration) can be added under `environment:` in `compose.yaml`.

### Behind Caddy

`VIDEX_FORWARDED_ALLOW_IPS` must name the address the proxied connections arrive from, or the session cookie loses `Secure` under `auto` and logs show the proxy instead of the client:

- Caddy on another machine: Docker's published ports keep the source address, so use Caddy's LAN address, for example `192.168.1.10`.
- Caddy on the same host, proxying to the published port: connections arrive from the Compose network's gateway (shown by `docker network inspect videx_default`), so trust that address or Docker's default range `172.16.0.0/12`.
- Caddy as another service in the same Compose project: drop `ports:`, proxy to `videx:8000`, and trust the Compose network's range.

A minimal Caddyfile entry: `videx.example.lan { reverse_proxy 192.168.1.20:8000 }`.

### Upgrades and operation

```sh
git pull
docker compose up -d --build     # rebuilds, replaces the container; migrations run at startup
docker compose ps                # STATUS shows (healthy) once /healthz answers
```

Logs go to stderr, so `docker compose logs` shows them; `VIDEX_LOG_FILE` (for example `/data/videx.log`) is optional. Stopping the container sends `SIGTERM`, which shuts the server down cleanly.

Changing `videx-data/api-key` takes effect on restart (`docker compose restart videx`) and signs out every browser session. To rotate preview signing keys, add a new ID to `preview-keys.json`, keep the old one, set `VIDEX_PREVIEW_ACTIVE_KID` to the new ID, and recreate the container (`docker compose up -d`).

To check database consistency, for example after a restore:

```sh
docker compose exec videx python -c "import sqlite3; print(sqlite3.connect('/data/videx.sqlite3').execute('PRAGMA integrity_check').fetchone()[0])"
```

It prints `ok` for a consistent database.

## Collector setup

Credential storage is available on Windows through its credential facilities and on Linux through desktop secret services such as GNOME Keyring or KWallet. Linux availability depends on the installed services and user session; it must not be assumed on every installation. Check availability in the session running the collector. The required fallback when a usable store is unavailable is defined under [Access and credentials](DESIGN.md#access-and-credentials).

Platform reference: [keyring supported backends](https://keyring.readthedocs.io/en/stable/).

## Backup and restore validation

The server's VM or LXC container is expected to be backed up through Proxmox Backup Server alongside the user's other workloads. This infrastructure backup is the primary backup mechanism; scheduling and retention are managed there.

Deployment must place the catalog database and required deployment configuration within storage covered by those backups. Under Docker, that is the data directory mounted at `/data`, plus `compose.yaml` and any `.env` file. Verify backup coverage, database consistency, and a successful restore as part of deployment rather than assuming that a VM/container backup job guarantees recovery.

Application-level backup exclusions and the limits of restoring catalog state after local renames are defined under [Backups and restoration](DESIGN.md#backups-and-restoration).
