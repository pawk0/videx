"""Wire contracts shared by the Videx server and collector.

Only types and rules both sides must agree on belong here. This package depends on
Pydantic alone and never imports the server or collector.
"""

from videx_contracts.version import API_PREFIX, API_VERSION

__all__ = ["API_PREFIX", "API_VERSION"]
