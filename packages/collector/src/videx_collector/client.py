"""HTTP client for the Videx API: error envelopes, acknowledgments, uncertain outcomes.

The client never invents a new operation ID to retry an uncertain result: callers keep the
exact command (and its ID) and resend it after a timeout or connection failure.
"""

import uuid
from typing import Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, JsonValue

from videx_contracts import API_PREFIX
from videx_contracts.api.commands import Acknowledgment
from videx_contracts.api.previews import (
    CollectionBatchFailed,
    CollectionBatchRequest,
    CollectionBatchResult,
    CollectionBatchSaved,
    CollectionInput,
    CollectionPreviewRequest,
    CollectionResult,
    CollectionSave,
    PreviewEnvelope,
    RenameCheckRequest,
    RenameCheckResponse,
    RenamePreviewBatchFailed,
    RenamePreviewBatchPreviewed,
    RenamePreviewBatchRequest,
    RenamePreviewBatchResult,
    RenamePreviewRequest,
    RenameReport,
    RenameReportResult,
    Resolution,
)
from videx_contracts.api.resources import (
    File,
    IdentificationBatchRequest,
    IdentificationBatchResult,
    IdentificationRequest,
    IdentificationResult,
    Page,
    RestorableFilename,
    ServerInfo,
    Video,
)
from videx_contracts.common import Fingerprint
from videx_contracts.errors import ErrorEnvelope
from videx_contracts.wire import to_wire

DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class ApiError(Exception):
    """The server answered with an error envelope; nothing about the outcome is uncertain."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, JsonValue],
        retryable: bool,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.retryable = retryable


class UncertainOutcome(Exception):
    """No usable response arrived. A mutation may or may not have been committed: retry the
    same command with the same operation ID."""


def normalize_base_url(value: str) -> str:
    """Accept ``http(s)://host[:port][/prefix]``; a domain or an IP address both work."""
    url = value.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The server URL must start with http:// or https:// and name a host.")
    return url


def new_operation_id() -> str:
    return str(uuid.uuid4())


type SaveOutcome = tuple[CollectionResult, Acknowledgment] | ApiError | UncertainOutcome
type PreviewOutcome = PreviewEnvelope | ApiError | UncertainOutcome


def _route_missing(exc: ApiError) -> bool:
    """A 404 without a Videx error envelope: a server older than the route."""
    return exc.status == 404 and exc.code == "http_error"


class VidexClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        http: httpx.Client | None = None,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self._key = api_key
        self._http = http or httpx.Client(timeout=timeout)
        # Cleared when the server turns out not to have the batch routes.
        self.batches = True
        # Likewise for ``/rename-preview-batches``, which came in a later server version.
        self.rename_preview_batches = True

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------ transport

    def _request(
        self,
        method: str,
        path: str,
        body: JsonValue | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = f"{self.base_url}{API_PREFIX}{path}"
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        try:
            response = self._http.request(method, url, json=body, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise UncertainOutcome(
                f"No response from the server: {exc.__class__.__name__}"
            ) from exc
        if response.status_code >= 400:
            raise _error_from(response)
        return response

    def _json(
        self,
        method: str,
        path: str,
        body: JsonValue | None = None,
        params: dict[str, str] | None = None,
    ) -> object:
        response = self._request(method, path, body, params)
        try:
            data: object = response.json()
        except ValueError as exc:
            raise UncertainOutcome("The server returned an unreadable response.") from exc
        return data

    def _parse[M: BaseModel](self, model: type[M], data: object) -> M:
        return model.model_validate(data, strict=False)

    def _mutate(self, method: str, path: str, command: BaseModel) -> Acknowledgment:
        return self._parse(Acknowledgment, self._json(method, path, to_wire(command)))

    # ------------------------------------------------------------ reads

    def server_info(self) -> ServerInfo:
        return self._parse(ServerInfo, self._json("GET", "/server-info"))

    def file(self, file_id: int) -> File:
        return self._parse(File, self._json("GET", f"/files/{file_id}"))

    def video(self, video_id: int) -> Video:
        return self._parse(Video, self._json("GET", f"/videos/{video_id}"))

    def restorable_filenames(self, file_id: int) -> list[str]:
        names: list[str] = []
        cursor: str | None = None
        while True:
            params = {"limit": "200"} if cursor is None else {"limit": "200", "cursor": cursor}
            page = self._parse(
                Page[RestorableFilename],
                self._json("GET", f"/files/{file_id}/restorable-filenames", params=params),
            )
            names.extend(item.filename for item in page.items)
            if page.next_cursor is None:
                return names
            cursor = page.next_cursor

    def identify(self, fingerprint: Fingerprint, filename: str) -> IdentificationResult:
        request = IdentificationRequest(fingerprint=fingerprint, filename=filename)
        return self._parse(
            IdentificationResult, self._json("POST", "/identifications", to_wire(request))
        )

    def identify_many(self, requests: list[IdentificationRequest]) -> list[IdentificationResult]:
        """One result per request, in order; at most ``MAX_BATCH_ITEMS`` requests.

        Falls back to one request per item on a server without ``/identification-batches``."""
        if not requests:
            return []
        if self.batches:
            body = to_wire(IdentificationBatchRequest(items=requests))
            try:
                data = self._json("POST", "/identification-batches", body)
            except ApiError as exc:
                if not _route_missing(exc):
                    raise
                self.batches = False
            else:
                return self._parse(IdentificationBatchResult, data).items
        return [self.identify(r.fingerprint, r.filename) for r in requests]

    # ------------------------------------------------------------ collection

    def save_collection(self, command: CollectionSave) -> tuple[CollectionResult, Acknowledgment]:
        ack = self._mutate("POST", "/collections", command)
        return self._parse(CollectionResult, ack.result), ack

    def save_collections(self, commands: list[CollectionSave]) -> list[SaveOutcome]:
        """Send several collection commands; each item's outcome or error, in order.

        Items are independent: an error for one says nothing about the others. A raised
        ``UncertainOutcome`` or ``ApiError`` applies to every item. On a server without
        ``/collection-batches``, the commands are sent one by one, unchanged, and a lost
        response becomes that item's ``UncertainOutcome``."""
        if not commands:
            return []
        if self.batches:
            body = to_wire(CollectionBatchRequest(items=commands))
            try:
                data = self._json("POST", "/collection-batches", body)
            except ApiError as exc:
                if not _route_missing(exc):
                    raise
                self.batches = False
            else:
                return [_outcome(i) for i in self._parse(CollectionBatchResult, data).items]
        outcomes: list[SaveOutcome] = []
        for command in commands:
            try:
                outcomes.append(self.save_collection(command))
            except (ApiError, UncertainOutcome) as exc:
                outcomes.append(exc)
        return outcomes

    def collection_preview(
        self,
        collection: CollectionInput,
        resolutions: list[Resolution],
        complete_file_id: int | None = None,
    ) -> PreviewEnvelope:
        request = CollectionPreviewRequest(
            collection=collection, complete_file_id=complete_file_id, resolutions=resolutions
        )
        return self._parse(
            PreviewEnvelope, self._json("POST", "/collection-previews", to_wire(request))
        )

    # ------------------------------------------------------------ renames

    def rename_preview(self, request: RenamePreviewRequest) -> PreviewEnvelope:
        return self._parse(
            PreviewEnvelope, self._json("POST", "/rename-previews", to_wire(request))
        )

    def rename_previews(self, requests: list[RenamePreviewRequest]) -> list[PreviewOutcome]:
        """Each request's preview or error, in order; at most ``MAX_BATCH_ITEMS`` requests.

        A raised ``UncertainOutcome`` or ``ApiError`` applies to every item. On a server without
        ``/rename-preview-batches``, the requests are sent one by one, and an error or a lost
        response becomes that item's outcome."""
        if not requests:
            return []
        if self.rename_preview_batches:
            body = to_wire(RenamePreviewBatchRequest(items=requests))
            try:
                data = self._json("POST", "/rename-preview-batches", body)
            except ApiError as exc:
                if not _route_missing(exc):
                    raise
                self.rename_preview_batches = False
            else:
                result = self._parse(RenamePreviewBatchResult, data)
                return [_preview_outcome(i) for i in result.items]
        outcomes: list[PreviewOutcome] = []
        for request in requests:
            try:
                outcomes.append(self.rename_preview(request))
            except (ApiError, UncertainOutcome) as exc:
                outcomes.append(exc)
        return outcomes

    def rename_check(self, preview_token: str) -> RenameCheckResponse:
        body = to_wire(RenameCheckRequest(preview_token=preview_token))
        return self._parse(RenameCheckResponse, self._json("POST", "/rename-checks", body))

    def rename_report(self, report: RenameReport) -> RenameReportResult:
        ack = self._mutate("POST", "/rename-reports", report)
        return self._parse(RenameReportResult, ack.result)


def _error_from(response: httpx.Response) -> Exception:
    try:
        error = ErrorEnvelope.model_validate_json(response.content, strict=False).error
    except ValueError:  # Not JSON, or not a Videx error envelope (pydantic.ValidationError).
        if response.status_code >= 500:
            return UncertainOutcome(f"The server failed with HTTP {response.status_code}.")
        return ApiError(
            response.status_code, "http_error", f"HTTP {response.status_code}", {}, False
        )
    return ApiError(
        response.status_code, error.code, error.message, dict(error.details), error.retryable
    )


def _outcome(item: CollectionBatchSaved | CollectionBatchFailed) -> SaveOutcome:
    if isinstance(item, CollectionBatchSaved):
        ack = item.acknowledgment
        return CollectionResult.model_validate(ack.result, strict=False), ack
    error = item.error
    return ApiError(
        item.http_status, error.code, error.message, dict(error.details), error.retryable
    )


def _preview_outcome(
    item: RenamePreviewBatchPreviewed | RenamePreviewBatchFailed,
) -> PreviewOutcome:
    if isinstance(item, RenamePreviewBatchPreviewed):
        return item.preview
    error = item.error
    return ApiError(
        item.http_status, error.code, error.message, dict(error.details), error.retryable
    )
