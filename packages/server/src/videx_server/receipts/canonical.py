"""Strict JSON parsing and canonical serialization (docs/API.md section 3).

Canonical form: object keys sorted by Unicode code point, arrays in order, no whitespace,
``"`` and ``\\`` escaped, U+0000-U+001F as lowercase ``\\u00xx``, all other characters
literal, integers in plain decimal. Floats are never part of a canonical value.
"""

import hashlib
import json
from collections.abc import Sequence
from typing import Any, cast

from pydantic import JsonValue


class JsonInputError(ValueError):
    """The body is not acceptable JSON (syntax, duplicate keys, floats, or bad Unicode)."""


def _reject_float(text: str) -> object:
    raise JsonInputError(f"non-integer number {text!r} is not accepted")


def _reject_constant(text: str) -> object:
    raise JsonInputError(f"{text} is not valid JSON")


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise JsonInputError(f"duplicate object key {key!r}")
        out[key] = value
    return out


def _check_unicode(value: object) -> None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise JsonInputError("invalid Unicode (lone surrogate)") from exc
    elif isinstance(value, dict):
        for key, item in cast(dict[object, object], value).items():
            _check_unicode(key)
            _check_unicode(item)
    elif isinstance(value, list):
        for item in cast(list[object], value):
            _check_unicode(item)


def parse_strict_json(body: bytes) -> JsonValue:
    """Parse a request body, rejecting duplicate keys, non-integers, and invalid Unicode."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonInputError("body is not UTF-8") from exc
    if text.startswith("﻿"):
        raise JsonInputError("byte-order mark is not accepted")
    try:
        value: JsonValue = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise JsonInputError(f"malformed JSON: {exc.msg}") from exc
    _check_unicode(value)
    return value


def _encode_string(value: str, out: list[str]) -> None:
    out.append('"')
    for ch in value:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')


def _encode(value: object, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, str):
        _encode_string(value, out)
    elif isinstance(value, list):
        out.append("[")
        for index, item in enumerate(cast(Sequence[object], value)):
            if index:
                out.append(",")
            _encode(item, out)
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        mapping = cast(dict[object, object], value)
        keys: list[str] = []
        for key in mapping:
            if not isinstance(key, str):
                raise TypeError("canonical JSON object keys must be strings")
            keys.append(key)
        # Python string ordering is by code point, as the contract requires.
        for index, key in enumerate(sorted(keys)):
            if index:
                out.append(",")
            _encode_string(key, out)
            out.append(":")
            _encode(mapping[key], out)
        out.append("}")
    else:
        raise TypeError(f"{type(value).__name__} is not a canonical JSON value")


def canonical_json(value: object) -> bytes:
    out: list[str] = []
    _encode(value, out)
    return "".join(out).encode("utf-8")


def sha256_hex(value: object) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def request_digest(kind: str, target: dict[str, int], command: JsonValue) -> str:
    """Digest of ``{"kind", "target", "command"}``; ``command`` excludes ``operation_id``."""
    return sha256_hex({"kind": kind, "target": target, "command": command})
