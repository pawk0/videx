# Videx — deployment notes

Status: intended deployment setup; the server ships as a Docker image (see [Docker](#docker)).

Last updated: 2026-12-06

These notes describe how Videx is expected to be installed and operated. Application behavior and requirements are defined in [DESIGN.md](DESIGN.md).

## Hosting and connectivity

The expected deployment is a homelab. The server runs as a Docker container (see [Docker](#docker)) in a VM or LXC container, with Caddy routing an HTTPS subdomain to the Videx server's internal address and port. Caddy provides HTTPS for this proxied deployment.

The server also works without a proxy, over plain HTTP; Caddy is not required.

Whether access is limited to the local network or exposed more broadly remains a deployment decision.

## Configuration

Settings come from environment variables; the API key can instead be read from a file named by `VIDEX_API_KEY_FILE`, such as a Docker secret. Startup stops with a message if a value is missing or invalid.

| Variable | Default | Meaning |
|---|---|---|
| `VIDEX_API_KEY` | required | Collector and browser key, at least 32 characters. Changing it signs every browser out. |
| `VIDEX_API_KEY_FILE` | none | File holding the API key instead (a trailing newline is ignored). |
| `VIDEX_DATABASE` | `videx.sqlite3` | SQLite catalog file; place it in backed-up storage. The Docker image sets `/data/videx.sqlite3`. |
| `VIDEX_HOST` | `127.0.0.1` | Listening address. Use the VM/container address (or `0.0.0.0`) when Caddy runs elsewhere. The Docker image sets `0.0.0.0`. |
| `VIDEX_PORT` | `8000` | Listening port. |
| `VIDEX_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxy addresses or CIDR ranges (comma-separated) trusted for `X-Forwarded-Proto`/`-For`; set to Caddy's address. |
| `VIDEX_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`: uvicorn's start, stop and request lines, on stderr. |

The schema is created or upgraded when the server starts (see [Data](DESIGN.md#data)). The browser pages use no JavaScript and load nothing from the internet. The sign-in cookie is marked Secure whenever the request arrived over HTTPS, as reported by a trusted proxy.

## Docker

The repository root holds a `Dockerfile` (server image) and a `compose.yaml` example. The image runs `videx-server` as user `10001:10001`, listens on `0.0.0.0:8000`, keeps the catalog at `/data/videx.sqlite3`, and declares `/data` as a volume. Only the server's dependencies are installed; the collector's (Qt) are not.

`GET /healthz` answers `{"status": "ok"}` without credentials; the image's `HEALTHCHECK` uses it. It reveals nothing about the catalog.

Run Docker in a VM, or in an LXC container with nesting enabled (Proxmox recommends a VM for Docker). Keep `/data` on local storage: SQLite runs in WAL mode and must not live on NFS or SMB shares.

### First install

On the Docker host, in a checkout of the repository:

```sh
mkdir videx-data
openssl rand -base64 36 | tr -d '\n' > videx-data/api-key            # API key (48 characters)
sudo chown -R 10001:10001 videx-data
sudo chmod 700 videx-data && sudo chmod 600 videx-data/api-key
docker compose up -d --build
docker compose logs -f videx                                          # startup lines, then requests
```

`videx-data/` holds everything the server needs to restore: the database (with its `-wal`/`-shm` files while running) and the API key. Place it within the storage that Proxmox Backup Server backs up. To keep it elsewhere, set `VIDEX_DATA_DIR`. To run as the directory's existing owner instead of `10001`, set `VIDEX_UID` and `VIDEX_GID`.

Read the API key with `sudo cat videx-data/api-key` and enter it in the collector settings and the browser sign-in page.

Compose settings, read from the shell or an `.env` file next to `compose.yaml`:

| Variable | Default | Meaning |
|---|---|---|
| `VIDEX_DATA_DIR` | `./videx-data` | Host directory mounted at `/data`. |
| `VIDEX_PUBLISH` | `8000` | Published port, optionally with a host address: `127.0.0.1:8000` when Caddy runs on the same host, the VM's LAN address when Caddy runs elsewhere. |
| `VIDEX_UID`, `VIDEX_GID` | `10001` | User and group the server runs as; must be able to read and write the data directory. |
| `VIDEX_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Caddy's address as the container sees it. |
| `VIDEX_LOG_LEVEL` | `INFO` | Log level. |

Other variables from [Configuration](#configuration) can be added under `environment:` in `compose.yaml`.

### Behind Caddy

`VIDEX_FORWARDED_ALLOW_IPS` must name the address the proxied connections arrive from, or the sign-in cookie loses `Secure` and logs show the proxy instead of the client:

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

Logs go to stderr, so `docker compose logs` shows them. Stopping the container sends `SIGTERM`, which shuts the server down cleanly.

Upgrading from 0.13 converts the catalog on first start, in one transaction (see [Data](DESIGN.md#data)); back up `videx-data/` first anyway. 0.14 no longer reads `VIDEX_PREVIEW_ACTIVE_KID`, `VIDEX_PREVIEW_KEYS_FILE`, `VIDEX_COOKIE_SECURE`, `VIDEX_LOG_FILE` or `VIDEX_NAMING_CONFIG`: remove them, and `preview-keys.json`.

Changing `videx-data/api-key` takes effect on restart (`docker compose restart videx`) and signs every browser out.

To check database consistency, for example after a restore:

```sh
docker compose exec videx python -c "import sqlite3; print(sqlite3.connect('/data/videx.sqlite3').execute('PRAGMA integrity_check').fetchone()[0])"
```

It prints `ok` for a consistent database.

## Collector setup

The collector keeps the API key in Windows's Credential Manager, or on Linux in a desktop secret service such as GNOME Keyring or KWallet. When none is available it keeps the key for the current session only, and says so (see [Access](DESIGN.md#access)).

Platform reference: [keyring supported backends](https://keyring.readthedocs.io/en/stable/).

## Backup and restore validation

The server's VM or LXC container is expected to be backed up through Proxmox Backup Server alongside the user's other workloads. This infrastructure backup is the primary backup mechanism; scheduling and retention are managed there.

Deployment must place the catalog database and required deployment configuration within storage covered by those backups. Under Docker, that is the data directory mounted at `/data`, plus `compose.yaml` and any `.env` file. Verify backup coverage, database consistency, and a successful restore as part of deployment rather than assuming that a VM/container backup job guarantees recovery.

Restoring the catalog does not undo renames collectors made since the backup; collecting those files again recovers their fingerprints and names, but not descriptions or relationships entered since.
