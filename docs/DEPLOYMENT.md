# Videx — deployment notes

Status: intended deployment setup; installation commands and implementation-specific settings remain to be defined.

Last updated: 2026-11-21

These notes describe how Videx is expected to be installed and operated. Application behavior and requirements are defined in [DESIGN.md](DESIGN.md).

## Hosting and connectivity

The expected deployment is a homelab. The server runs in a VM or LXC container, with Caddy routing an HTTPS subdomain to the Videx server's internal address and port. Caddy provides HTTPS for this proxied deployment.

The application's direct-connection support is defined under [Access and credentials](DESIGN.md#access-and-credentials); the intended Caddy setup is not a required application dependency.

Whether access is limited to the local network or exposed more broadly remains a deployment decision.

## Configuration

Supply the server's listening port and API key (at least 32 characters) through environment variables. Preview-token signing keys use `VIDEX_PREVIEW_ACTIVE_KID` and `VIDEX_PREVIEW_KEYS_FILE` as defined in the [API contracts](API.md#shared-envelope-and-tokens); keep that file access-restricted and inside backed-up storage. Startup fails if a required value is missing or invalid.

| Variable | Default | Meaning |
|---|---|---|
| `VIDEX_API_KEY` | required | Collector and browser key, at least 32 characters. Changing it signs out every browser session. |
| `VIDEX_PREVIEW_ACTIVE_KID` | required | Key ID used to sign new preview tokens. |
| `VIDEX_PREVIEW_KEYS_FILE` | required | JSON object mapping key IDs to base64 secrets of at least 32 bytes. Keep old IDs when rotating. |
| `VIDEX_DATABASE` | `videx.sqlite3` | SQLite catalog file; place it in backed-up storage. |
| `VIDEX_HOST` | `127.0.0.1` | Listening address. Use the VM/container address (or `0.0.0.0`) when Caddy runs elsewhere. |
| `VIDEX_PORT` | `8000` | Listening port. |
| `VIDEX_NAMING_CONFIG` | built-in table | Optional JSON resolution table (`version`, `tolerance`, `resolutions`); back it up with the database. |
| `VIDEX_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxy addresses trusted for `X-Forwarded-Proto`/`-For`; set to Caddy's address. |
| `VIDEX_COOKIE_SECURE` | `auto` | `auto` marks the session cookie Secure when the (forwarded) scheme is HTTPS; `true`/`false` force it. |
| `VIDEX_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `VIDEX_LOG_FILE` | none | Also write logs to this file (its directory must exist); rotated at 10 MB, five old files kept. |

Schema migrations run automatically when the server starts. The browser catalog serves its own copy of HTMX (`/static/htmx.min.js`), so it needs no internet access; pages and forms still work without JavaScript.

## Logging

The server logs to stderr, and also to `VIDEX_LOG_FILE` when set. Each line has a timestamp, level, and logger name:

- `videx.server`: version, database path, schema migration, preview signing key ID, naming table version, and listening address at startup; startup failures.
- `videx.http`: one line per request with client address, method, path, status, duration, and request ID. Static files are logged only at `DEBUG`. The same request ID is returned in the `X-Request-ID` header and in JSON error envelopes.
- `videx.auth`: rejected API keys and failed browser sign-ins, with the client address. Behind Caddy, the address is the original client only when `VIDEX_FORWARDED_ALLOW_IPS` trusts the proxy.
- `videx.api`: unhandled errors with tracebacks.
- `uvicorn` and `uvicorn.error`: server start and stop.

Logs never contain request bodies, query strings, API keys, cookies, or tokens. Under systemd, stderr goes to the journal, so `VIDEX_LOG_FILE` is optional there.

The configured server address and key are entered through the collector settings described under [Access and credentials](DESIGN.md#access-and-credentials).

## Collector setup

Credential storage is available on Windows through its credential facilities and on Linux through desktop secret services such as GNOME Keyring or KWallet. Linux availability depends on the installed services and user session; it must not be assumed on every installation. Check availability in the session running the collector. The required fallback when a usable store is unavailable is defined under [Access and credentials](DESIGN.md#access-and-credentials).

Platform reference: [keyring supported backends](https://keyring.readthedocs.io/en/stable/).

## Backup and restore validation

The server's VM or LXC container is expected to be backed up through Proxmox Backup Server alongside the user's other workloads. This infrastructure backup is the primary backup mechanism; scheduling and retention are managed there.

Deployment must place the catalog database and required deployment configuration within storage covered by those backups. Verify backup coverage, database consistency, and a successful restore as part of deployment rather than assuming that a VM/container backup job guarantees recovery.

Application-level backup exclusions and the limits of restoring catalog state after local renames are defined under [Backups and restoration](DESIGN.md#backups-and-restoration).
