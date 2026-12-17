"""What the collector says about the server it reached, from its ``/server-info``."""

from videx_contracts.api.resources import ServerInfo
from videx_contracts.detections import CHECK_GROUPS, CHECKS_VERSIONS, CheckGroup


def _versions(groups: list[CheckGroup], server: dict[CheckGroup, int]) -> str:
    """Each group's version on the server and here, such as ``probe checks: version 8 on the
    server, 7 here``."""
    return "; ".join(
        f"{group} checks: version {server[group]} on the server, {CHECKS_VERSIONS[group]} here"
        for group in groups
    )


def checks_mismatch(info: ServerInfo) -> str | None:
    """Why the server and this collector disagree on the detected-issue checks, or None when
    they agree."""
    probe, read = info.probe_checks_version, info.read_checks_version
    if probe is None or read is None:
        # Servers up to 0.19.0 know one version for all checks, and reject the sets this
        # collector sends, with the files they come with.
        return (
            "The server is older than this collector's detected-issue checks and refuses the "
            "files it saves: upgrade the server."
        )
    server: dict[CheckGroup, int] = {"probe": probe, "read": read}
    newer = [g for g in CHECK_GROUPS if server[g] > CHECKS_VERSIONS[g]]
    older = [g for g in CHECK_GROUPS if server[g] < CHECKS_VERSIONS[g]]
    reasons: list[str] = []
    if newer:
        reasons.append(
            f"The server expects newer detected-issue checks than this collector runs "
            f"({_versions(newer, server)}): upgrade the collector, or the "
            "catalog lists the files it saves as checked by an older collector."
        )
    if older:
        reasons.append(
            f"This collector runs newer detected-issue checks than the server knows "
            f"({_versions(older, server)}): upgrade the server, or it may "
            "reject issues it does not know."
        )
    return " ".join(reasons) or None


def server_summary(info: ServerInfo) -> str:
    """The server's version and clock, after any disagreement on the checks."""
    version = (
        f"Videx Server {info.server_version}."
        if info.server_version is not None
        else "The server does not report its version; it is 0.18.0 or older."
    )
    parts = [checks_mismatch(info), version, f"Server time {info.server_time}."]
    return " ".join(part for part in parts if part)
