"""Application errors carrying the stable API error envelope (docs/API.md section 10)."""

from pydantic import JsonValue


class ApiError(Exception):
    """A failure surfaced to clients with a stable ``code``; services raise these."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, JsonValue] | None = None,
        *,
        retryable: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details: dict[str, JsonValue] = details or {}
        self.retryable = retryable
        self.headers: dict[str, str] = headers or {}


def not_found(resource_kind: str, resource_id: int | str) -> ApiError:
    return ApiError(
        404,
        "not_found",
        f"The {resource_kind} was not found.",
        {"resource_kind": resource_kind, "id": resource_id},
    )


def conflict(code: str, message: str, details: dict[str, JsonValue] | None = None) -> ApiError:
    return ApiError(409, code, message, details)


def invalid_state(message: str, details: dict[str, JsonValue] | None = None) -> ApiError:
    return ApiError(409, "invalid_action_state", message, details)


def validation_error(field: str, message: str, code: str = "invalid") -> ApiError:
    return ApiError(
        422,
        "validation_error",
        "The request is invalid.",
        {"fields": [{"field": field, "code": code, "message": message}]},
    )


def revision_conflict(owner_kind: str, owner_id: int, current_revision: int) -> ApiError:
    return ApiError(
        409,
        "revision_conflict",
        f"The {owner_kind} changed after it was loaded.",
        {f"{owner_kind}_id": owner_id, "current_revision": current_revision},
    )


def server_busy() -> ApiError:
    return ApiError(
        503,
        "server_busy",
        "The catalog is busy; retry the same request.",
        retryable=True,
        headers={"Retry-After": "1"},
    )
