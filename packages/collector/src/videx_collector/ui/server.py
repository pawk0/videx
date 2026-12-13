"""What the collector says about the server it reached, from its ``/server-info``."""

from videx_contracts.api.resources import ServerInfo
from videx_contracts.detections import DETECTOR_VERSION


def checks_mismatch(info: ServerInfo) -> str | None:
    """Why the server and this collector disagree on the detected-issue checks, or None when
    they agree or the server is too old to say."""
    server = info.detector_version
    if server is None or server == DETECTOR_VERSION:
        return None
    if server > DETECTOR_VERSION:
        return (
            f"The server expects detected-issue checks version {server}, but this collector "
            f"runs version {DETECTOR_VERSION}: upgrade the collector, or the catalog lists the "
            "files it saves as checked by an older collector."
        )
    return (
        f"This collector runs detected-issue checks version {DETECTOR_VERSION}, but the server "
        f"knows only version {server}: upgrade the server, or it may reject issues it does "
        "not know."
    )


def server_summary(info: ServerInfo) -> str:
    """The server's version and clock, after any disagreement on the checks."""
    version = (
        f"Videx Server {info.server_version}."
        if info.server_version is not None
        else "The server does not report its version; it is 0.18.0 or older."
    )
    parts = [checks_mismatch(info), version, f"Server time {info.server_time}."]
    return " ".join(part for part in parts if part)
