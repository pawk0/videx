# Videx — deployment notes

Status: intended deployment setup; installation commands and implementation-specific settings remain to be defined.

Last updated: 2026-11-21

These notes describe how Videx is expected to be installed and operated. Application behavior and requirements are defined in [DESIGN.md](DESIGN.md).

## Hosting and connectivity

The expected deployment is a homelab. The server runs in a VM or LXC container, with Caddy routing an HTTPS subdomain to the Videx server's internal address and port. Caddy provides HTTPS for this proxied deployment.

The application's direct-connection support is defined under [Access and credentials](DESIGN.md#access-and-credentials); the intended Caddy setup is not a required application dependency.

Whether access is limited to the local network or exposed more broadly remains a deployment decision.

## Configuration

Supply the server's listening port and API key (at least 32 characters) through environment variables. Preview-token signing keys use `VIDEX_PREVIEW_ACTIVE_KID` and `VIDEX_PREVIEW_KEYS_FILE` as defined in the [API contracts](API.md#shared-envelope-and-tokens); keep that file access-restricted and inside backed-up storage. The remaining variable names, defaults, and service configuration will be defined during implementation.

The configured server address and key are entered through the collector settings described under [Access and credentials](DESIGN.md#access-and-credentials).

## Collector setup

Credential storage is available on Windows through its credential facilities and on Linux through desktop secret services such as GNOME Keyring or KWallet. Linux availability depends on the installed services and user session; it must not be assumed on every installation. Check availability in the session running the collector. The required fallback when a usable store is unavailable is defined under [Access and credentials](DESIGN.md#access-and-credentials).

Platform reference: [keyring supported backends](https://keyring.readthedocs.io/en/stable/).

## Backup and restore validation

The server's VM or LXC container is expected to be backed up through Proxmox Backup Server alongside the user's other workloads. This infrastructure backup is the primary backup mechanism; scheduling and retention are managed there.

Deployment must place the catalog database and required deployment configuration within storage covered by those backups. Verify backup coverage, database consistency, and a successful restore as part of deployment rather than assuming that a VM/container backup job guarantees recovery.

Application-level backup exclusions and the limits of restoring catalog state after local renames are defined under [Backups and restoration](DESIGN.md#backups-and-restoration).
