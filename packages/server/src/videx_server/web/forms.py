"""Typed access to submitted form fields, and the commands built from them."""

import re
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData

from videx_server.api.v1.common import validation_failure
from videx_server.errors import ApiError
from videx_server.services import pick

_REFERENCE_TOKEN = re.compile(r"[#vV]?\d{1,18}")


class Form:
    """Typed access to submitted form fields."""

    def __init__(self, data: FormData) -> None:
        self._data = data

    def get(self, name: str) -> str | None:
        value = self._data.get(name)
        return value if isinstance(value, str) else None

    def text(self, name: str) -> str | None:
        """A text field where an empty value means null."""
        value = self.get(name)
        return value or None

    def all(self, name: str) -> list[str]:
        return [v for v in self._data.getlist(name) if isinstance(v, str)]

    def integer(self, name: str) -> int | None:
        value = (self.get(name) or "").strip()
        if not value:
            return None
        try:
            return int(value)
        except ValueError as exc:
            raise field_error(name, "must be a whole number") from exc

    def reference(self, name: str) -> int | None:
        """A picker field: a record number, optionally prefixed and followed by its label."""
        value = (self.get(name) or "").strip()
        if not value:
            return None
        number = pick.leading_number(value)
        if number is None:
            raise field_error(name, "choose a record from the suggestions or enter its number")
        return number

    def references(self, name: str) -> list[int]:
        """A multi-record picker field: numbers such as ``#12, #15`` separated by commas."""
        out: list[int] = []
        for raw in self.all(name):
            for token in re.split(r"[,\s]+", raw):
                if not token:
                    continue
                if not _REFERENCE_TOKEN.fullmatch(token):
                    raise field_error(name, "must list record numbers, such as #12, #15")
                out.append(int(token.lstrip("#vV")))
        return out

    def revisions(self, name: str) -> list[dict[str, int]]:
        """Checked rows carry ``id:revision`` so a file changed since the list rendered is
        caught."""
        out: list[dict[str, int]] = []
        for value in dict.fromkeys(self.all(name)):
            file_id, _, revision = value.partition(":")
            try:
                out.append({"file_id": int(file_id), "expected_revision": int(revision)})
            except ValueError as exc:
                raise field_error(name, "is not a listed file") from exc
        if not out:
            raise field_error(name, "select at least one file")
        return out

    def lines(self, name: str) -> list[str]:
        """A text area with one value per line; blank lines are ignored."""
        return [line for line in (self.get(name) or "").splitlines() if line]

    def items(self) -> list[tuple[str, str]]:
        return [(k, v) for k, v in self._data.multi_items() if isinstance(v, str)]


def field_error(name: str, message: str) -> ApiError:
    return ApiError(
        422,
        "validation_error",
        f"{name}: {message}",
        {"fields": [{"field": name, "code": "invalid", "message": message}]},
    )


async def read_form(request: Request) -> Form:
    data: FormData = await request.form()
    return Form(data)


def build[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise validation_failure(exc) from exc
