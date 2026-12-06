"""What every request needs: the catalog and the API key, carried by the app itself."""

from collections.abc import Iterator
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from sqlalchemy.orm import Session

from videx.server.db import Sessions


def server_version() -> str:
    try:
        return version("videx")
    except PackageNotFoundError:
        return "unknown"


class Videx(FastAPI):
    def __init__(self, sessions: Sessions, api_key: str) -> None:
        super().__init__(title="Videx", version=server_version(), docs_url=None, redoc_url=None)
        self.sessions = sessions
        self.api_key = api_key


def current(request: Request) -> Videx:
    app: object = request.app
    assert isinstance(app, Videx)
    return app


def _transaction(request: Request) -> Iterator[Session]:
    with current(request).sessions.begin() as session:
        yield session


# One write transaction per request, committed before the response is sent and rolled back
# when the route raises, so a request either happens completely or not at all.
Tx = Annotated[Session, Depends(_transaction, scope="function")]
App = Annotated[Videx, Depends(current)]
