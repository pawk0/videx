"""Record pickers for the browser catalog: find a video or file from what the user types.

A picker field accepts a record number (``42``, ``v42``, ``#42``) or free text. These searches
only suggest records; the submitted form still names one record by its number, and the usual
services validate it.
"""

import re
from dataclasses import dataclass

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from videx_contracts.tags import parse_identity_tag
from videx_server.db.models import File, FileFilename, Video
from videx_server.services import queries as q

LIMIT = 10
_NUMBER_RE = re.compile(r"^\s*[v#]?(\d{1,18})\b", re.IGNORECASE)
_HEX_RE = re.compile(r"^[0-9a-f]{6,64}$")


def leading_number(text: str) -> int | None:
    """The record number a picker value starts with: ``"v42 Name"`` and ``"#42"`` give 42."""
    match = _NUMBER_RE.match(text)
    return int(match.group(1)) if match else None


def hash_prefix(text: str) -> str | None:
    """The start of a full hash that ``text`` gives: hex digits, or a filename's identity tag."""
    tag = parse_identity_tag(text).tag
    if tag is not None:
        return tag.hash_prefix
    text = text.lower()
    return text if _HEX_RE.fullmatch(text) else None


def files_by_hash(session: Session, text: str) -> list[File]:
    """The files whose hash starts with what ``text`` gives (``hash_prefix``), if anything."""
    prefix = hash_prefix(text)
    if prefix is None:
        return []
    stmt = select(File).where(q.full_hash_starts_with(prefix)).order_by(File.id).limit(LIMIT)
    return list(session.scalars(stmt))


@dataclass(frozen=True, slots=True)
class Choice:
    """One suggestion: ``value`` is what the field receives, ``detail`` is context only."""

    value: str
    detail: str


def video_label(video_id: int, name: str) -> str:
    return f"v{video_id} {name}"


def file_label(file_id: int, name: str) -> str:
    """``#12 name.mkv``, or ``#12`` for a file without a recorded name."""
    return f"#{file_id} {name}".rstrip()


def videos(session: Session, text: str) -> list[Choice]:
    text = text.strip()
    if not text:
        return []
    found: dict[int, Video] = {}
    number = leading_number(text)
    if number is not None and (video := session.get(Video, number)) is not None:
        found[video.id] = video
    stmt = (
        select(Video)
        .where(q.video_name_contains(text))
        .order_by(func.lower(Video.name), Video.id)
        .limit(LIMIT)
    )
    for video in session.scalars(stmt):
        found.setdefault(video.id, video)
    shown = list(found.values())[:LIMIT]
    counts = q.file_counts(session, (v.id for v in shown))
    out: list[Choice] = []
    for video in shown:
        count = counts[video.id]
        detail = f"{count} file{'' if count == 1 else 's'}"
        if video.clip_classification == "clip":
            detail += " · clip"
        if video.not_wanted:
            detail += " · not wanted"
        out.append(Choice(video_label(video.id, video.name), detail))
    return out


def files(session: Session, text: str) -> list[Choice]:
    """Match a file number, a hash prefix, an identity tag, or part of an encountered filename."""
    text = text.strip()
    if not text:
        return []
    found: dict[int, File] = {}

    def add(stmt_files: list[File]) -> None:
        for file in stmt_files:
            found.setdefault(file.id, file)

    number = leading_number(text)
    if number is not None and (file := session.get(File, number)) is not None:
        found[file.id] = file
    add(files_by_hash(session, text))
    named = (
        select(File)
        .where(
            exists().where(
                FileFilename.file_id == File.id,
                q.filename_contains(text),
            )
        )
        .order_by(File.id.desc())
        .limit(LIMIT)
    )
    add(list(session.scalars(named)))
    shown = list(found.values())[:LIMIT]
    names = q.first_filenames(session, (f.id for f in shown))
    out: list[Choice] = []
    for file in shown:
        parts = [file.assessment]
        if file.video_id is not None:
            parts.append(f"v{file.video_id}")
        if file.is_provisional:
            parts.append("provisional")
        out.append(Choice(file_label(file.id, names[file.id]), " · ".join(parts)))
    return out
