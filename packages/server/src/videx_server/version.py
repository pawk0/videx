"""The installed server's version, for the startup log and the catalog's footer."""

import functools
from importlib.metadata import PackageNotFoundError, version


@functools.cache
def server_version() -> str:
    try:
        return version("videx-server")
    except PackageNotFoundError:
        return "unknown"
