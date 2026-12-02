"""Shared plumbing for JSON routes: authentication, strict bodies, responses, errors."""

import logging
import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, JsonValue, ValidationError

from videx_contracts import API_PREFIX
from videx_contracts.errors import ErrorBody, ErrorEnvelope
from videx_server.auth.credentials import keys_match
from videx_server.errors import ApiError
from videx_server.logs import auth_log, client_address
from videx_server.receipts.canonical import JsonInputError, parse_strict_json
from videx_server.receipts.store import MutationOutcome
from videx_server.services.context import Services

log = logging.getLogger("videx.api")


def get_services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


def require_api_key(
    request: Request,
    services: Annotated[Services, Depends(get_services)],
) -> None:
    header = request.headers.get("authorization", "")
    scheme, _, credential = header.partition(" ")
    challenge = {"WWW-Authenticate": 'Bearer realm="videx"'}
    if scheme.lower() != "bearer" or not credential:
        raise ApiError(401, "authentication_required", "An API key is required.", headers=challenge)
    if not keys_match(credential.strip(), services.settings.api_key):
        auth_log.warning(
            "Rejected API key from %s for %s", client_address(request), request.url.path
        )
        raise ApiError(
            401,
            "invalid_credentials",
            "The API key is not valid.",
            headers={"WWW-Authenticate": 'Bearer realm="videx", error="invalid_token"'},
        )


ServicesDep = Annotated[Services, Depends(get_services)]


async def _read_body(request: Request) -> bytes:
    body: bytes = await request.body()  # pyrefly: ignore[partially-unknown-type]
    return body


RawBody = Annotated[bytes, Depends(_read_body)]


def check_strict(raw: bytes) -> bytes:
    """The raw body after strict JSON checks (duplicate keys, non-integers, bad Unicode)."""
    try:
        parse_strict_json(raw)
    except JsonInputError as exc:
        raise ApiError(400, "invalid_json", str(exc)) from exc
    return raw


def parse_body[M: BaseModel](raw: bytes, model: type[M]) -> M:
    check_strict(raw)
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        raise validation_failure(exc) from exc


def validation_failure(exc: ValidationError) -> ApiError:
    fields: list[JsonValue] = [
        {
            "field": ".".join(str(part) for part in error["loc"]) or "body",
            "code": error["type"],
            "message": error["msg"],
        }
        for error in exc.errors(include_input=False, include_url=False)
    ]
    return ApiError(422, "validation_error", "The request is invalid.", {"fields": fields})


def json_response(model: BaseModel) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"))


def ack_response(outcome: MutationOutcome) -> JSONResponse:
    return JSONResponse(
        outcome.acknowledgment,
        headers={"Idempotency-Replayed": "true" if outcome.replayed else "false"},
    )


def request_id(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    if not isinstance(value, str):
        value = uuid.uuid4().hex
        request.state.request_id = value
    return value


def error_response(request: Request, error: ApiError) -> Response:
    """JSON envelope for API routes; browser routes render an HTML error page instead."""
    renderer: Callable[[Request, ApiError], Response] | None = getattr(
        request.app.state, "html_error", None
    )
    if renderer is not None and not request.url.path.startswith(API_PREFIX):
        return renderer(request, error)
    # Built without validation: this runs inside the error handlers, which must not fail.
    envelope = ErrorEnvelope.model_construct(
        error=ErrorBody.model_construct(
            code=error.code,
            message=error.message,
            details=error.details,
            retryable=error.retryable,
        ),
        request_id=request_id(request),
    )
    return JSONResponse(
        envelope.model_dump(mode="json"), status_code=error.status, headers=error.headers
    )


def install_error_handlers(app: FastAPI) -> None:
    async def on_api_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, ApiError)
        return error_response(request, exc)

    async def on_request_validation(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, RequestValidationError)
        fields: list[JsonValue] = [
            {
                "field": ".".join(str(p) for p in error.get("loc", ())),
                "code": str(error.get("type", "invalid")),
                "message": str(error.get("msg", "invalid")),
            }
            for error in exc.errors()
        ]
        return error_response(
            request,
            ApiError(422, "validation_error", "The request is invalid.", {"fields": fields}),
        )

    async def on_unexpected(request: Request, exc: Exception) -> Response:
        log.error("unhandled error", exc_info=exc)
        return error_response(
            request,
            ApiError(
                500,
                "internal_error",
                "An internal error occurred; retry the same request.",
                retryable=True,
            ),
        )

    # Starlette's handler signature mentions its untyped request generics.
    app.add_exception_handler(ApiError, on_api_error)  # pyrefly: ignore[partially-unknown-type]
    app.add_exception_handler(
        RequestValidationError,
        on_request_validation,  # pyrefly: ignore[partially-unknown-type]
    )
    app.add_exception_handler(Exception, on_unexpected)  # pyrefly: ignore[partially-unknown-type]


def bool_param(name: str, value: str | None) -> bool | None:
    if value is None:
        return None
    if value in ("true", "false"):
        return value == "true"
    raise ApiError(
        422,
        "validation_error",
        "The request is invalid.",
        {"fields": [{"field": name, "code": "bool", "message": "use true or false"}]},
    )
