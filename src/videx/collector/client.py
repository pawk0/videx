"""Talking to the catalog server's ``/api``.

Every call is safe to repeat: collecting is an upsert by fingerprint and a rename report is
keyed by its event ID. So a failure of any kind is just a ``ServerError`` to show and retry.
"""

from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from videx.wire import (
    Collected,
    CollectItem,
    CollectRequest,
    CollectResponse,
    FileInfo,
    FilesResponse,
    Fingerprint,
    RenamePlan,
    RenamePlanRequest,
    RenamePlanResponse,
    RenameReport,
    ServerInfo,
)

TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class ServerError(Exception):
    """The server refused the request or could not be reached; retrying is safe."""


class _Detail(BaseModel):
    detail: str


def base_url(text: str) -> str:
    """``http(s)://host[:port][/prefix]``, without a trailing slash; ValueError otherwise."""
    url = text.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
        raise ValueError("The server address must be http:// or https://, a host, and no query.")
    return url


@dataclass(frozen=True, slots=True)
class Client:
    url: str
    api_key: str

    def _call[T: BaseModel](
        self, model: type[T], path: str, body: BaseModel | None = None, ids: list[int] | None = None
    ) -> T | None:
        try:
            response = httpx.request(
                "POST" if body else "GET",
                f"{self.url}/api/{path}",
                json=body.model_dump(mode="json") if body else None,
                params={"id": ids} if ids else None,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=TIMEOUT,
            )
        except httpx.HTTPError as error:
            raise ServerError(f"No answer from {self.url}: {error}") from error
        if response.status_code == 401:
            raise ServerError("The server refused the API key; check it in Settings.")
        if response.is_error:
            try:
                reason = _Detail.model_validate_json(response.content).detail
            except ValidationError:
                reason = f"the server answered {response.status_code}"
            raise ServerError(reason)
        try:
            return model.model_validate_json(response.content) if response.content else None
        except ValidationError as error:
            raise ServerError(f"The server's answer was not understood: {error}") from error

    def _answer[T: BaseModel](self, model: type[T], path: str, body: BaseModel | None) -> T:
        answer = self._call(model, path, body)
        if answer is None:
            raise ServerError("The server sent an empty answer.")
        return answer

    def info(self) -> ServerInfo:
        return self._answer(ServerInfo, "info", None)

    def collect(self, items: list[CollectItem], origin: str | None) -> list[Collected]:
        request = CollectRequest(items=items, origin=origin)
        return self._answer(CollectResponse, "collect", request).items

    def files(self, ids: list[int]) -> list[FileInfo]:
        answer = self._call(FilesResponse, "files", ids=ids) if ids else None
        return answer.items if answer else []

    def rename_plan(self, fingerprint: Fingerprint, filename: str) -> RenamePlan:
        request = RenamePlanRequest(fingerprint=fingerprint, filename=filename)
        return self._answer(RenamePlanResponse, "rename-plan", request).plan

    def report(self, report: RenameReport) -> None:
        self._call(BaseModel, "renames", report)
