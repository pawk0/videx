"""The installed collector's version, shown in Settings."""

import functools
from importlib.metadata import PackageNotFoundError, version


@functools.cache
def collector_version() -> str:
    try:
        return version("videx-collector")
    except PackageNotFoundError:
        return "unknown"
