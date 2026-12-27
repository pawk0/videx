"""Jinja templates of the browser catalog, and the filters and functions they use."""

import functools
import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from videx_contracts.common import (
    ASSESSMENTS,
    DERIVATION_TYPES,
    ORIGIN_KINDS,
    format_timestamp,
)
from videx_contracts.detections import (
    DETECTION_LABELS,
    Detection,
    describe,
    display_order,
)
from videx_server.services import browse
from videx_server.version import server_version
from videx_server.web.session import BrowserUser

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")


def _duration(value: int | None, *, millis: bool = True) -> str:
    """``h:mm:ss.mmm`` (or ``m:ss.mmm``); ``millis=False`` drops the fraction for tables."""
    if value is None:
        return "—"
    seconds, micros = divmod(value, 1_000_000)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    text = f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
    return f"{text}.{micros // 1000:03d}" if millis else text


def short_duration(value: int | None) -> str:
    return _duration(value, millis=False)


def _size(value: int | None) -> str:
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{value:,} B" if unit == "B" else f"{size:.2f} {unit} ({value:,} B)"
        size /= 1024
    return f"{value:,} B"


def _short_size(value: int | None) -> str:
    """Compact size for table cells; the exact byte count is on the file page."""
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024:
            return f"{value} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} TiB"


def _bitrate(value: int | None) -> str:
    """Compact bitrate for table cells."""
    if not value:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f} Mbit/s"
    return f"{value / 1000:.0f} kbit/s"


def _timestamp(value: object) -> str:
    if isinstance(value, datetime):
        return format_timestamp(value).replace("T", " ")[:19] + " UTC"
    return str(value)


def _pretty(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=str)


def query_url(path: str, params: dict[str, object], **overrides: object) -> str:
    """``path`` with the current listing parameters, some replaced; empty values are dropped."""
    merged = {**params, **overrides}
    query = urlencode({k: v for k, v in merged.items() if v not in (None, "", False)})
    return f"{path}?{query}" if query else path


@functools.cache
def _static_url(path: str) -> str:
    """A static file's URL with a content hash, so browsers fetch it again after it changes."""
    digest = hashlib.sha256((HERE / "static" / path).read_bytes()).hexdigest()[:12]
    return f"/static/{path}?v={digest}"


def issue_sentence(detection: Detection) -> str:
    """The sentence for a detected issue (docs/DESIGN.md "Detected issues")."""
    return describe(detection.code, detection.details)


# Assessments and clip classifications as every page words them.
ASSESSMENT_LABELS = {a: a.replace("_", " ") for a in ASSESSMENTS}
CLIP_LABELS = {"unknown": "Unknown", "clip": "Clip", "not_clip": "Not a clip"}


def _assessment_label(assessment: str) -> str:
    return ASSESSMENT_LABELS.get(assessment, assessment)


def _clip_label(classification: str) -> str:
    return CLIP_LABELS.get(classification, classification)


_filters = cast(dict[str, object], templates.env.filters)
_filters.update(
    duration=_duration,
    short_duration=short_duration,
    size=_size,
    short_size=_short_size,
    bitrate=_bitrate,
    ts=_timestamp,
    pretty=_pretty,
    issue=issue_sentence,
    display_order=display_order,
    assessment_label=_assessment_label,
    clip_label=_clip_label,
)

# Beside an estimated date a file was added.
ESTIMATED_ADDED = "Estimated from its earliest origin: the date was not recorded yet."

_globals = cast(dict[str, object], templates.env.globals)
_globals.update(
    ASSESSMENT_LABELS=ASSESSMENT_LABELS,
    DETECTION_LABELS=DETECTION_LABELS,
    CLIP_LABELS=CLIP_LABELS,
    DERIVATION_TYPES=DERIVATION_TYPES,
    ESTIMATED_ADDED=ESTIMATED_ADDED,
    ORIGIN_KINDS=ORIGIN_KINDS,
    PER_PAGE_CHOICES=browse.PER_PAGE_CHOICES,
    query_url=query_url,
    static_url=_static_url,
    server_version=server_version,
)


def render(
    request: Request,
    name: str,
    user: BrowserUser | None,
    context: dict[str, object] | None = None,
    status: int = 200,
) -> HTMLResponse:
    response: HTMLResponse = templates.TemplateResponse(
        request,
        name,
        {"user": user, "new_op": lambda: str(uuid.uuid4()), **(context or {})},
        status_code=status,
    )
    return response
